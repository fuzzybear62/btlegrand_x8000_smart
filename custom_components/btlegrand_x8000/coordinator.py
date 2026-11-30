"""DataUpdateCoordinator for Bticino X8000."""

import logging
from datetime import timedelta
from typing import Any
from time import monotonic  # Added for debounce logic

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
# Import for direct notifications to ensure visibility during boot
from homeassistant.components import persistent_notification
from homeassistant.helpers.translation import (
    async_get_cached_translations,
    async_get_translations,
)
from homeassistant.util import dt as dt_util  # Added for diagnostic timestamps

from .api import (
    quota_day_start,
    X8000Api,
    RateLimitError,
    AuthError,
    AuthBrokenError,
    AuthRetryableError,
    GatewayOfflineError,
    X8000ApiError,
    failure_signature,
    mask_id,
    _RefreshResult,
)
from .const import (
    DOMAIN,
    QUOTA_DAY_LENGTH,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    CONF_COOL_DOWN,
    DEFAULT_COOL_DOWN,
    CONF_DEBOUNCE,
    DEFAULT_DEBOUNCE,
    CONF_NOTIFY_ERRORS,
    DEFAULT_NOTIFY_ERRORS,
    CONF_BTLG_DAILY_QUOTA,
    DEFAULT_BTLG_DAILY_QUOTA,
    CONF_PASSIVE_MULTIPLIER,
    DEFAULT_PASSIVE_MULTIPLIER,
    # Adaptive API-budget throttling tiers (all derived from the two user knobs)
    ECONOMY_BUDGET_FRACTION,
    SURVIVAL_BUDGET_FRACTION,
    ECONOMY_INTERVAL_FACTOR,
    SURVIVAL_INTERVAL_FACTOR,
    TIER_OFF,
    TIER_NORMAL,
    TIER_ECONOMY,
    TIER_SURVIVAL,
    TIER_FROZEN,
    # Smart Energy Saving select (off / tiered / paced / auto)
    CONF_POLLING_ALGORITHM,
    DEFAULT_POLLING_ALGORITHM,
    ALGORITHM_OFF,
    ALGORITHM_TIERED,
    ALGORITHM_PACED,
    ALGORITHM_AUTO,
    TIER_PACED,
    C2C_SLOW_RETRY,
    # Problems shown in the UI (persistent notifications)
    NOTIFICATION_ID_COOL_DOWN,
    NOTIFICATION_ID_GATEWAY_OFFLINE,
    NOTIFICATION_ID_API_ERROR,
    NOTIFICATION_ID_BUDGET_FROZEN,
    NOTIFICATION_TRANSLATION_CATEGORY,
    NOTIFICATION_COOL_DOWN,
    NOTIFICATION_GATEWAY_OFFLINE,
    NOTIFICATION_API_ERROR,
    NOTIFICATION_BUDGET_FROZEN,
    NOTIFICATION_SOURCE_C2C,
)

from .polling import (
    ZoneSnapshot,
    auto_day_start,
    auto_in_day_switch,
    base_demand,
    forward_projection,
    frozen_threshold,
    is_due,
    is_passive_mode,
    known_c2c_calls,
    linear_projection,
    other_calls_ahead,
    paced_interval,
    paced_reserve,
    zone_snapshot,
)

_LOGGER = logging.getLogger(__name__)

def program_number(value: Any) -> int | None:
    """Return a Legrand program number as int, or None when it is not one.

    The status reports the active program as a string ("2") while the program
    list carries ints (2): entities compare programs through this helper.
    """
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


class X8000Coordinator(DataUpdateCoordinator):
    """Class to manage fetching Bticino data."""

    def __init__(
        self,
        hass: HomeAssistant,
        api: X8000Api,
        entry: ConfigEntry,
    ) -> None:
        """Initialize the coordinator."""
        self.api = api
        self.entry = entry
        self.plant_map: dict[str, list[str]] = {}
        # topology_id -> user-facing thermostat name, for log lines.
        self.topology_names: dict[str, str] = {}
        # Thermostats whose gateway the Legrand cloud reports offline. Log only
        # on transitions; their last-known data is dropped so they go unavailable.
        self.offline_topologies: set[str] = set()
        # topology_id -> failure signature ('HTTP 500', 'TimeoutError') of a
        # device whose API calls are failing. Logged on transitions only.
        self.api_failures: dict[str, str] = {}

        # Load tuning configuration from entry.options (falling back to defaults).

        # 1. Update Interval (Normal polling)
        # Read from Options (user settings), fallback to Default (15 min)
        update_minutes = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL)
        self.normal_interval = timedelta(minutes=update_minutes)

        # 2. Cool Down Interval (Wait time after Ban)
        # Read from Options, fallback to Default (60 min)
        cool_down_minutes = entry.options.get(CONF_COOL_DOWN, DEFAULT_COOL_DOWN)
        self.cool_down_interval = timedelta(minutes=cool_down_minutes)

        # 3. Webhook Debounce (Traffic Control)
        # Read from Options, fallback to Default (1.0 sec)
        self.debounce_time = entry.options.get(CONF_DEBOUNCE, DEFAULT_DEBOUNCE)

        # 4. Error Notifications (User Experience)
        # Read from Options, fallback to Default (True/ON)
        self.notify_errors = entry.options.get(CONF_NOTIFY_ERRORS, DEFAULT_NOTIFY_ERRORS)

        # 5. Daily API Quota (Smart Scheduling)
        # Read from Options, fallback to Default (500 calls)
        # This enables the 'Daily API Quota' number entity to work.
        self.daily_api_quota = entry.options.get(CONF_BTLG_DAILY_QUOTA, DEFAULT_BTLG_DAILY_QUOTA)

        # 6. Passive Zone Multiplier (Smart Scheduling)
        # OFF / antifrost zones are polled this many times slower than active ones.
        # Read from Options, fallback to Default (4x).
        self.passive_multiplier = entry.options.get(
            CONF_PASSIVE_MULTIPLIER, DEFAULT_PASSIVE_MULTIPLIER
        )

        # 7. Smart Energy Saving: polling algorithm (off / tiered / paced /
        # auto). The only stored setting; smart_polling_enabled derives from it.
        self.polling_algorithm = entry.options.get(
            CONF_POLLING_ALGORITHM, DEFAULT_POLLING_ALGORITHM
        )

        # ---------------------------------------------------------------
        
        # Build a map of Plant IDs to Topology IDs (Thermostats) 
        # based on the user selection stored in the config entry.
        # This allows us to iterate specifically over the devices the user cares about.
        if "selected_thermostats" in entry.data:
            for plant_data in entry.data["selected_thermostats"]:
                plant_id = list(plant_data.keys())[0]
                thermo_data = list(plant_data.values())[0]
                topology_id = thermo_data.get("id")
                
                if plant_id not in self.plant_map:
                    self.plant_map[plant_id] = []
                self.plant_map[plant_id].append(topology_id)
                self.topology_names[topology_id] = thermo_data.get("name") or topology_id

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=self.normal_interval,
        )

        # Debounce and Diagnostics initialization
        self._last_webhook_mono = 0.0
        self._last_webhook_time = None
        # Trailing-edge debounce: the latest payload seen during a burst and the
        # pending flush handle. Guarantees the FINAL state of a burst is applied
        # (leading-edge-only dropping left the coordinator on stale intermediate
        # state until the next scheduled poll).
        self._pending_webhook_data: dict[str, Any] | None = None
        self._webhook_flush_handle = None
        
        # Track when each specific thermostat was last updated (for Smart Polling)
        self._last_update_time: dict[str, Any] = {}
        
        # Diagnostic counter for Smart Polling efficiency lives in the API client
        # (persisted + reset at 00:00 UTC, exactly like call_count) and is
        # surfaced through the ``skipped_count`` property below.

        # Smart-polling diagnostics: expose the current throttling state and the
        # intervals actually being enforced, so effectiveness is measurable.
        self.current_tier: str = TIER_OFF if not self.smart_polling_enabled else TIER_NORMAL
        self.current_interval_active: timedelta = self.normal_interval
        self.current_interval_passive: timedelta = self.normal_interval * self.passive_multiplier

        # Explicit flag for Rate Limit state.
        # This allows other components (like number.py) to know if we are currently
        # in a "Ban" state without guessing based on interval times.
        self.in_cool_down = False

        # Algorithm in use this cycle (tiered / paced), None while smart
        # polling is off. Set at the start of every cycle.
        self.active_algorithm: str | None = (
            ALGORITHM_TIERED if self.smart_polling_enabled else None
        )
        # Paced tick of the last cycle: restored on Cool Down recovery.
        self._paced_interval: timedelta = self.normal_interval
        # Zones by polling class and their read weight W (ENG-01: the one
        # count). Taken at the start of every cycle and whenever the listeners
        # are notified (end of a cycle, webhook, command); the algorithm, the
        # projections and the Active Thermostats sensor all read it.
        self.zones: ZoneSnapshot = self._zone_snapshot()
        # Start of the previous cycle, for the demand accumulator.
        self._last_cycle_time = None
        # Scheduled C2C slow retry: (next attempt UTC, failing plants), or None.
        # Kept by __init__._schedule_c2c_retry; the paced budget counts it.
        self.c2c_slow_retry_plan: tuple[Any, int] | None = None

    @property
    def smart_polling_enabled(self) -> bool:
        """True unless Smart Energy Saving is off (derived, never stored: ENG-01)."""
        return self.polling_algorithm != ALGORITHM_OFF

    @property
    def yesterday_base_demand(self) -> float | None:
        """Demand at base of the previous quota day (auto's input), or None."""
        return self.api.yesterday_base_demand

    @property
    def auto_reason(self) -> str | None:
        """Code and figures of the auto decision of the day; None unless auto."""
        if self.polling_algorithm != ALGORITHM_AUTO:
            return None
        return self.api.auto_state.get("reason")

    def _zone_snapshot(self) -> ZoneSnapshot:
        """Count the zones from the modes of the last known data.

        A zone with no data yet is "unread": polled as active at the next cycle.
        """
        data = self.data or {}
        modes = []
        for topology_ids in self.plant_map.values():
            for topology_id in topology_ids:
                zone = data.get(topology_id)
                modes.append(None if zone is None else (zone.get("mode") or ""))
        return zone_snapshot(modes, self.passive_multiplier)

    @callback
    def async_update_listeners(self) -> None:
        """Refresh the zone snapshot, then notify the entities.

        DataUpdateCoordinator calls this after a cycle stored its data and from
        async_set_updated_data (webhook); notify_listeners_only (after a command
        and its apply_optimistic patch) calls it too. So every change of the
        modes reaches the snapshot before any entity reads it.
        """
        self.zones = self._zone_snapshot()
        super().async_update_listeners()

    def _resolve_algorithm(self, now) -> str | None:
        """Return the algorithm of this cycle: tiered, paced, or None (smart off).

        Auto decides once per quota day from yesterday's demand at base and may
        switch tiered -> paced inside the day; paced goes back to tiered only
        at the next 00:00 UTC. The choice is persisted in the usage store.
        """
        if not self.smart_polling_enabled:
            return None
        if self.polling_algorithm not in (ALGORITHM_PACED, ALGORITHM_AUTO):
            return ALGORITHM_TIERED
        # Roll the counters first: the first tick after 00:00 UTC must pace
        # (and decide) on the new day, not on yesterday's count.
        self.api.ensure_quota_day()
        if self.polling_algorithm == ALGORITHM_PACED:
            return ALGORITHM_PACED

        quota = self.daily_api_quota
        today = self.api.tracking_day
        state = self.api.auto_state
        if state.get("day") != today.isoformat() or state.get("algorithm") not in (
            ALGORITHM_TIERED, ALGORITHM_PACED
        ):
            algorithm, reason = auto_day_start(
                self.api.yesterday_base_demand, state.get("algorithm"), quota
            )
            self.api.set_auto_state(today, algorithm, reason)
            _LOGGER.info("Polling algorithm auto: %s for today (%s)", algorithm, reason)
        elif state["algorithm"] == ALGORITHM_TIERED:
            reason = auto_in_day_switch(self._demand_at_base(now), quota, now)
            if reason:
                self.api.set_auto_state(today, ALGORITHM_PACED, reason)
                _LOGGER.info("Polling algorithm auto: switching to paced (%s)", reason)
        return self.api.auto_state["algorithm"]

    def _account_base_demand(self, now) -> None:
        """Add this cycle's demand at base (W x elapsed / base) to the day's total.

        The first cycle after a (re)start counts one base tick. The calls the
        status reads actually spend are subtracted in _read_status, so the
        day's demand is every other call plus the reads polling at base would
        have made. No API call.
        """
        elapsed = (
            self.normal_interval if self._last_cycle_time is None
            else now - self._last_cycle_time
        )
        self._last_cycle_time = now
        self.api.add_base_demand(
            base_demand(self.zones.weight, elapsed, self.normal_interval)
        )

    def _paced_cycle(self, now) -> tuple[bool, timedelta, timedelta, int]:
        """Compute the paced tick; return (frozen, active, passive interval, remaining).

        I = max(base, W x T / B), with T the time to 00:00 UTC and B the quota
        minus the calls used and the reserve for the non-read calls left today
        (polling.paced_reserve: the scheduled C2C slow retries or the other
        calls at today's rate, whichever is larger).
        Frozen when the remaining calls fall below the common floor or no
        budget is left; the tick then stays at base (frozen cycles cost no call).
        Sets update_interval (applies from the next tick) unless in Cool Down.
        """
        quota = self.daily_api_quota
        used = self.api.call_count
        remaining = quota - used
        day_end = quota_day_start(now) + QUOTA_DAY_LENGTH
        plan = self.c2c_slow_retry_plan
        known = known_c2c_calls(
            plan[0] if plan else None, plan[1] if plan else 0,
            day_end, timedelta(seconds=C2C_SLOW_RETRY),
        )
        reserve = paced_reserve(known, self._other_calls_ahead(now))
        interval = paced_interval(
            self.normal_interval, day_end - now, self.zones.weight, quota, used, reserve
        )
        frozen = remaining < frozen_threshold(quota) or interval is None
        if frozen:
            tick = self.normal_interval
            self.current_tier = TIER_FROZEN
            _LOGGER.warning(
                "API BUDGET EXHAUSTED (%d left, %d reserved for other calls). Freezing "
                "scheduled polling until the quota reset at 00:00 UTC; relying on webhook push.",
                remaining, round(reserve),
            )
        else:
            tick = interval
            self.current_tier = TIER_PACED
            _LOGGER.debug(
                "Paced polling: tick %.1f min (%d left, %d reserved for other calls, "
                "%d C2C retries due)",
                tick.total_seconds() / 60, remaining, round(reserve), known,
            )
        self._paced_interval = tick
        if not self.in_cool_down:
            self.update_interval = tick
        return frozen, tick, tick * self.passive_multiplier, remaining

    def set_polling_algorithm(self, option: str) -> None:
        """Apply the Smart Energy Saving option chosen by the user.

        Leaving paced (to off or tiered) restores the base tick at once (unless
        in Cool Down); auto keeps the tick until the next cycle resolves it;
        the next cycle resolves the algorithm, so the caller requests a refresh.
        """
        self.polling_algorithm = option
        if (
            self.active_algorithm == ALGORITHM_PACED
            and option in (ALGORITHM_OFF, ALGORITHM_TIERED)
            and not self.in_cool_down
        ):
            self.update_interval = self.normal_interval

    def _interval_after_cool_down(self) -> timedelta:
        """Tick restored on Cool Down recovery: paced I, or base for tiered / off."""
        if self.active_algorithm == ALGORITHM_PACED:
            return self._paced_interval
        return self.normal_interval

    async def _read_status(self, plant_id: str, topology_id: str) -> dict[str, Any]:
        """Read one thermostat's status; subtract its calls from the demand accumulator.

        The demand at base replaces what polling actually spends, so the calls
        of a status read (retries included) are taken out of the day's total;
        they are also counted as status reads, for the forward projection.
        A quota-day rollover during the read makes the delta negative: then the
        calls belong to the new day's count and nothing is subtracted.
        """
        before = self.api.call_count
        try:
            return await self.api.get_chronothermostat_status(plant_id, topology_id)
        finally:
            spent = self.api.call_count - before
            if spent > 0:
                self.api.add_base_demand(-spent)
                self.api.add_status_reads(spent)

    async def _async_update_data(self) -> dict[str, Any]:
        """
        Fetch data from API sequentially.
        
        This method implements a 'Fail-Fast' logic: if a critical error (like Auth or Rate Limit)
        occurs on ONE device, the entire update cycle is aborted immediately.
        This prevents 'hammering' the API with further requests that would guaranteed fail.
        """
        data = {}
        now = dt_util.utcnow()  # Capture time at start of cycle
        
        # FAIL FAST CHECK 1:
        # Check if authentication is known to be broken from previous attempts.
        if self.api.auth_broken:
            _LOGGER.error("Auth is broken. Aborting update cycle.")
            # auth_broken is only set on a permanent failure (dead refresh token),
            # so surface it as a reauth request rather than a transient UpdateFailed.
            raise ConfigEntryAuthFailed("Authentication broken")

        # --- BUDGET SAFETY NET (Stateless Budget Awareness) ---
        # Derive dynamic intervals from the remaining daily quota. The tiers and
        # their thresholds are computed from the two user knobs (normal_interval
        # and daily_api_quota) so they scale coherently with any user setting.
        # Passive (OFF / antifrost) zones are always self.passive_multiplier x
        # slower than active ones, mirroring normal mode.
        #
        # 'frozen' is the end-of-day safety floor: when almost no budget is left
        # we stop scheduled polling entirely and rely on the (free) webhook push,
        # which prevents a self-inflicted rate-limit ban before the 00:00 UTC reset.

        # Polling algorithm of this cycle (tiered / paced / None = smart off),
        # then this cycle's demand at base (auto's input for tomorrow).
        # Zones of this cycle, from the last known modes (ENG-01: one count).
        self.zones = self._zone_snapshot()
        previous_algorithm = self.active_algorithm
        algorithm = self._resolve_algorithm(now)
        self.active_algorithm = algorithm
        self._account_base_demand(now)
        paced = algorithm == ALGORITHM_PACED
        # Leaving paced (manual switch, auto at 00:00 UTC, smart polling off):
        # back to the base tick. The setter applies from the next tick.
        if previous_algorithm == ALGORITHM_PACED and not paced and not self.in_cool_down:
            self.update_interval = self.normal_interval

        # Default: use the user-configured base interval (Normal / smart off).
        current_interval_active = self.normal_interval
        current_interval_passive = self.normal_interval * self.passive_multiplier
        # Tier of the previous cycle, to notify only on entering / leaving frozen.
        was_frozen = self.current_tier == TIER_FROZEN
        self.current_tier = TIER_OFF if not self.smart_polling_enabled else TIER_NORMAL
        frozen = False

        if paced:
            # PACED: constant pace on the daily budget; no economy/survival,
            # no veto; the frozen floor is shared with tiered.
            (
                frozen, current_interval_active, current_interval_passive, remaining
            ) = self._paced_cycle(now)
        elif self.smart_polling_enabled:
            remaining = self.daily_api_quota - self.api.call_count

            # Derived tier thresholds (calls) and the frozen floor.
            thr_economy = self.daily_api_quota * ECONOMY_BUDGET_FRACTION
            thr_survival = self.daily_api_quota * SURVIVAL_BUDGET_FRACTION
            thr_frozen = frozen_threshold(self.daily_api_quota)

            # Time-aware pacing veto (RELAXATION ONLY). If, at the current pace,
            # we are projected to finish the day within the quota, we are
            # demonstrably on track: do NOT throttle (economy/survival) even
            # though the absolute remaining budget looks low. This removes the
            # main failure mode of a purely-absolute model (needless throttling
            # late in the quota day, e.g. 90 calls left an hour before 00:00 UTC). It can only relax,
            # never tighten, so a one-off burst (which raises the projection)
            # simply falls through to the absolute tiers. The frozen floor is
            # NOT subject to the veto: it is the absolute last-resort guard
            # against actually hitting zero.
            on_track = self.linear_projected_calls < self.daily_api_quota

            if remaining < thr_frozen:
                # FROZEN: skip all scheduled polls this cycle; webhooks keep data fresh.
                frozen = True
                self.current_tier = TIER_FROZEN
                if _LOGGER.isEnabledFor(logging.WARNING):
                    _LOGGER.warning(
                        "API BUDGET EXHAUSTED (%d left). Freezing scheduled polling "
                        "until the quota reset at 00:00 UTC; relying on webhook push.",
                        remaining,
                    )
            elif on_track:
                # Pacing says we are within budget -> stay at Normal cadence.
                if (remaining < thr_economy) and _LOGGER.isEnabledFor(logging.DEBUG):
                    _LOGGER.debug(
                        "Budget low (%d left) but on track (projected %d <= quota %d); "
                        "pacing veto keeps Normal cadence.",
                        remaining,
                        self.linear_projected_calls,
                        self.daily_api_quota,
                    )
            elif remaining < thr_survival:
                current_interval_active = self.normal_interval * SURVIVAL_INTERVAL_FACTOR
                current_interval_passive = current_interval_active * self.passive_multiplier
                self.current_tier = TIER_SURVIVAL
                if _LOGGER.isEnabledFor(logging.WARNING):
                    _LOGGER.warning(
                        "CRITICAL API BUDGET (%d left). Enforcing survival intervals (%dm/%dm).",
                        remaining,
                        current_interval_active.total_seconds() / 60,
                        current_interval_passive.total_seconds() / 60,
                    )
            elif remaining < thr_economy:
                current_interval_active = self.normal_interval * ECONOMY_INTERVAL_FACTOR
                current_interval_passive = current_interval_active * self.passive_multiplier
                self.current_tier = TIER_ECONOMY
                if _LOGGER.isEnabledFor(logging.INFO):
                    _LOGGER.info(
                        "Low API Budget (%d left). Enforcing economy intervals (%dm/%dm).",
                        remaining,
                        current_interval_active.total_seconds() / 60,
                        current_interval_passive.total_seconds() / 60,
                    )

        # Budget-exhausted notification on the transitions only.
        if frozen and not was_frozen:
            self._notify(
                self._budget_frozen_id, NOTIFICATION_BUDGET_FROZEN,
                remaining=str(remaining),
            )
        elif was_frozen and not frozen:
            self._dismiss(self._budget_frozen_id)

        # Publish the enforced intervals for the diagnostic sensors.
        self.current_interval_active = current_interval_active
        self.current_interval_passive = current_interval_passive

        # --------------------------------------------------------

        _LOGGER.debug("Starting sequential update for %s plants", len(self.plant_map))

        for plant_id, topology_ids in self.plant_map.items():
            for topology_id in topology_ids:
                
                # FAIL FAST CHECK 2:
                # Double check inside the loop in case auth broke during the previous iteration.
                if self.api.auth_broken:
                    raise ConfigEntryAuthFailed("Authentication broke during update")

                # --- SMART ENERGY SAVING LOGIC ---
                should_update = True

                # FROZEN tier: budget almost exhausted. Skip every scheduled poll
                # this cycle and lean on the free webhook push. We still require
                # prior data so entities keep their last known value.
                if frozen and self.data and topology_id in self.data:
                    should_update = False
                    self.api.record_skip()
                    _LOGGER.debug("Smart Polling: FROZEN, skipping scheduled poll for %s", topology_id)

                # Only apply logic if enabled AND we have previous data AND not in emergency cool down
                elif self.smart_polling_enabled and self.data and not self.in_cool_down:
                    last_data = self.data.get(topology_id)
                    last_update = self._last_update_time.get(topology_id)

                    if last_data and last_update:
                        # Check status: "Active" (Heating/Cooling) vs "Passive" (Off)
                        mode = last_data.get("mode", "").lower()
                        # Treat 'off' and 'protection' (antifrost) as passive
                        is_passive = is_passive_mode(mode)
                        
                        # Calculate specific interval for this device using DYNAMIC intervals
                        if is_passive:
                            required_interval = current_interval_passive
                        else:
                            required_interval = current_interval_active
                        
                        # Check if it's time to update. Paced: due rule with
                        # half-tick tolerance (the tick drifts every cycle).
                        if paced:
                            not_due = not is_due(
                                now - last_update, current_interval_active,
                                self.passive_multiplier if is_passive else 1,
                            )
                        else:
                            not_due = now - last_update < required_interval
                        if not_due:
                            should_update = False
                            # Increment diagnostic counter
                            self.api.record_skip()
                            _LOGGER.debug(
                                "Smart Polling: Skipping %s (Mode: %s). Next update in %.1f min.", 
                                topology_id, mode, 
                                (required_interval - (now - last_update)).total_seconds() / 60
                            )

                if not should_update:
                    # IMPORTANT: Even if we skip the API call, we must copy the OLD data
                    # to the new dataset, otherwise the entity will become 'Unavailable'.
                    if self.data and topology_id in self.data:
                        data[topology_id] = self.data[topology_id]
                    continue

                try:
                    # Request status from API
                    response = await self._read_status(plant_id, topology_id)
                    
                    status_code = response.get("status_code")
                    
                    # 1. Handle Rate Limit returned as status code (Legacy/Fallback check)
                    # This catches cases where the API returns 429 without raising an exception.
                    if status_code == 429:
                        self._trigger_rate_limit_abort(plant_id, topology_id, "HTTP 429 Status Code returned")

                    if status_code == 200:
                        # SUCCESS: Check if we need to recover from Cool Down mode.
                        # Check the explicit flag instead of comparing intervals.
                        if self.in_cool_down:
                            _LOGGER.info("API request successful. Resetting update interval.")
                            
                            # Reset flag and restore the interval of the
                            # algorithm in use (base, or the paced tick).
                            self.in_cool_down = False
                            self.update_interval = self._interval_after_cool_down()
                            
                            # Dismiss the global persistent notification automatically if we recovered
                            self._dismiss(NOTIFICATION_ID_COOL_DOWN)

                        chrono_list = response.get("data", {}).get("chronothermostats", [])
                        if chrono_list:
                            self._mark_gateway_online(topology_id, "poll")
                            # Save data using the flat topology_id key
                            data[topology_id] = chrono_list[0]
                            # Update timestamp for Smart Polling
                            self._last_update_time[topology_id] = now
                        else:
                            # 200 OK but no chronothermostat payload: nothing to store,
                            # so the device would silently fall through to the
                            # preserve/unavailable path. Surface it instead of
                            # swallowing it, since it is indistinguishable from a
                            # transient glitch without a log line.
                            _LOGGER.warning(
                                "Empty chronothermostat payload for %s (HTTP 200, no data). "
                                "Keeping last-known state.",
                                self._label(topology_id)
                            )
                    else:
                        _LOGGER.warning(
                            "Update failed for %s. Status code: %s",
                            self._label(topology_id),
                            status_code
                        )
                
                # 2. Handle Custom Exceptions from api.py (Robust & Typed handling)
                except RateLimitError as err:
                    # Dedicated handler for our custom RateLimitError exception
                    self._trigger_rate_limit_abort(plant_id, topology_id, str(err))

                except AuthRetryableError as err:
                    # Transient auth-server blip. The stored token/refresh_token are
                    # presumed still valid, so do NOT set auth_broken and do NOT ask
                    # for reauth: fail just this cycle and let the next poll retry.
                    _LOGGER.warning(
                        "Transient auth error on %s: %s. Retrying next cycle.",
                        self._label(topology_id), err,
                    )
                    raise UpdateFailed(f"Auth temporarily unavailable: {err}")

                except AuthBrokenError as err:
                    # Permanent failure (dead refresh token). api.py already set
                    # auth_broken. Surface a reauth request so HA prompts the user
                    # to re-link the account instead of silently retrying forever.
                    _LOGGER.error("Authentication broken on %s: %s. Requesting reauth.", self._label(topology_id), err)
                    self.api.auth_broken = True
                    raise ConfigEntryAuthFailed(f"Auth broken: {err}")

                except AuthError as err:
                    # Defensive fallback for any untyped AuthError: treat as broken
                    # (safer to prompt reauth than to loop on a bad token).
                    _LOGGER.error("Authentication error on %s: %s. Requesting reauth.", self._label(topology_id), err)
                    self.api.auth_broken = True
                    raise ConfigEntryAuthFailed(f"Auth Error: {err}")

                except GatewayOfflineError as err:
                    # Device-side outage (thermostat off the Legrand cloud), not an
                    # integration fault. Warn once on the transition, then stay
                    # quiet; no last-known fallback below, so it goes unavailable.
                    if topology_id not in self.offline_topologies:
                        self.offline_topologies.add(topology_id)
                        _LOGGER.warning(
                            "Thermostat %s: gateway offline on the Legrand cloud (%s). "
                            "Entities unavailable until it reconnects.",
                            self._label(topology_id), err,
                        )
                        self._notify(
                            NOTIFICATION_ID_GATEWAY_OFFLINE + topology_id,
                            NOTIFICATION_GATEWAY_OFFLINE,
                            device=self._label(topology_id),
                        )
                    else:
                        _LOGGER.debug("Thermostat %s still offline", self._label(topology_id))

                except X8000ApiError as err:
                    # Error once per new failure, then quiet until it changes or
                    # recovers (see _mark_gateway_online).
                    signature = failure_signature(err)
                    if self.api_failures.get(topology_id) != signature:
                        self.api_failures[topology_id] = signature
                        _LOGGER.error("API Error on %s: %s", self._label(topology_id), err)
                        self._notify(
                            NOTIFICATION_ID_API_ERROR + topology_id,
                            NOTIFICATION_API_ERROR,
                            device=self._label(topology_id),
                            error=signature,
                        )
                    else:
                        _LOGGER.debug("API Error on %s still failing: %s", self._label(topology_id), err)
                    # For generic API errors (e.g. 500, timeout), we log but continue
                    # to the next device, as it might be a temporary single-device glitch.
                
                except UpdateFailed:
                    # Our own abort (inline 429 at the top of this try, or the
                    # AuthError handler) already fired the event / notification and
                    # updated the listeners. Propagate it directly so the generic
                    # net below does NOT re-run _trigger_rate_limit_abort and
                    # double-fire the {DOMAIN}_event bus event.
                    raise

                except Exception as err:
                    # 3. SAFETY NET: Catch generic exceptions that look like Rate Limits.
                    # This fixes the issue where the loop continued if the exception type wasn't perfect
                    # but the message clearly indicated a 429 error.
                    err_msg = str(err)
                    if "429" in err_msg or "Rate Limit" in err_msg:
                         self._trigger_rate_limit_abort(plant_id, topology_id, f"Generic Exception: {err_msg}")
                    
                    # Catch-all for truly unexpected crashes to prevent the loop from dying silently
                    _LOGGER.exception("Unexpected exception updating %s", self._label(topology_id))

                # PRESERVE LAST-KNOWN STATE: if this device produced no fresh data
                # this cycle (a per-device X8000ApiError or an unexpected
                # exception that logged-and-continued), fall back to the previous
                # value so the entity keeps its last reading instead of flipping to
                # 'Unavailable' over a transient single-device glitch. The skip and
                # success paths already populate data[topology_id]; this only fills
                # the gap left by the log-and-continue error branches.
                # Not for an offline gateway: its last reading is stale for an
                # unknown time, so it must show unavailable (post-boot too).
                if (
                    topology_id not in data
                    and topology_id not in self.offline_topologies
                    and self.data
                    and topology_id in self.data
                ):
                    data[topology_id] = self.data[topology_id]

        if not data:
            # Debug level to avoid noise during known outages
            _LOGGER.debug("Update cycle finished but no data was retrieved.")
            
        return data

    def command_error(
        self,
        key: str,
        topology_id: str,
        error: Exception | None = None,
        **placeholders: str,
    ) -> HomeAssistantError:
        """Build the error a command raises so the UI shows it to the user who acted.

        ``key`` is a translation key under "exceptions" (EXC_* in const.py);
        the frontend receives translation_domain/key/placeholders with the
        error (websocket_api connection.async_handle_exception). {device} is
        the thermostat's label (_label), {error} the cause when given. The
        caller keeps its own log line.
        """
        if error is not None:
            placeholders["error"] = str(error)
        return HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=key,
            translation_placeholders={"device": self._label(topology_id), **placeholders},
        )

    def _label(self, topology_id: str) -> str:
        """Log label: the thermostat name, e.g. 'Living'; never the full id.

        A thermostat without a name falls back to a masked id ('…1a2b'), so
        module ids stay out of INFO-and-above lines.
        """
        name = self.topology_names.get(topology_id)
        return name if name and name != topology_id else mask_id(topology_id)

    def _mark_gateway_online(self, topology_id: str, source: str) -> None:
        """Clear the offline and API-failure flags on fresh data, logging each recovery once.

        Also dismisses the matching notifications (gateway offline, API error)
        on the same transitions.
        """
        failed_with = self.api_failures.pop(topology_id, None)
        if failed_with:
            _LOGGER.info(
                "Thermostat %s API calls recovered (was failing with %s)",
                self._label(topology_id), failed_with,
            )
            self._dismiss(NOTIFICATION_ID_API_ERROR + topology_id)
        if topology_id in self.offline_topologies:
            self.offline_topologies.discard(topology_id)
            _LOGGER.info("Thermostat %s back online (%s)", self._label(topology_id), source)
            self._dismiss(NOTIFICATION_ID_GATEWAY_OFFLINE + topology_id)

    # ------------------------------------------------------------------
    # Persistent notifications (problems shown in the UI)
    # ------------------------------------------------------------------

    @property
    def _budget_frozen_id(self) -> str:
        """Notification id of the budget-exhausted state: one per config entry."""
        return NOTIFICATION_ID_BUDGET_FROZEN + self.entry.entry_id

    async def async_load_texts(self) -> None:
        """Load the notification texts in the configured language into HA's cache.

        Awaited once at setup so _text can read the cache synchronously from
        the poll loop and from callbacks. HA seeds every language from English,
        so a missing translation falls back to the English text.
        """
        await async_get_translations(
            self.hass, self.hass.config.language,
            NOTIFICATION_TRANSLATION_CATEGORY, {DOMAIN},
        )

    def _text(self, key: str, **placeholders: str) -> str:
        """Return the translated text ``key`` with its placeholders filled.

        Mirrors homeassistant.helpers.translation.async_get_exception_message:
        the key itself is returned when the text is not cached, and a format
        error leaves the text unfilled rather than raising.
        """
        texts = async_get_cached_translations(
            self.hass, self.hass.config.language,
            NOTIFICATION_TRANSLATION_CATEGORY, DOMAIN,
        )
        text = texts.get(
            f"component.{DOMAIN}.{NOTIFICATION_TRANSLATION_CATEGORY}.{key}.message", key
        )
        try:
            return text.format(**placeholders)
        except (KeyError, IndexError, ValueError):
            _LOGGER.debug("Translation %s has unexpected placeholders", key)
            return text

    def _notify(self, notification_id: str, key: str, **placeholders: str) -> None:
        """Create (or replace) a persistent notification, if notify_errors is on.

        ``key`` names the "<key>_title" / "<key>_message" texts of the catalogue.
        Callers invoke it on transitions only, never every cycle.
        """
        if not self.notify_errors:
            return
        persistent_notification.async_create(
            self.hass,
            self._text(f"{key}_message", **placeholders),
            title=self._text(f"{key}_title", **placeholders),
            notification_id=notification_id,
        )

    def _dismiss(self, notification_id: str) -> None:
        """Dismiss a persistent notification; never gated, a no-op if absent."""
        persistent_notification.async_dismiss(self.hass, notification_id)

    def dismiss_notifications(self) -> None:
        """Dismiss every notification of this entry (called at unload).

        The transition state (offline set, failures, tier) restarts empty after
        a reload, so a notification left behind would never be dismissed.
        """
        topology_ids = [t for ids in self.plant_map.values() for t in ids]
        for topology_id in topology_ids:
            self._dismiss(NOTIFICATION_ID_GATEWAY_OFFLINE + topology_id)
            self._dismiss(NOTIFICATION_ID_API_ERROR + topology_id)
        self._dismiss(self._budget_frozen_id)

    def _trigger_rate_limit_abort(self, plant_id: str, topology_id: str, message: str):
        """
        Helper to handle Rate Limit logic: Log, Fire Event, Notify, Set Interval, Raise Exception.
        
        This method is responsible for 'killing' the update loop efficiently and notifying the user.
        """
        self.enter_cool_down(message, plant_id, topology_id)

        # RAISE EXCEPTION TO KILL THE LOOP IMMEDIATELY
        # Raising UpdateFailed tells Home Assistant that the update failed.
        # This stops the 'for' loop in _async_update_data and marks entities as Unavailable.
        raise UpdateFailed(f"Rate Limit Abort: {message}")

    def enter_cool_down(
        self, message: str, plant_id: str | None = None, topology_id: str | None = None
    ) -> None:
        """Enter Cool Down after a rate limit (429 or Front Door block).

        Log, fire the event, notify, switch to the Cool Down interval. Shared
        by the poll loop (which then aborts) and the C2C subscription (which
        stops its POSTs and lets its retry defer while in_cool_down is set).
        The new interval applies when the coordinator next schedules a refresh
        (the update_interval setter does not re-arm a pending timer).
        """
        where = self._label(topology_id) if topology_id else "C2C subscription"
        _LOGGER.warning(
            "Rate Limit detected on %s: %s. Switching to Cool Down interval.",
            where, message
        )
        
        # Set explicit state flag
        self.in_cool_down = True
        
        # 1. Fire Event for User Notification (Home Assistant Bus)
        # This is useful for advanced automations.
        self.hass.bus.async_fire(
            f"{DOMAIN}_event",
            {
                "type": "rate_limit_exceeded",
                "plant_id": plant_id,
                "topology_id": topology_id,
                "message": message,
                "cooldown_minutes": self.cool_down_interval.total_seconds() / 60
            }
        )

        # 2. Create Persistent Notification (Directly visible in Dashboard)
        # Only shown if enabled in configuration (gate inside _notify). A GLOBAL
        # id (NOTIFICATION_ID_COOL_DOWN) so repeated bans replace one alert;
        # the user sees it even if automations have not loaded yet during boot.
        self._notify(
            NOTIFICATION_ID_COOL_DOWN, NOTIFICATION_COOL_DOWN,
            device=(
                self._label(topology_id) if topology_id
                else self._text(NOTIFICATION_SOURCE_C2C)
            ),
            error=message,
        )

        # 3. Set Cooldown Interval (Dynamic)
        # The next update will not happen for X minutes, letting the ban expire.
        self.update_interval = self.cool_down_interval
        
        # Update Diagnostic Sensors BEFORE raising exception.
        # This ensures the API Call Count in the UI reflects the failed attempt immediately,
        # instead of waiting for a successful cycle (which might be hours away).
        self.notify_listeners_only()

    async def async_force_token_refresh(self) -> None:
        """
        Public method to force a token refresh manually (e.g. via Button entity).
        This is useful if the token seems valid but the API is rejecting requests.
        """
        _LOGGER.info("Forcing manual token refresh requested by user.")
        # _handle_token_refresh returns a _RefreshResult enum, NOT a bool: every
        # enum member is truthy, so `if result:` would report success even on a
        # BROKEN/TRANSIENT outcome. Compare explicitly against REFRESHED.
        result = await self.api._handle_token_refresh()
        if result is _RefreshResult.REFRESHED:
            _LOGGER.info("Manual token refresh successful.")
            # A genuine refresh proves auth is healthy again; clear the flag.
            self.api.auth_broken = False
        elif result is _RefreshResult.BROKEN:
            _LOGGER.error("Manual token refresh failed permanently (reauth needed).")
            self.api.auth_broken = True
        else:  # TRANSIENT
            _LOGGER.warning("Manual token refresh temporarily unavailable; try again later.")

    def notify_listeners_only(self) -> None:
        """
        Notify listeners (sensors) that internal state/counters changed without fetching API.

        This is useful for updating diagnostic sensors (like API call counters)
        immediately after a write operation, without waiting for the next poll.
        """
        # Triggers the _handle_coordinator_update method on all registered entities
        self.async_update_listeners()

    def apply_optimistic(self, topology_id: str, patch: dict[str, Any]) -> None:
        """Merge an optimistic patch into the cached device state.

        After a successful command the cached cloud state we hold is still the
        PRE-command state. Without this, the immediate ``notify_listeners_only()``
        re-parse would read that stale ``setPoint``/``mode`` and overwrite the
        entity's optimistic value, so the UI snaps back to the old temperature
        until a real poll/webhook lands. Merging the command's own fields keeps
        the cache consistent until the next poll or the free webhook reconciles
        it against the cloud.
        """
        if not self.data or topology_id not in self.data:
            return
        self.data[topology_id].update(patch)

    @property
    def skipped_count(self) -> int:
        """Polls skipped by Smart Polling today.

        Delegates to the API client, which persists the count across reloads and
        resets it at 00:00 UTC (like call_count), so the live sensor matches
        the statistics-based daily chart.
        """
        return self.api.skip_count

    @property
    def linear_projected_calls(self) -> int:
        """End-of-day calls extrapolated linearly: calls used / day fraction.

        The tiered on_track veto reads it (unchanged since before the forward
        projection) and the Projected Daily Calls sensor shows it as the
        linear_projection attribute. call_count resets at 00:00 UTC, Legrand's
        reset (see api.quota_day_start), so the day is the same UTC quota day.
        """
        now = dt_util.utcnow()
        day_fraction = (now - quota_day_start(now)) / QUOTA_DAY_LENGTH
        return linear_projection(self.api.call_count, day_fraction)

    def _forward(self, now, weight: float, tick: timedelta | None) -> float:
        """Forward projection at ``now`` with the given read weight and tick."""
        day_start = quota_day_start(now)
        return forward_projection(
            self.api.call_count, self.api.status_read_count,
            now - day_start, day_start + QUOTA_DAY_LENGTH - now, weight, tick,
        )

    def _other_calls_ahead(self, now) -> float:
        """Non-read calls expected until 00:00 UTC (paced reserve input).

        Same inputs as _forward, so the paced reserve and the projections share
        one estimate (polling.other_calls_ahead, ENG-01). On a quota day whose
        status reads were not counted from 00:00 UTC (the upgrade day,
        api.status_read_count None) it is 0: the reserve is the known C2C
        retries and the projections leave the other calls out.
        """
        day_start = quota_day_start(now)
        return other_calls_ahead(
            self.api.call_count, self.api.status_read_count,
            now - day_start, day_start + QUOTA_DAY_LENGTH - now,
        )

    def _demand_at_base(self, now) -> float:
        """Forward projection if the rest of the day were polled at base."""
        return self._forward(now, self.zones.weight, self.normal_interval)

    @property
    def projected_daily_calls(self) -> int:
        """End-of-day calls at the current pace: used + reads ahead + other calls ahead.

        The tick and weight are those of the reads actually scheduled: no read
        while frozen; every zone at each tick while Smart Energy Saving is off
        or in Cool Down (no passive slow-down then); otherwise W at the active
        interval in use. Backs the Projected Daily Calls sensor.
        """
        now = dt_util.utcnow()
        if self.current_tier == TIER_FROZEN:
            return round(self._forward(now, 0, None))
        if self.in_cool_down or not self.smart_polling_enabled:
            weight = self.zones.total
            tick = self.update_interval or self.normal_interval
        else:
            weight, tick = self.zones.weight, self.current_interval_active
        return round(self._forward(now, weight, tick))

    @property
    def projected_over_budget(self) -> bool:
        """True when the forward projection exceeds the daily quota (sensor attribute)."""
        return self.projected_daily_calls > self.daily_api_quota

    @property
    def demand_at_base(self) -> int:
        """Forward demand at base (auto's in-day switch input), rounded for display."""
        return round(self._demand_at_base(dt_util.utcnow()))

    def update_from_webhook(self, webhook_data: dict[str, Any]) -> None:
        """
        Update internal data from webhook payload with leading+trailing debounce.

        Bursts (e.g. a slider dragged, or a rapid sequence of C2C pushes) are
        coalesced: the FIRST payload is applied immediately (leading edge, keeps
        the UI responsive) and the LAST payload of the burst is applied once the
        quiet window elapses (trailing edge). A leading-edge-only filter dropped
        every payload after the first - including the final one carrying the
        settled state - leaving the coordinator on stale intermediate data until
        the next scheduled poll.
        """
        now = monotonic()
        if now - self._last_webhook_mono >= self.debounce_time:
            # Leading edge: quiet long enough, apply right away.
            self._last_webhook_mono = now
            self._cancel_webhook_flush()
            self._pending_webhook_data = None
            self._process_webhook(webhook_data)
            return

        # Inside the quiet window: remember the latest payload and (re)arm a
        # single trailing flush so the burst's final state still lands.
        self._pending_webhook_data = webhook_data
        _LOGGER.debug("Webhook debounced; trailing flush pending")
        if self._webhook_flush_handle is None:
            delay = max(0.0, self.debounce_time - (now - self._last_webhook_mono))
            self._webhook_flush_handle = self.hass.loop.call_later(
                delay, self._flush_pending_webhook
            )

    def _cancel_webhook_flush(self) -> None:
        """Cancel a pending trailing-edge flush, if any."""
        if self._webhook_flush_handle is not None:
            self._webhook_flush_handle.cancel()
            self._webhook_flush_handle = None

    @callback
    def _flush_pending_webhook(self) -> None:
        """Apply the last payload buffered during a debounce burst (trailing edge)."""
        self._webhook_flush_handle = None
        pending = self._pending_webhook_data
        self._pending_webhook_data = None
        if pending is None:
            return
        self._last_webhook_mono = monotonic()
        self._process_webhook(pending)

    def _process_webhook(self, webhook_data: dict[str, Any]) -> None:
        """
        Apply a single webhook payload to internal data defensively.

        Improvements:
        1. Hybrid Lookup: Flattens plant_map for O(1) checks.
        2. Diagnostics: Tracks last successful update time.
        """
        # 2. Validation
        if not isinstance(webhook_data, dict):
            _LOGGER.warning("Webhook payload is not a dictionary: %s", type(webhook_data))
            return

        # 3. Optimization: Hybrid Lookup
        # Flatten plant_map {plant_id: [ids]} into a simple set {id1, id2} for instant O(1) lookup.
        # This avoids nested loops for every webhook received.
        watched_topologies = set()
        for ids in self.plant_map.values():
            watched_topologies.update(ids)

        # 4. Extraction
        chronothermostats = self._extract_chronothermostats(webhook_data)
        if not chronothermostats:
             _LOGGER.debug("No valid chronothermostats list found in webhook")
             return

        # 5. Initialization
        # Ensure internal data store is ready before the loop
        if self.data is None:
            self.data = {}

        updated_count = 0
        
        # 6. Processing Loop
        for chrono in chronothermostats:
            if not isinstance(chrono, dict):
                continue

            # Refactored: Use helper to extract ID cleanly
            topology_id = self._get_topology_id(chrono)

            if not topology_id:
                _LOGGER.debug("Could not extract valid topology_id from item")
                continue

            # Filter: Only update if this device is in our configuration
            if topology_id not in watched_topologies:
                _LOGGER.debug("Ignoring webhook for unmonitored topology_id: %s", topology_id)
                continue

            # Update Data
            self._mark_gateway_online(topology_id, "webhook")
            self.data[topology_id] = chrono
            updated_count += 1
            
            # CRITICAL: Reset the Smart Polling timer on Webhook event
            # This ensures that if the user turns ON a thermostat via App/Physical,
            # we immediately treat it as "Fresh" and subsequent logic will check its new state.
            self._last_update_time[topology_id] = dt_util.utcnow()
            
            _LOGGER.debug("Updated via webhook -> %s", topology_id)

        # 7. Finalize
        if updated_count > 0:
            # Update diagnostic timestamp
            self._last_webhook_time = dt_util.utcnow()
            _LOGGER.debug("Webhook updated %d entities", updated_count)
            # Notify listeners
            self.async_set_updated_data(self.data)
        else:
            _LOGGER.debug("Webhook received but no relevant updates applied")

    def _get_topology_id(self, chrono: dict) -> str | None:
        """Helper to extract topology_id from a chrono object safely."""
        # Standard path: sender -> plant -> module -> id
        path = chrono.get("sender", {}).get("plant", {}).get("module", {}).get("id")
        if path and isinstance(path, str):
            return path
            
        # Legacy/Fallback path: receiver -> oid
        oid = chrono.get("receiver", {}).get("oid")
        return oid if isinstance(oid, str) else None

    def _extract_chronothermostats(self, payload: Any) -> list[dict]:
        """
        Defensive helper to extract the chronothermostats list.
        It handles different nesting levels often seen in Legrand APIs.
        """
        if not isinstance(payload, dict):
            return []

        # Scenario A: Standard structure { "data": { "chronothermostats": [...] } }
        data = payload.get("data", {})
        if "chronothermostats" in data:
            ch = data["chronothermostats"]
            return ch if isinstance(ch, list) else [ch] if isinstance(ch, dict) else []

        # Scenario B: Direct structure { "chronothermostats": [...] }
        if "chronothermostats" in payload:
            ch = payload["chronothermostats"]
            return ch if isinstance(ch, list) else [ch] if isinstance(ch, dict) else []

        return []