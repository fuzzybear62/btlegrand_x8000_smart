"""Constants for the Legrand/Bticino Smarther X8000 integration."""

from datetime import timedelta

DOMAIN = "btlegrand_x8000"
WEBHOOK_ID = f"{DOMAIN}_webhook"

DEFAULT_AUTH_BASE_URL: str = "https://partners-login.eliotbylegrand.com"
DEFAULT_API_BASE_URL: str = "https://api.developer.legrand.com"
DEFAULT_REDIRECT_URI: str = "https://my.home-assistant.io/"

# OAuth application credentials, supplied by the user during the config flow.
CLIENT_ID = ""
CLIENT_SECRET = ""
SUBSCRIPTION_KEY = ""

# Temperature bounds (°C) offered by the climate entity.
DEFAULT_MIN_TEMP = 7
DEFAULT_MAX_TEMP = 40

# Setpoints (°C) sent when the user switches mode or preset and no target
# temperature is known yet (before the first status read).
# FALLBACK_MANUAL_SETPOINT: empirical, chosen within DEFAULT_MIN_TEMP-DEFAULT_MAX_TEMP
# because it is a typical comfort setpoint; no Legrand source gives a default.
# FALLBACK_BOOST_SETPOINT: empirical, same range, one degree above the manual
# fallback so Boost actually heats. Outside the device range Legrand rejects the
# setpoint and the command fails (unverified: no Legrand source for the range check).
FALLBACK_MANUAL_SETPOINT = 20.0
FALLBACK_BOOST_SETPOINT = 21.0

# Set by the release workflow from the git tag; keep the names stable.
INTEGRATION_VERSION = "main"
# Native_ climate temperature API (native_temperature_unit, native_current_temperature,
# native_target_temperature), added in HA 2026.11.
MIN_REQUIRED_HA_VERSION = "2026.11.0"

# API endpoints (appended to the base URLs above).
AUTH_REQ_ENDPOINT = "/token"
AUTH_URL_ENDPOINT = "/authorize"
THERMOSTAT_API_ENDPOINT: str = "/smarther/v2.0"
PLANTS = "/plants"
TOPOLOGY = "/topology"

# Config-entry option keys.
CONF_UPDATE_INTERVAL = "update_interval"
CONF_COOL_DOWN = "cool_down_interval"
CONF_DEBOUNCE = "webhook_debounce"
CONF_NOTIFY_ERRORS = "notify_errors"
CONF_BTLG_DAILY_QUOTA = "btlg_api_daily_quota"
CONF_PASSIVE_MULTIPLIER = "passive_multiplier"

# Default option values.
DEFAULT_UPDATE_INTERVAL = 15     # minutes (standard polling)
DEFAULT_COOL_DOWN = 60           # minutes (wait after a rate-limit ban)
DEFAULT_DEBOUNCE = 1.0           # seconds (window to group webhook events)
DEFAULT_NOTIFY_ERRORS = True     # show a persistent notification on error
DEFAULT_BTLG_DAILY_QUOTA = 500   # calls/day (Legrand Starter Kit limit)

# Passive-mode multiplier: an OFF / antifrost thermostat is polled this many
# times less often than an active (heating/cooling) one, e.g. with a 15 min
# base interval a passive zone is polled every 15 * 4 = 60 min. User-tunable.
DEFAULT_PASSIVE_MULTIPLIER = 4

# Bounds enforced by the number entities.
MIN_UPDATE_INTERVAL = 1          # minutes
MAX_UPDATE_INTERVAL = 120        # minutes
MIN_COOL_DOWN = 15               # minutes
MAX_COOL_DOWN = 180              # minutes
MIN_DEBOUNCE = 0.5               # seconds
MAX_DEBOUNCE = 5.0               # seconds
MIN_BTLG_DAILY_QUOTA = 100       # calls/day
MAX_BTLG_DAILY_QUOTA = 10000     # calls/day
MIN_PASSIVE_MULTIPLIER = 1       # 1 = treat passive zones like active ones
MAX_PASSIVE_MULTIPLIER = 12      # 12 = extreme slow-down for dormant zones

# --- Adaptive API-budget throttling (smart polling) ---
# When smart polling is on, the coordinator slows down as the remaining daily
# budget (daily_api_quota - calls_used) runs low. The tiers are DERIVED from the
# two user knobs (update_interval and daily_api_quota) so they scale coherently
# with any user setting instead of being fixed magic numbers.
#
# Tier thresholds, expressed as a fraction of the daily quota. Below the
# fraction the corresponding (slower) tier engages. Example at quota 500:
# economy < 100, survival < 40, frozen < 5 (frozen is floored at min(5, 2%)).
ECONOMY_BUDGET_FRACTION = 0.20    # < 20% of quota -> economy tier
SURVIVAL_BUDGET_FRACTION = 0.08   # < 8%  of quota -> survival tier
FROZEN_BUDGET_FRACTION = 0.02     # < 2%  of quota -> freeze scheduled polling
FROZEN_BUDGET_MIN = 5             # never freeze with more than this many calls left
#
# Active-zone interval per tier, expressed as a multiple of update_interval.
# Passive zones are additionally slowed by the passive multiplier. Example at
# update_interval 15 min: economy active 30 min, survival active 60 min.
ECONOMY_INTERVAL_FACTOR = 2       # economy active interval = base * 2
SURVIVAL_INTERVAL_FACTOR = 4      # survival active interval = base * 4

# Tier labels surfaced by the diagnostic sensor.
TIER_OFF = "disabled"            # smart polling switched off
TIER_NORMAL = "normal"
TIER_ECONOMY = "economy"
TIER_SURVIVAL = "survival"
TIER_FROZEN = "frozen"

# Tier shown while the paced algorithm runs (no economy/survival there: the
# pace itself adapts every cycle; frozen stays as the common floor).
TIER_PACED = "paced"
# Every state of the Polling Tier sensor (ENUM options), single list.
TIER_STATES = [
    TIER_OFF, TIER_NORMAL, TIER_ECONOMY, TIER_SURVIVAL, TIER_PACED, TIER_FROZEN,
]

# Thermostat modes polled as passive (slower): off and antifrost. Every other
# mode, automatic included, is active.
PASSIVE_MODES = ("off", "protection")

# --- Polling algorithm (Smart Energy Saving select) ---
# Config-entry option key and its values. 'off' polls every zone at the base
# interval (no tiers, no passive slow-down: the old switch turned off);
# 'tiered' is the adaptive tier rule above (unchanged); 'paced' spreads the remaining daily budget evenly until
# 00:00 UTC; 'auto' picks one of the two once per quota day from yesterday's
# demand, and may switch tiered -> paced inside the day (never back).
CONF_POLLING_ALGORITHM = "polling_algorithm"
ALGORITHM_OFF = "off"
ALGORITHM_TIERED = "tiered"
ALGORITHM_PACED = "paced"
ALGORITHM_AUTO = "auto"
POLLING_ALGORITHMS = [ALGORITHM_OFF, ALGORITHM_TIERED, ALGORITHM_PACED, ALGORITHM_AUTO]
# Default for existing and new installs (user decision 30-11): tiered is the
# only value provably identical to the behaviour before the selector.
DEFAULT_POLLING_ALGORITHM = ALGORITHM_TIERED
# Option key of the Smart Energy Saving switch before 1.2 (bool), read only by
# the config-entry migration, and the unique_id prefix of that switch, whose
# orphaned registry entry the migration removes.
LEGACY_CONF_SMART_POLLING = "smart_polling_enabled"
LEGACY_SMART_POLLING_UNIQUE_ID = "smart_polling"

# Auto: day-start band around the quota, as a fraction of it. Yesterday's demand
# at base >= quota * (1 + H) starts the day paced, <= quota * (1 - H) tiered,
# in between keeps the previous choice. Empirical, chosen within 0.02-0.10:
# below 0.02 the day-to-day noise of 10-20 command calls (2-4 % of the quota)
# flips the choice on a borderline day; above 0.10 a 5 on + 2 off day (demand
# about 1.1 x quota) stays tiered and its evening reads decay to 30 min.
AUTO_DAY_HYSTERESIS = 0.05
# Auto: in-day switch tiered -> paced when the projected daily calls exceed
# quota * (1 + margin). Empirical, chosen within 0.08-0.20: at 0.05 a day that
# switches zones on and off was moved to paced at 08:06 UTC by its morning peak
# and lost evening minutes (15-18 min instead of 15); 0.10 and 0.20 gave the
# same results on every simulated case, and 0.10 catches a 3+4 -> 7+0 day at
# 01:00 UTC; above 0.20 the switch comes later and costs evening minutes.
AUTO_SWITCH_MARGIN = 0.10
# Paced: a zone is due when its last read is older than its interval minus this
# fraction of the tick. The paced tick changes slightly every cycle, so a strict
# comparison would make a zone read 21.9 min ago wait a whole extra tick when
# the tick grows to 22.0. Derived, not tuned: any tolerance in (0, 1) tick
# works; 0.5 is the midpoint between "one tick early" and "one tick late".
# Applied to active zones too, so a refresh requested by an option entity right
# after a tick does not read every active zone again.
PACED_DUE_TOLERANCE = 0.5

# Codes of the auto decision, shown (with their figures) in the Polling Tier
# sensor's auto_reason attribute.
AUTO_REASON_NO_HISTORY = "no_history"
AUTO_REASON_DAY_START_PACED = "day_start_paced"
AUTO_REASON_DAY_START_TIERED = "day_start_tiered"
AUTO_REASON_DAY_START_KEPT = "day_start_kept"
AUTO_REASON_SWITCHED_PACED = "switched_paced"

# Below this fraction of the day elapsed the linear projection (calls so far /
# day fraction) is too noisy to be meaningful, so it reports the raw count; the
# tiered on_track veto reads it. ~ first hour of the day.
PROJECTION_MIN_DAY_FRACTION = 0.04

# Length of the quota day. Legrand resets the daily call quota at 00:00 UTC.
# Source: the user's observation of the quota (29-11-2026); Legrand's public
# developer documentation does not state the reset time (to verify if it ever
# does). The day boundary itself is api.quota_day_start().
QUOTA_DAY_LENGTH = timedelta(days=1)
# Forward projection: the rate of the calls other than status reads (commands,
# token, C2C) is their count over max(elapsed, this floor). Derived, not tuned:
# the linear projection's guard (same first-hour noise, one value, ENG-01). At
# 00:05 UTC two token/setup calls over 5 min would extrapolate to ~570 more
# calls, over the floor to ~50. It also keeps a zero elapsed (the first instant
# of the quota day) from dividing by zero.
OTHER_CALLS_MIN_ELAPSED = QUOTA_DAY_LENGTH * PROJECTION_MIN_DAY_FRACTION
# Keys of the usage store's daily "stats" dict (api.py) read by the pure
# helpers in polling.py, so they live here rather than in api.py (ENG-01).
# STATUS_READS_KEY: calls spent by status reads this quota day (retries
# included), counted by the coordinator; the forward projection takes them out
# of the total to get the rate of the other calls. Reset with the counters.
STATUS_READS_KEY = "status_reads"
# STATUS_READS_FULL_DAY_KEY: True when status reads have been counted since
# the start of the quota day, i.e. the stats dict was created by a reset (00:00
# UTC, a finished stored day, or a fresh store), when call_count and
# status_reads start together. Absent on a day begun by code that did not
# count status reads (the 1.6.1/1.6.2 upgrade day): call_count - status_reads
# then holds every read made before the upgrade, so the other-calls estimate
# is unknown for that day (polling.counted_status_reads).
# Neither key is a store shape change (no minor bump, ENG-12): "stats" is a
# free dict (it already holds one key per device id) read with defaults, and
# older code keeps unknown keys untouched.
STATUS_READS_FULL_DAY_KEY = "status_reads_full_day"

# Decimals of the read weight W shown by the Active Thermostats sensor
# (presentation only; the coordinator keeps the exact value). Empirical, chosen
# within 2-3 because W = active + passive / M, M in MIN..MAX_PASSIVE_MULTIPLIER
# (1-12): one passive zone adds 1/M, down to 0.083, which 1 decimal would round
# to 0.1 (0.25 to 0.2); 2 shows every step; 3 or more add digits, not information.
READ_WEIGHT_DISPLAY_DECIMALS = 2

# --- C2C (push) subscription retry ---
# Backoff schedule (seconds) for retrying a failed C2C subscription in the
# background: a transient cloud error (e.g. HTTP 500) normally clears within
# these ~38 minutes, so it self-heals without a manual reload.
C2C_RETRY_DELAYS = [60, 120, 300, 600, 600, 600]
# Once the backoff is exhausted, keep retrying at this slow interval until the
# subscription succeeds or the entry is unloaded. Empirical, chosen within
# 1-24 h: each attempt costs one call per failed plant against the daily quota
# (500/day), so below 1 h a persistent Legrand-side fault burns quota for
# nothing; above 24 h push stays off for up to a day after Legrand fixes it.
# 6 h = at most 4 calls/day per plant.
C2C_SLOW_RETRY = 6 * 60 * 60  # seconds
# A subscription POST answered with this status means the C2C service is not
# available for the account (measured 28-11: 404 "Resource Not Found" for any
# EndPointUrl, while the polling GETs answer 200). Fast retries cannot fix an
# unavailable service and only waste calls, so it goes straight to
# C2C_SLOW_RETRY.
C2C_UNAVAILABLE_STATUS = 404
# Pause between the subscription POSTs of different plants: a courtesy
# spacing. Empirical, chosen within 6-30 s: another component of this cloud
# reports about 10 calls/min accepted once 4xx answers are returned
# (empirical, not documented by Legrand), i.e. one call per 6 s, so below 6 s
# a second plant after a 4xx may exceed that reported limit; above 30 s a
# setup with several plants waits too long before push is on. 10 s leaves
# margin over the 6 s floor. The Front Door 403 seen 29-11 was not this limit
# but cookies sent back (fixed in cloud_session.py).
C2C_SUBSCRIBE_SPACING = 10  # seconds

# --- Front Door block ---
# Message (lower case) of the Azure Front Door 403 body
# {"error": {"message": "Request blocked", "id": "<ref>"}}, measured 28-11.
# Caused by the Legrand cookies sent back by aiohttp (root cause found and
# fixed 29-11 in cloud_session.py). Detection kept as a defensive path,
# handled like a 429 (Cool Down).
FRONT_DOOR_BLOCK_MESSAGE = "request blocked"

# --- Log labels ---
# Characters of a plant id kept in log lines when no name is available: enough
# to tell a few plants of one account apart, too short to identify the
# installation. Empirical, chosen within 4-6 because fewer collide between
# plants and more start to look like a real identifier.
PLANT_ID_LOG_SUFFIX_LEN = 4

# --- Problems shown in the Home Assistant UI ---
# Persistent notifications (in memory, lost on restart: see HA
# persistent_notification.async_create) for temporary states. One id per event
# type and per device, so each notification is replaced, never stacked, and
# dismisses itself when its problem clears. A per-device or per-entry id is the
# prefix below followed by the topology id or the config entry id.
# The Cool Down id is unchanged since 1.5.x (global: one Cool Down at a time).
NOTIFICATION_ID_COOL_DOWN = "bticino_rate_limit_alert"
NOTIFICATION_ID_GATEWAY_OFFLINE = f"{DOMAIN}_gateway_offline_"
NOTIFICATION_ID_API_ERROR = f"{DOMAIN}_api_error_"
NOTIFICATION_ID_BUDGET_FROZEN = f"{DOMAIN}_budget_frozen_"
# Id prefix (plus the config entry id) of the 'C2C not available' repair issue
# that 1.5.18-1.5.19 created as persistent. 1.5.20 no longer creates it and
# only deletes the leftover at setup (__init__._delete_legacy_c2c_issue); remove
# both once no install upgrades from those versions.
LEGACY_ISSUE_C2C_UNAVAILABLE = "c2c_unavailable"
# Translation category holding the notification texts. Home Assistant documents
# no category for persistent notifications; "exceptions" ("Translations for
# error messages", developers.home-assistant.io/docs/internationalization/core)
# is the closest documented one and is loaded by
# homeassistant.helpers.translation like any other category. Each notification
# has a "<key>_title" and a "<key>_message" entry.
NOTIFICATION_TRANSLATION_CATEGORY = "exceptions"
NOTIFICATION_COOL_DOWN = "notification_cool_down"
NOTIFICATION_GATEWAY_OFFLINE = "notification_gateway_offline"
NOTIFICATION_API_ERROR = "notification_api_error"
NOTIFICATION_BUDGET_FROZEN = "notification_budget_frozen"
# Name of the C2C subscription as the source of a Cool Down, in its message.
NOTIFICATION_SOURCE_C2C = "notification_source_c2c"
# Translation keys (under "exceptions") of the HomeAssistantError raised by a
# command, shown by the frontend to the user who acted.
EXC_COMMAND_COOL_DOWN = "command_cool_down"
EXC_COMMAND_NO_DATA = "command_no_data"
EXC_COMMAND_FAILED = "command_failed"
EXC_UNKNOWN_OPTION = "unknown_option"
