"""Api with strict rate limiting, concurrency control and token persistence."""

import asyncio
import json
import logging
from dataclasses import dataclass
from enum import Enum
from typing import Any
from datetime import date, datetime, timedelta
from urllib.parse import urlparse, urlsplit, urlunsplit

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .polling import counted_status_reads, new_day_usage_stats
from .auth import (
    TokenInvalidGrantError,
    TokenTransientError,
    refresh_access_token,
)
from .cloud_session import async_get_cloud_session
from .const import (
    DEFAULT_API_BASE_URL,
    PLANTS,
    THERMOSTAT_API_ENDPOINT,
    TOPOLOGY,
    DOMAIN,
    FRONT_DOOR_BLOCK_MESSAGE,
    PLANT_ID_LOG_SUFFIX_LEN,
    STATUS_READS_KEY,
)

_LOGGER = logging.getLogger(__name__)

# Base delay between calls (starting point for exponential backoff)
API_DELAY_SECONDS = 2.0
MAX_CONCURRENT_REQUESTS = 1

# Granular timeouts
HTTP_TIMEOUT_TOTAL = 20
HTTP_TIMEOUT_CONNECT = 10
# The C2C subscription POST is intrinsically slow: the Legrand cloud validates
# the webhook endpoint (calls it) before answering, routinely exceeding the
# standard 20s. Give that one call a longer ceiling; its retries are owned by
# the C2C backoff schedule (see _schedule_c2c_retry), not the HTTP layer.
HTTP_TIMEOUT_SUBSCRIPTION = 45

# Proactive token refresh: renew the access token this many seconds before it
# actually expires. Absorbs host-clock skew and in-flight latency, and — because
# the token TTL is ~1h — avoids the counted 401 a lazy (reactive) refresh pays
# on the first request after every expiry.
TOKEN_REFRESH_MARGIN = 120

# Failure logging is tracked per *call kind*: the method plus the endpoint path
# with every id replaced by a placeholder, e.g. "POST /plants/{id}/subscription".
# In the Legrand paths an id always follows one of these segments
# (/plants/{id}, .../value/{id}, /subscription/{id}). Grouping by kind lets a
# persistent failure log once instead of once per plant/module and per cycle,
# and keeps plant/module ids out of WARNING-and-above lines.
_ID_PARENT_SEGMENTS = ("plants", "value", "subscription")
_ID_PLACEHOLDER = "{id}"


def _call_kind(method: str, url: str) -> str:
    """Return the id-free call kind of a request, e.g. 'GET /plants/{id}/topology'."""
    path = urlparse(url).path
    if path.startswith(THERMOSTAT_API_ENDPOINT):
        path = path[len(THERMOSTAT_API_ENDPOINT):]
    segments = []
    previous = ""
    for segment in path.split("/"):
        segments.append(
            _ID_PLACEHOLDER if segment and previous in _ID_PARENT_SEGMENTS else segment
        )
        previous = segment
    return f"{method} {'/'.join(segments)}"


# Stands in for the host of a user's URL in log lines.
_REDACTED_HOST = "***"


def redact_url(url: str) -> str:
    """Return ``url`` with its host masked, keeping scheme and path.

    The webhook URL carries the user's own domain; logs keep only what helps
    diagnosis, e.g. "https://***/api/webhook/<webhook id>".
    """
    parts = urlsplit(url or "")
    return urlunsplit((parts.scheme, _REDACTED_HOST if parts.netloc else "", parts.path, "", ""))


def mask_id(value: str) -> str:
    """Return a short masked id for log lines, e.g. "…1a2b" (last chars only)."""
    return f"…{(value or '')[-PLANT_ID_LOG_SUFFIX_LEN:]}"


def mask_plant_id(plant_id: str) -> str:
    """Return a short masked plant id for log lines, e.g. "plant …1a2b".

    The only fallback for naming a plant whose name is unknown: full plant ids
    are never printed at INFO and above.
    """
    return f"plant {mask_id(plant_id)}"


def _log_path(url: str) -> str:
    """Return the request path for DEBUG lines with the plant id masked.

    Module ids are kept (DEBUG only, they help trace one thermostat); the plant
    id, which identifies the installation, is never printed in full.
    """
    path = urlparse(url).path
    if path.startswith(THERMOSTAT_API_ENDPOINT):
        path = path[len(THERMOSTAT_API_ENDPOINT):]
    segments = path.split("/")
    return "/".join(
        mask_id(segment) if segment and index and segments[index - 1] == "plants" else segment
        for index, segment in enumerate(segments)
    )


def is_front_door_block(status: int, message: str) -> bool:
    """True for the Azure Front Door block: HTTP 403 "Request blocked".

    Caused by Legrand cookies sent back (see cloud_session.py); kept as a
    defensive check now that the session sends none. Other 403s (e.g. a
    subscription key without access) are real client errors and keep their
    own handling.
    """
    return status == 403 and message.strip().lower() == FRONT_DOOR_BLOCK_MESSAGE


def failure_signature(err: Exception) -> str:
    """What a failure is, for transition logging: 'HTTP 403' or the error class."""
    if isinstance(err, X8000ApiError) and err.status is not None:
        return f"HTTP {err.status}"
    cause = getattr(err, "__cause__", None)
    return type(cause or err).__name__


def _error_detail(content: str) -> tuple[str, str]:
    """Return (message, reference id) from a Legrand cloud error body.

    The Azure Front Door in front of the API rejects with
    {"error": {"message": "...", "id": "..."}}; the API gateway itself answers
    with a top-level {"message": "..."}. The reference id is what Legrand
    support needs to trace a rejected request. Anything else -> the raw body
    as message and no reference.
    """
    try:
        body = json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return (content or "").strip(), ""
    if not isinstance(body, dict):
        return (content or "").strip(), ""
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or ""), str(error.get("id") or "")
    return str(body.get("message") or (content or "").strip()), ""


def _coerce_datetime(value):
    """Return a tz-aware datetime from a datetime or ISO string, else None.

    The stored ``access_token_expires_on`` is a datetime on a fresh setup but an
    ISO string once reloaded from the config-entry storage; accept both.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    return dt_util.parse_datetime(value)

# QUOTA DAY
# Legrand resets the daily call quota at 00:00 UTC (source in const.py, next
# to QUOTA_DAY_LENGTH). Every daily counter (call_count, skip_count) and the
# projection follow this day, not the Home Assistant local day, so the budget
# plans against the window Legrand actually counts. Single source: api.py and
# coordinator.py both use quota_day_start()/quota_day() below.


def quota_day_start(now: datetime | None = None) -> datetime:
    """Return the start (00:00 UTC, timezone-aware) of the quota day of ``now``.

    ``now`` defaults to the current time; an aware datetime in any zone is
    converted to UTC first. Pure, safe on the event loop.
    """
    current = dt_util.utcnow() if now is None else dt_util.as_utc(now)
    return current.replace(hour=0, minute=0, second=0, microsecond=0)


def quota_day(now: datetime | None = None) -> date:
    """Return the quota day (UTC calendar date) of ``now`` (default: now)."""
    return quota_day_start(now).date()


# STORAGE CONSTANTS
# The usage store ({"date": "YYYY-MM-DD", "stats": {...}}). In 1.5.20 only the
# meaning of "date" moved from the local day to the UTC quota day, and
# _load_usage_data reads an old local date as-is with the rule documented there.
# Minor version 2 adds "yesterday_base_demand" (the demand at base of the
# previous quota day, or absent) and "auto" (the auto algorithm's choice of the
# day: {"day", "algorithm", "reason"}); "stats" gains "base_demand_offset".
# _UsageStore migrates 1.1 by leaving the new keys absent, which auto reads as
# "no history" (tiered). Older code ignores the extra keys: a downgrade is safe.
STORAGE_KEY = f"{DOMAIN}.api_usage"
STORAGE_VERSION = 1
STORAGE_MINOR_VERSION = 2
# usage_stats key of the demand accumulator: demand at base of the quota day =
# total calls + this offset (the coordinator adds W x elapsed / base each cycle
# and subtracts the calls its status reads spent). Reset with the counters.
BASE_DEMAND_OFFSET_KEY = "base_demand_offset"
# usage_stats keys of the status reads (STATUS_READS_KEY and its full-day
# marker) live in const.py, next to their store-version note (ENG-12).
SAVE_DELAY = 60  # Seconds to wait before writing to disk (Debounce)

class _UsageStore(Store):
    """Usage store with the minor-version migration (ENG-12).

    HA's Store calls _async_migrate_func on a version mismatch
    (homeassistant/helpers/storage.py, Store._async_load_data). 1.1 data has
    no demand history and no auto choice: the keys stay absent.
    """

    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict
    ) -> dict:
        """Return 1.1 data unchanged (new keys absent); other versions unsupported."""
        if old_major_version == STORAGE_VERSION and old_minor_version < STORAGE_MINOR_VERSION:
            return old_data
        raise NotImplementedError


# --- Custom Exceptions Definition ---
class X8000ApiError(Exception):
    """Base class for all API errors.

    status: HTTP status when the cloud answered, None when it did not
        (network error / timeout; the original exception is ``__cause__``).
    message / ref: the cloud's error message and request reference id
        (see _error_detail), empty when the body carried none.
    """

    def __init__(
        self, text: str = "", *, status: int | None = None,
        message: str = "", ref: str = "",
    ) -> None:
        """Keep the HTTP status and the cloud's message/ref next to the text."""
        super().__init__(text)
        self.status = status
        self.message = message
        self.ref = ref

class RateLimitError(X8000ApiError):
    """Raised when the API returns a 429 error."""


class FrontDoorBlockedError(RateLimitError):
    """The Azure Front Door in front of the API answered 403 "Request blocked".

    Root cause found 29-11: not a rate limit but the Legrand cookies
    (``dtCookie``, ``My_prod_session``) sent back by aiohttp; the cookie-less
    session of cloud_session.py removes it. Kept as defensive handling, exactly
    like a 429: no retry at any layer, the coordinator enters Cool Down.
    """

class GatewayOfflineError(X8000ApiError):
    """The Legrand cloud reports the thermostat gateway offline (404 "Gateway Offline").

    Not logged here: the coordinator knows which thermostat it is and logs only
    on the online/offline transitions.
    """

class AuthError(X8000ApiError):
    """Raised when authentication fails or token cannot be refreshed."""


class AuthBrokenError(AuthError):
    """Auth is permanently broken (dead refresh token): re-auth required.

    The coordinator maps this to ``ConfigEntryAuthFailed`` so Home Assistant
    prompts the user to re-authenticate instead of retrying forever.
    """


class AuthRetryableError(AuthError):
    """Auth failed transiently (auth-server blip): retry on the next cycle.

    The coordinator maps this to ``UpdateFailed`` and does NOT mark auth broken.
    """


class HealthFailure(Enum):
    """Why the endpoint health check failed (see EndpointHealth)."""

    HTTP = "http"        # the cloud answered with a non-200 status
    NETWORK = "network"  # no answer: connection error or timeout
    AUTH = "auth"        # the fresh token could not be used or renewed


@dataclass(frozen=True)
class EndpointHealth:
    """Outcome of check_api_endpoint_health.

    failure is None when healthy. status is the HTTP status for an HTTP
    failure; detail is the cloud's error message (HTTP) or the exception class
    name (NETWORK). The config flow turns this into a translated abort reason.
    """

    failure: HealthFailure | None = None
    status: int | None = None
    detail: str = ""

    @property
    def ok(self) -> bool:
        """True when the endpoint answered 200."""
        return self.failure is None


class _RefreshResult(Enum):
    """Outcome of a token-refresh attempt, so the 401 handler can react.

    REFRESHED -> retry the request with the new token.
    TRANSIENT -> auth server hiccup; credentials still presumed valid, fail this
                 request only and let the next scheduled poll try again.
    BROKEN    -> credentials are dead; mark auth broken and require re-auth.
    """

    REFRESHED = "refreshed"
    TRANSIENT = "transient"
    BROKEN = "broken"


class X8000Api:
    """Legrand API class with Rate Limiting, Backoff, Shared Session and Persistence."""

    def __init__(self, hass: HomeAssistant, data: dict[str, Any]) -> None:
        """Init function."""
        self.hass = hass
        self.data = data
        self.header = {
            "Authorization": self.data.get("access_token"),
            "Ocp-Apim-Subscription-Key": self.data.get("subscription_key"),
            "Content-Type": "application/json",
        }
        self._token_refresh_lock = asyncio.Lock()
        self._api_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        self.auth_broken = False

        # Proactive refresh state: when the current access token expires, so we
        # can renew it before a request would 401. May start as a datetime (fresh
        # setup) or an ISO string (reloaded from storage) -> coerce to datetime.
        self.token_expires_on = _coerce_datetime(
            self.data.get("access_token_expires_on")
        )
        # Diagnostic counter: proactive renewals that pre-empted a 401.
        self.proactive_refresh_count = 0
        
        # Diagnostic: Granular Stats for Telemetry
        # We now track a dictionary instead of a single integer.
        # "total": Global sum of calls.
        # "thermostat_id": Specific calls for that device.
        # A fresh store starts call_count and status reads together, so the
        # day counts as fully counted (new_day_usage_stats); a restored day
        # replaces this dict in _load_usage_data.
        self.usage_stats = new_day_usage_stats()
        
        # Quota day (UTC) the stats belong to; drives the daily reset.
        self._current_tracking_date = quota_day()
        # Demand at base of the previous quota day (auto algorithm), None
        # when that day was not measured. Persisted.
        self.yesterday_base_demand: float | None = None
        # The auto algorithm's choice: {"day": ISO quota day, "algorithm",
        # "reason"}. Kept by the coordinator, persisted here so a restart
        # keeps the day's choice (paced goes back to tiered only at 00:00 UTC).
        self.auto_state: dict[str, Any] = {}

        self.api_success_count = 0
        self.api_rate_limit_count = 0
        self.api_auth_fail_count = 0
        self.api_other_fail_count = 0
        self.last_call_time = None
        
        # Persistence: Initialize Store. The stored stats are loaded by
        # __init__.py (await async_load_usage_data()) BEFORE the first refresh,
        # so the load cannot race with - and overwrite - counter increments made
        # by the first update cycle.
        self._store = _UsageStore(
            hass, STORAGE_VERSION, STORAGE_KEY, minor_version=STORAGE_MINOR_VERSION
        )

        # Cookie-less session shared with auth.py: HA's shared session sends
        # Legrand's cookies back, which triggers the Front Door 403 block.
        self._session = async_get_cloud_session(hass)

        # Failure last logged per call kind (see _call_kind): the HTTP status or
        # the network-error class name. Same failure again -> DEBUG; a new one
        # -> logged at its level; success -> one INFO "recovered" line.
        self._failing_calls: dict[str, int | str] = {}

    def _note_failure(
        self, kind: str, failure: int | str, level: int, msg: str, *args: Any
    ) -> None:
        """Log a failed call at ``level`` on a transition, at DEBUG while it repeats."""
        repeated = self._failing_calls.get(kind) == failure
        self._failing_calls[kind] = failure
        _LOGGER.log(logging.DEBUG if repeated else level, msg, *args)

    def _note_success(self, kind: str) -> None:
        """Log once that a previously failing call kind works again."""
        failure = self._failing_calls.pop(kind, None)
        if failure is not None:
            _LOGGER.info("Legrand cloud call %s recovered (was failing with %s)", kind, failure)

    def _retry_level(self, kind: str) -> int:
        """Level for a per-attempt retry line: quiet while the kind is known failing."""
        return logging.DEBUG if kind in self._failing_calls else logging.WARNING

    @property
    def call_count(self) -> int:
        """Backward compatibility property for total calls."""
        return self.usage_stats.get("total", 0)

    @property
    def skip_count(self) -> int:
        """Polls skipped by Smart Polling this quota day (persisted, resets at 00:00 UTC)."""
        return self.usage_stats.get("skips", 0)

    def record_skip(self) -> None:
        """Record a poll skipped by Smart Polling.

        Kept in the same store as ``call_count`` and reset at 00:00 UTC, so
        the live diagnostic sensor and the statistics-based daily chart agree.
        The previous in-memory counter reset to 0 on every reload/restart, which
        made ``statistics: change`` sum each post-reload climb and inflate the
        daily total (e.g. 382 charted vs 77 live after several reloads).
        """
        self._check_quota_day_reset()
        self.usage_stats["skips"] = self.usage_stats.get("skips", 0) + 1
        self._save_usage_data()

    @property
    def base_demand_today(self) -> float:
        """Demand at base of the current quota day: total + accumulator offset."""
        return self.call_count + self.usage_stats.get(BASE_DEMAND_OFFSET_KEY, 0.0)

    def add_base_demand(self, delta: float) -> None:
        """Add to the demand accumulator (negative for calls spent by status reads)."""
        self.usage_stats[BASE_DEMAND_OFFSET_KEY] = (
            self.usage_stats.get(BASE_DEMAND_OFFSET_KEY, 0.0) + delta
        )
        self._save_usage_data()

    @property
    def status_read_count(self) -> int | None:
        """Calls spent by status reads this quota day, None when not fully counted.

        Persisted, resets at 00:00 UTC. None on a day not counted from its
        start (the upgrade day, polling.counted_status_reads): the coordinator
        then treats the other calls ahead as unknown.
        """
        return counted_status_reads(self.usage_stats)

    def add_status_reads(self, calls: int) -> None:
        """Count calls spent by status reads (the coordinator's _read_status)."""
        self.usage_stats[STATUS_READS_KEY] = (
            self.usage_stats.get(STATUS_READS_KEY, 0) + calls
        )
        self._save_usage_data()

    def set_auto_state(self, day: date, algorithm: str, reason: str) -> None:
        """Store the auto algorithm's choice for the quota day ``day``."""
        self.auto_state = {
            "day": day.isoformat(), "algorithm": algorithm, "reason": reason,
        }
        self._save_usage_data()

    @property
    def tracking_day(self) -> date:
        """Quota day the counters belong to."""
        return self._current_tracking_date

    def ensure_quota_day(self) -> None:
        """Roll the counters if a new quota day started (before reading them)."""
        self._check_quota_day_reset()

    async def async_load_usage_data(self) -> None:
        """Public entry point: load persisted usage stats before first refresh."""
        await self._load_usage_data()

    async def _load_usage_data(self) -> None:
        """Load API usage data from disk; reset it if its quota day is over.

        Rule: the stored stats are kept unless their date is before today's
        UTC quota day. Up to 1.5.19 the date was the local day; east of UTC an
        upgrade between local midnight and 00:00 UTC finds a stored date one
        day ahead of the UTC day. Those calls belong to the UTC day still
        running, so they are kept (never reset, never lost) and re-dated to
        today's quota day, which then resets at the next 00:00 UTC. A stored
        date behind the UTC day (a finished quota day) resets.
        """
        try:
            data = await self._store.async_load()
            if data:
                stored_date_str = data.get("date")
                # Handle migration from old integer format to new dict format
                # Use None as default to detect missing key vs empty dict
                stored_stats = data.get("stats")
                if not isinstance(stored_stats, dict):
                    # Fallback for legacy data
                    stored_stats = {"total": data.get("count", 0)}

                today = quota_day()
                # Auto choice is kept whatever the day: the coordinator compares
                # its "day" with the quota day.
                auto_state = data.get("auto")
                self.auto_state = auto_state if isinstance(auto_state, dict) else {}

                # Convert stored string back to date object for comparison
                try:
                    stored_date = datetime.strptime(stored_date_str, "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    stored_date = None

                if stored_date is not None and stored_date >= today:
                    self.usage_stats = stored_stats
                    # Ensure 'total' key exists
                    if "total" not in self.usage_stats:
                        self.usage_stats["total"] = 0
                    # Re-dated to today: see the rule in the docstring.
                    self._current_tracking_date = today
                    self.yesterday_base_demand = data.get("yesterday_base_demand")
                    _LOGGER.debug("Restored daily API stats: %s", self.usage_stats["total"])
                else:
                    # The stored day is the previous quota day: its demand is
                    # yesterday's. Any older day leaves no history.
                    if stored_date is not None and stored_date == today - timedelta(days=1):
                        self.yesterday_base_demand = stored_stats.get("total", 0) + stored_stats.get(
                            BASE_DEMAND_OFFSET_KEY, 0.0
                        )
                    else:
                        self.yesterday_base_demand = None
                    self.usage_stats = new_day_usage_stats()
                    self._current_tracking_date = today
                    _LOGGER.debug("New day detected (Stored: %s, Today: %s). Resetting API stats.", stored_date, today)
        except Exception as e:
            _LOGGER.warning("Failed to load API usage data: %s", e)

    def _save_usage_data(self) -> None:
        """Schedule a save of the API usage data (Debounced)."""
        self._store.async_delay_save(self._data_to_save, SAVE_DELAY)

    def _data_to_save(self) -> dict:
        """Return data to save to disk."""
        return {
            "date": self._current_tracking_date.isoformat(),
            "stats": self.usage_stats,
            "yesterday_base_demand": self.yesterday_base_demand,
            "auto": self.auto_state,
        }

    def _check_quota_day_reset(self):
        """Reset the daily counters when a new UTC quota day has started.

        Only a later day resets (same rule as _load_usage_data): a wall clock
        stepped back across 00:00 UTC keeps the count instead of zeroing it,
        which errs on the side of the quota.
        """
        today = quota_day()
        if today > self._current_tracking_date:
            _LOGGER.info(
                "Quota day rollover at 00:00 UTC (Old: %s, New: %s). Resetting Daily Quota.",
                self._current_tracking_date, today
            )
            # The day just ended becomes yesterday's demand when it is the
            # previous quota day; a longer gap (HA off) leaves no history.
            if self._current_tracking_date == today - timedelta(days=1):
                self.yesterday_base_demand = self.base_demand_today
            else:
                self.yesterday_base_demand = None
            self.usage_stats = new_day_usage_stats()
            self._current_tracking_date = today
            # Trigger immediate save to update the date on disk
            self._save_usage_data()

    def _increment_usage_counter(self, url: str):
        """Parse URL to identify target device and increment specific counters."""
        # Always increment global total
        self.usage_stats["total"] = self.usage_stats.get("total", 0) + 1
        
        # Attempt to extract Thermostat ID from URL
        # Pattern: .../modules/parameter/id/value/{module_id}
        # or .../value/{module_id}/programlist
        # Plain str operations on our own URL: nothing here can raise, so no
        # try/except (a silent catch-all would only hide a real bug, ENG-14).
        if "/value/" in url:
            # The ID is the next segment after 'value/'; drop any trailing
            # path such as '/programlist'.
            device_id = url.split("/value/", 1)[1].split("/")[0]
            if device_id:
                self.usage_stats[device_id] = self.usage_stats.get(device_id, 0) + 1

    async def _async_request(
        self, method: str, url: str, payload: dict | None = None,
        *, timeout: float | None = None, retry_on_timeout: bool = True,
        client_error_level: int = logging.ERROR,
    ) -> dict[str, Any]:
        """
        Wrapper for all API calls.
        Handles Rate Limiting, Session reuse, Retries, and Stats.

        timeout: per-call total-timeout override (seconds); defaults to
            HTTP_TIMEOUT_TOTAL when None.
        retry_on_timeout: when False, a timeout is not retried at this layer and
            raises immediately, so a caller with its own backoff (the C2C
            subscription) doesn't stack a long timeout on top of max_attempts.
        client_error_level: level of the transition line for a 4xx answer; a
            caller that logs its own failures (the C2C subscription) passes
            DEBUG so one failure is not reported twice.
        """
        kind = _call_kind(method, url)
        if self.auth_broken:
            _LOGGER.warning("Authentication previously broken. Skipping request %s", kind)
            self.api_auth_fail_count += 1
            raise AuthBrokenError("Authentication is broken")

        # ACQUIRE SEMAPHORE (Serialize requests)
        async with self._api_semaphore:
            # Minimal pacing to avoid bursting even before the first request
            await asyncio.sleep(0.5)

            # Renew a near-expired token before spending a counted request on a
            # guaranteed 401 (token TTL ~1h). The reactive 401 path below stays
            # as the safety net for early / unexpected expiries.
            await self._ensure_token_fresh()

            attempts = 0
            max_attempts = 3
            # 408 is the Legrand cloud's own gateway->module timeout: transient and
            # per-module, so it is retriable like a 5xx, but with a tighter cap
            # (a single retry) to avoid burning budget/latency on a genuinely slow
            # module. Each attempt still counts one call against the daily quota.
            timeout_max_attempts = 2
            current_delay = API_DELAY_SECONDS
            # A 401 gets one token refresh and one retry per request; a second
            # 401 means the fresh token is refused too -> re-auth.
            refreshed = False
            
            while attempts < max_attempts:
                attempts += 1
                
                # Runtime quota-day check (00:00 UTC)
                self._check_quota_day_reset()

                # Count physical requests (including retries) for accurate Rate Limit tracking
                # Now using the detailed incrementer
                self._increment_usage_counter(url)
                
                self.last_call_time = dt_util.utcnow()
                
                # PERSISTENCE: Schedule save on every increment
                self._save_usage_data()
                
                try:
                    request_args = {
                        "headers": self.header,
                        "timeout": aiohttp.ClientTimeout(
                            total=timeout if timeout is not None else HTTP_TIMEOUT_TOTAL,
                            connect=HTTP_TIMEOUT_CONNECT
                        )
                    }
                    if payload:
                        request_args["json"] = payload

                    _LOGGER.debug(
                        "API Call #%s | Attempt %s/%s: %s %s",
                        self.usage_stats["total"], attempts, max_attempts, method, _log_path(url)
                    )

                    # Snapshot the token this request is being sent with, so that on
                    # a 401 we can tell whether another task refreshed it while we
                    # were waiting on the refresh lock (see CASE 2 below).
                    sent_token = self.header["Authorization"]

                    async with self._session.request(method, url, **request_args) as response:
                        status_code = response.status
                        content = await response.text()

                        # CASE 1: SUCCESS (200 OK, 201 Created, 409 Conflict)
                        if status_code in (200, 201, 409):
                            self.api_success_count += 1
                            self._note_success(kind)
                            try:
                                return {"status_code": status_code, "data": json.loads(content)}
                            except json.JSONDecodeError:
                                return {"status_code": status_code, "data": {}}

                        # CASE 2: TOKEN EXPIRED (401)
                        if status_code == 401:
                            if not refreshed and attempts < max_attempts:
                                refreshed = True
                                _LOGGER.warning("401 Unauthorized on %s. Refreshing the token once...", kind)
                                
                                async with self._token_refresh_lock:
                                    # If the live token no longer matches the one we
                                    # sent, another task already refreshed it while we
                                    # waited on the lock -> just retry with the new one.
                                    if self.header["Authorization"] != sent_token:
                                        _LOGGER.debug("Token refreshed by another task. Retrying request.")
                                    else:
                                        result = await self._handle_token_refresh()
                                        if result is _RefreshResult.TRANSIENT:
                                            # Auth server blip: token/refresh_token
                                            # still presumed valid, so do NOT brick
                                            # the client. Fail just this request; the
                                            # next scheduled poll retries.
                                            self.api_auth_fail_count += 1
                                            raise AuthRetryableError("Token refresh temporarily unavailable")
                                        if result is _RefreshResult.BROKEN:
                                            _LOGGER.error("Token refresh failed. Marking auth as broken.")
                                            self.auth_broken = True
                                            self.api_auth_fail_count += 1
                                            raise AuthBrokenError("Token refresh failed")
                                        _LOGGER.info("Token refreshed and SAVED. Retrying request.")
                                continue
                            else:
                                _LOGGER.error(
                                    "401 Unauthorized on %s again after a token refresh. "
                                    "Requesting re-authentication.", kind,
                                )
                                self.api_auth_fail_count += 1
                                raise AuthBrokenError("Unauthorized after token refresh")
                        
                        # CASE 3: RATE LIMIT (429) - FATAL IMMEDIATE STOP
                        if status_code == 429:
                            _LOGGER.error("429 Rate Limit Detected on attempt %s. ABORTING RETRIES.", attempts)
                            self.api_rate_limit_count += 1
                            raise RateLimitError(
                                "Persistent Rate Limit (429) detected", status=status_code
                            )

                        # CASE 4: SERVER ERROR (5xx) or REQUEST TIMEOUT (408) - RETRIABLE
                        # 5xx retries up to max_attempts; 408 (cloud->module timeout)
                        # gets a single retry (timeout_max_attempts) to catch the blip
                        # in the SAME cycle instead of leaving the device unavailable
                        # until the next scheduled poll.
                        if status_code >= 500 or status_code == 408:
                            is_timeout = (status_code == 408)
                            retry_cap = timeout_max_attempts if is_timeout else max_attempts
                            if attempts < retry_cap:
                                _LOGGER.log(
                                    self._retry_level(kind),
                                    "%s %s on %s. Sleeping for %s seconds before retry...",
                                    "Request Timeout" if is_timeout else "Server Error",
                                    status_code, kind, current_delay
                                )
                                await asyncio.sleep(current_delay)
                                current_delay *= 2
                                continue
                            else:
                                self.api_other_fail_count += 1
                                message, ref = _error_detail(content)
                                self._note_failure(
                                    kind, status_code, logging.WARNING,
                                    "Legrand cloud call %s failed: HTTP %s after %s attempts: %s (ref %s)",
                                    kind, status_code, attempts, message or "-", ref or "-",
                                )
                                raise X8000ApiError(
                                    f"Persistent {'Timeout' if is_timeout else 'Server'} Error "
                                    f"{status_code} after {attempts} attempts",
                                    status=status_code, message=message, ref=ref,
                                )

                        # CASE 5: CLIENT ERRORS (4xx)
                        if status_code == 404 and "gateway offline" in str(content).lower():
                            self.api_other_fail_count += 1
                            raise GatewayOfflineError(f"HTTP 404: {content}", status=status_code)
                        message, ref = _error_detail(content)
                        # CASE 5a: Front Door block (403 "Request blocked"; cause:
                        # cookies, see cloud_session.py) -> defensive, same as
                        # 429: no retry, the caller enters Cool Down.
                        if is_front_door_block(status_code, message):
                            self.api_rate_limit_count += 1
                            self._note_failure(
                                kind, status_code, logging.ERROR,
                                "Legrand cloud blocked %s: HTTP 403 %s (ref %s). "
                                "Handled as a rate limit (Cool Down), no retries.",
                                kind, message, ref or "-",
                            )
                            raise FrontDoorBlockedError(
                                f"Front Door block (HTTP 403 {message})",
                                status=status_code, message=message, ref=ref,
                            )
                        self._note_failure(
                            kind, status_code, client_error_level,
                            "HTTP Client Error %s on %s: %s (ref %s)",
                            status_code, kind, message or "-", ref or "-",
                        )
                        self.api_other_fail_count += 1
                        raise X8000ApiError(
                            f"HTTP Client Error {status_code}: {message or '-'}",
                            status=status_code, message=message, ref=ref,
                        )

                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    # asyncio.TimeoutError is what aiohttp raises on the total/
                    # connect timeout (its str() is empty -> use %r for a useful
                    # log). Both are transient network conditions: retriable with
                    # backoff, NOT an "unexpected error" worth a stack trace. Note
                    # this does not swallow a genuine task cancellation, which is
                    # CancelledError (a BaseException, not caught here).
                    is_timeout = isinstance(e, asyncio.TimeoutError)
                    # A caller with its own backoff can opt out of retrying a
                    # timeout here, so a long per-call timeout isn't multiplied by
                    # max_attempts (which would block setup for minutes).
                    give_up = attempts >= max_attempts or (is_timeout and not retry_on_timeout)
                    if not give_up:
                        _LOGGER.log(
                            self._retry_level(kind),
                            "Network error on %s: %r. Sleeping %s seconds before retry...",
                            kind, e, current_delay,
                        )
                        await asyncio.sleep(current_delay)
                        current_delay *= 2
                    else:
                        self.api_other_fail_count += 1
                        self._note_failure(
                            kind, type(e).__name__, logging.WARNING,
                            "Legrand cloud call %s failed: network error %r", kind, e,
                        )
                        raise X8000ApiError(f"Network error: {e!r}") from e
                except Exception as e:
                    if isinstance(e, X8000ApiError):
                        raise e
                    _LOGGER.exception("Unexpected error during request %s", kind)
                    self.api_other_fail_count += 1
                    raise e
            
            self.api_other_fail_count += 1
            raise X8000ApiError("Request failed - Unknown loop exit")

    async def _ensure_token_fresh(self) -> None:
        """Proactively refresh the access token if it is within the expiry margin.

        Runs before a request is sent so we don't spend a counted 401 on the
        first call after the ~1h token expiry. Uncounted (hits the auth endpoint,
        not the API). No-op when the expiry is unknown (legacy entry) — the
        reactive 401 path then handles it as before.
        """
        margin = timedelta(seconds=TOKEN_REFRESH_MARGIN)

        if self.token_expires_on is None:
            return
        if dt_util.utcnow() < self.token_expires_on - margin:
            return

        async with self._token_refresh_lock:
            # Re-check under the lock: another task may have refreshed while we
            # were waiting for it.
            if (
                self.token_expires_on is not None
                and dt_util.utcnow() < self.token_expires_on - margin
            ):
                return

            _LOGGER.debug(
                "Access token near expiry (%s); refreshing proactively.",
                self.token_expires_on,
            )
            result = await self._handle_token_refresh()
            if result is _RefreshResult.REFRESHED:
                self.proactive_refresh_count += 1
            elif result is _RefreshResult.BROKEN:
                self.auth_broken = True
                self.api_auth_fail_count += 1
                raise AuthBrokenError("Proactive token refresh failed permanently")
            # TRANSIENT: keep the current token; the request proceeds and, if the
            # token really is expired, the reactive 401 path retries next cycle.

    async def _handle_token_refresh(self) -> _RefreshResult:
        """Refresh the token and persist it, classifying any failure.

        A 4xx (dead refresh token) is permanent -> BROKEN. A transient auth-server
        outage (5xx / network) is retriable -> TRANSIENT, so a passing blip no
        longer bricks the client until the integration is reloaded.
        """
        try:
            # Pass self.hass to use the shared session in auth.py
            access_token, refresh_token, expires_on = await refresh_access_token(
                self.hass, self.data
            )

            self.data["access_token"] = access_token
            self.data["refresh_token"] = refresh_token
            self.data["access_token_expires_on"] = expires_on
            self.header["Authorization"] = access_token
            # Feed the proactive-refresh scheduler with the new expiry.
            self.token_expires_on = expires_on

            entries = self.hass.config_entries.async_entries(DOMAIN)
            for entry in entries:
                if entry.data.get("client_id") == self.data.get("client_id"):
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={
                            **entry.data,
                            "access_token": access_token,
                            "refresh_token": refresh_token,
                            "access_token_expires_on": expires_on,
                        }
                    )
                    _LOGGER.debug("Persisted refreshed token to ConfigEntry storage.")
                    break

            return _RefreshResult.REFRESHED
        except TokenTransientError as e:
            _LOGGER.warning(
                "Token refresh hit a transient auth-server error; will retry "
                "next cycle without re-auth: %s", e
            )
            return _RefreshResult.TRANSIENT
        except TokenInvalidGrantError as e:
            _LOGGER.error("Token refresh rejected (refresh token dead?): %s", e)
            return _RefreshResult.BROKEN
        except Exception as e:  # pylint: disable=broad-exception-caught
            # Unexpected (e.g. corrupt config): safest to force re-auth rather
            # than loop forever on a bug.
            _LOGGER.error("Unexpected error refreshing token: %s", e)
            return _RefreshResult.BROKEN

    # --- Public Methods ---

    async def check_api_endpoint_health(self) -> EndpointHealth:
        """Probe GET /plants and report why it failed, not just that it did.

        Unexpected exceptions are not swallowed: they propagate to the caller
        (the config flow logs them with a traceback).
        """
        url = f"{DEFAULT_API_BASE_URL}{THERMOSTAT_API_ENDPOINT}{PLANTS}"
        try:
            response = await self._async_request("GET", url)
        except AuthError:
            return EndpointHealth(HealthFailure.AUTH)
        except X8000ApiError as err:
            if err.status is not None:
                return EndpointHealth(HealthFailure.HTTP, err.status, err.message)
            return EndpointHealth(
                HealthFailure.NETWORK, detail=type(err.__cause__ or err).__name__
            )
        if response["status_code"] != 200:
            return EndpointHealth(HealthFailure.HTTP, response["status_code"])
        return EndpointHealth()

    async def get_plants(self) -> dict[str, Any]:
        """GET the plants of the account (counts against the daily quota)."""
        url = f"{DEFAULT_API_BASE_URL}{THERMOSTAT_API_ENDPOINT}{PLANTS}"
        return await self._async_request("GET", url)

    async def get_topology(self, plant_id: str) -> dict[str, Any]:
        """GET the modules of one plant (counts against the daily quota)."""
        url = f"{DEFAULT_API_BASE_URL}{THERMOSTAT_API_ENDPOINT}{PLANTS}/{plant_id}{TOPOLOGY}"
        return await self._async_request("GET", url)

    async def get_chronothermostat_status(self, plant_id: str, module_id: str) -> dict[str, Any]:
        """GET the status of one thermostat module: the per-cycle poll read.

        Counts against the daily quota once per module; the API has no
        plant-wide status read (it answers 404).
        """
        url = (
            f"{DEFAULT_API_BASE_URL}"
            f"{THERMOSTAT_API_ENDPOINT}/chronothermostat/thermoregulation/"
            f"addressLocation{PLANTS}/{plant_id}/modules/parameter/id/value/{module_id}"
        )
        return await self._async_request("GET", url)

    async def set_chronothermostat_status(
        self, plant_id: str, module_id: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        """POST a command (mode, setpoint, boost) to one thermostat module.

        Counts against the daily quota; `data` is the Smarther payload.
        """
        url = (
            f"{DEFAULT_API_BASE_URL}"
            f"{THERMOSTAT_API_ENDPOINT}/chronothermostat/thermoregulation/"
            f"addressLocation{PLANTS}/{plant_id}/modules/parameter/id/value/{module_id}"
        )
        return await self._async_request("POST", url, payload=data)

    async def get_chronothermostat_programlist(self, plant_id: str, module_id: str) -> dict[str, Any]:
        """GET the program list of one thermostat module (counts against the daily quota)."""
        url = (
            f"{DEFAULT_API_BASE_URL}"
            f"{THERMOSTAT_API_ENDPOINT}/chronothermostat/thermoregulation/"
            f"addressLocation{PLANTS}/{plant_id}/modules/parameter/id/value/{module_id}/programlist"
        )
        return await self._async_request("GET", url)

    # Subscription GET/DELETE are intentionally NOT wired into unload/removal.
    # The C2C subscription is deliberately left on the Legrand side when the
    # integration is removed, so a later reinstall reuses it (re-subscribe returns
    # 409 "already active" -> handled as success in __init__). Orphans are
    # harmless: inbound webhooks don't count against the quota. These two helpers
    # exist only for an optional manual cleanup (e.g. if the external URL changes
    # across installs and old subscriptions accumulate). Do not auto-call them.
    async def get_subscriptions_c2c_notifications(self) -> dict[str, Any]:
        """GET the C2C subscriptions of the account (manual cleanup only)."""
        url = f"{DEFAULT_API_BASE_URL}{THERMOSTAT_API_ENDPOINT}/subscription"
        return await self._async_request("GET", url)

    async def set_subscribe_c2c_notifications(self, plant_id: str, data: dict[str, Any]) -> dict[str, Any]:
        """POST a C2C push subscription for one plant to the webhook in `data`.

        Legrand validates the webhook during the request, hence the longer
        timeout; 409 "already active" is treated as success by the caller.
        """
        url = f"{DEFAULT_API_BASE_URL}{THERMOSTAT_API_ENDPOINT}{PLANTS}/{plant_id}/subscription"
        # Longer ceiling for the slow webhook-validating POST; timeout retries are
        # owned by the C2C backoff (_schedule_c2c_retry), not the HTTP layer, so a
        # 45s wait isn't multiplied by max_attempts and doesn't block setup.
        # Its caller logs every failure per plant on transitions, so the 4xx
        # line here stays at DEBUG (rate limits still log at ERROR).
        return await self._async_request(
            "POST", url, payload=data,
            timeout=HTTP_TIMEOUT_SUBSCRIPTION, retry_on_timeout=False,
            client_error_level=logging.DEBUG,
        )

    # Manual cleanup only (see note above get_subscriptions_c2c_notifications).
    async def delete_subscribe_c2c_notifications(self, plant_id: str, subscription_id: str) -> dict[str, Any]:
        """DELETE one C2C subscription of a plant (manual cleanup only)."""
        url = (
            f"{DEFAULT_API_BASE_URL}"
            f"{THERMOSTAT_API_ENDPOINT}"
            f"{PLANTS}/{plant_id}/subscription/{subscription_id}"
        )
        return await self._async_request("DELETE", url)