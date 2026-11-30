# ARCHITECTURE — btlegrand_x8000 (index)

Custom Home Assistant integration for **BTicino / Legrand Smarther X8000**
thermostats (the non-Netatmo developer-cloud line). `iot_class:
cloud_polling` with an adaptive/"smart" polling budget layered on top of a C2C
(cloud-to-cloud) webhook push.

This file is the map. Read it instead of re-reading the modules; jump to the
`file:line` anchors when you need detail. Keep it in sync when the code moves.

Package root: `custom_components/btlegrand_x8000/`

---

## 1. Data & control flow (one paragraph)

`config_flow` collects Legrand OAuth app credentials + selected thermostats →
`__init__.async_setup_entry` builds the shared `X8000Api`, the
`X8000Coordinator`, registers the webhook + C2C subscriptions (any that fail
against a transient cloud error are retried in the background), then forwards
to the 6 platforms. The **coordinator** is the single source of truth: it holds
live tuning state (intervals, flags, counters), polls the API on an adaptive
schedule (`_async_update_data`), and also ingests **push** updates from the
webhook (`update_from_webhook`). Entities are `CoordinatorEntity` subclasses
reading `coordinator.data[topology_id]`. The `number`/`switch`/`button` config
entities write straight into coordinator memory **and** persist to
`entry.options` (there is no OptionsFlow — this is deliberate).

Coordinator data shape (flat): `{ topology_id: <chronothermostat dict>, ... }`.

---

## 2. File map

| File | Lines | Role |
|------|------:|------|
| `manifest.json` | 12 | domain `btlegrand_x8000`, cloud_polling, `webhook` dependency, `integration_type: hub` |
| `const.py` | 254 | DOMAIN, endpoints, `CONF_*` option keys, defaults, tuning bounds, derived tier policy |
| `__init__.py` | 467 | setup/unload, C2C subscription (+ background retry on transient failure; one-time cleanup of the 1.5.18–1.5.19 repair issue), webhook registration |
| `cloud_session.py` | 54 | `async_get_cloud_session` — the one cookie-less aiohttp session for every Legrand cloud call |
| `auth.py` | 230 | OAuth code exchange + token refresh (cookie-less cloud session) |
| `api.py` | 1035 | `X8000Api` — HTTP, rate-limit/401 handling, usage Store |
| `coordinator.py` | 1216 | `X8000Coordinator` — adaptive polling (tiered / paced / auto), cool-down, webhook merge, UI notifications, command errors |
| `polling.py` | 234 | Pure decisions of the polling algorithms (paced tick, due rule, auto choice, demand at base, zone snapshot, linear and forward projections); no HA import, host-tested in `tests/` |
| `webhook.py` | 99 | `X8000WebhookHandler` — validates push, fans out to coordinators |
| `config_flow.py` | 960 | 3-step user flow (creds → auth code → select thermostats) + reconfigure menu (external URL / renew credentials) |
| `climate.py` | 498 | `X8000Climate` — the thermostat entity |
| `sensor.py` | 934 | 7 per-device sensors + singleton diagnostics (API count, skips, polling tier, projected calls, active thermostats, token expiry) |
| `binary_sensor.py` | 88 | `X8000AuthProblemBinarySensor` — auth-health (PROBLEM) |
| `select.py` | 454 | Program + Boost select entities; Smart Energy Saving (service device) |
| `number.py` | 338 | 5 CONFIG numbers (interval, cool-down, debounce, quota, passive multiplier) |
| `switch.py` | 140 | 1 CONFIG switch (notify errors) |
| `button.py` | 81 | Force-token-refresh button |
| `services.yaml` | 2 | empty (services removed; use entities) |
| `translations/` | — | en, it, de, es, fr, pt |

`PLATFORMS` (`__init__.py`): climate, sensor, binary_sensor, select, number,
switch, button.

---

## 3. const.py — keys & tuning (`const.py`)

- Option keys: `CONF_UPDATE_INTERVAL="update_interval"`,
  `CONF_COOL_DOWN="cool_down_interval"`, `CONF_DEBOUNCE="webhook_debounce"`,
  `CONF_NOTIFY_ERRORS="notify_errors"`,
  `CONF_BTLG_DAILY_QUOTA="btlg_api_daily_quota"`,
  `CONF_PASSIVE_MULTIPLIER="passive_multiplier"`,
  `CONF_POLLING_ALGORITHM="polling_algorithm"`.
- Bounds used by `number.py`: `MIN/MAX_UPDATE_INTERVAL`, `MIN/MAX_COOL_DOWN`,
  `MIN/MAX_DEBOUNCE` (0.5–5.0s), `MIN/MAX_BTLG_DAILY_QUOTA` (100–10000),
  `MIN/MAX_PASSIVE_MULTIPLIER` (1–12).
- `DEFAULT_PASSIVE_MULTIPLIER` (4) — a user knob (`passive_multiplier`),
  read into `coordinator.passive_multiplier`.
- Adaptive-throttle tiers are **derived** from the two user knobs, not fixed:
  thresholds are fractions of the quota (`ECONOMY_BUDGET_FRACTION`=0.20,
  `SURVIVAL_BUDGET_FRACTION`=0.08, `FROZEN_BUDGET_FRACTION`=0.02 /
  `FROZEN_BUDGET_MIN`=5); active intervals are multiples of `update_interval`
  (`ECONOMY_INTERVAL_FACTOR`=2, `SURVIVAL_INTERVAL_FACTOR`=4); passive =
  `active × passive_multiplier`. Tier labels `TIER_*`. At defaults (15 min /
  quota 500 / 4×) the enforced values are 100/40 (thresholds) and 30/60
  (Economy active/passive minutes).
- Polling algorithm (Smart Energy Saving): `ALGORITHM_OFF/TIERED/PACED/AUTO`, `POLLING_ALGORITHMS`,
  `DEFAULT_POLLING_ALGORITHM` (tiered); `TIER_PACED` and `TIER_STATES` (the
  Polling Tier enum); `PASSIVE_MODES`; `AUTO_DAY_HYSTERESIS` (0.05, day-start
  band), `AUTO_SWITCH_MARGIN` (0.10, in-day switch), `PACED_DUE_TOLERANCE`
  (0.5 tick), each with its range comment; `AUTO_REASON_*` codes.
- `PROJECTION_MIN_DAY_FRACTION` (0.04) — below this the linear projection
  (tiered veto input) reports the raw count instead of a noisy extrapolation.
  `OTHER_CALLS_MIN_ELAPSED` (= quota day × that fraction) — floor of the
  elapsed time in the forward projection's other-calls rate.
- C2C retry: `C2C_RETRY_DELAYS` (backoff, s) and `C2C_SLOW_RETRY` (6 h, then
  forever until success/unload; empirical within 1–24 h, see the comment).
  `C2C_UNAVAILABLE_STATUS` (404: C2C not available for the account → straight
  to slow retry), `C2C_SUBSCRIBE_SPACING` (10 s between subscription POSTs of
  different plants; empirical within 6–30 s, see the comment).
- `FRONT_DOOR_BLOCK_MESSAGE` — the normalised body of the Azure Front Door
  "Request blocked" 403, matched by `api.is_front_door_block`.
- `PLANT_ID_LOG_SUFFIX_LEN` (4) — characters of a plant id kept by
  `api.mask_plant_id` when a log line has no plant name.
- `CLIENT_ID` / `CLIENT_SECRET` / `SUBSCRIPTION_KEY` are empty strings (supplied
  by the user at config-flow time).
- `INTEGRATION_VERSION` / `MIN_REQUIRED_HA_VERSION` are kept as release-workflow
  placeholders (consumed by tooling, not the Python code).

## 4. __init__.py (`__init__.py`)

- `async_migrate_entry` — config entry 1.1 → 1.2 (`config_flow.MINOR_VERSION`):
  `polling.migrated_polling_options` maps the old `smart_polling_enabled`
  (`LEGACY_CONF_SMART_POLLING`) to `polling_algorithm` (False → off, else
  tiered) and drops it; the orphaned Smart Energy Saving switch is removed from
  the entity registry (`LEGACY_SMART_POLLING_UNIQUE_ID`); a newer major is refused.
- `_schedule_c2c_retry` keeps `coordinator.c2c_slow_retry_plan` = (next slow
  attempt UTC, pending plants), None for fast retries, on success and on cancel.
- `async_setup_entry:` builds api + coordinator; `await
  coordinator.async_config_entry_first_refresh()` guarded so a boot-time rate
  limit does **not** raise `ConfigEntryNotReady` into a retry loop.
- C2C subscription block — while in cool-down at setup it logs one WARNING and
  hands all plants to the background retry (`_schedule_c2c_retry`, which
  defers until Cool Down ends) instead of skipping until the next reload; the
  per-plant attempt lives in `_async_subscribe_c2c_plants:69` (200/201 = ok,
  HTTP 409 = "already subscribed", anything else/exception = failed), returning
  the set of plants that still failed. Plants are tried in sorted order, with
  `C2C_SUBSCRIBE_SPACING` between POSTs. A `RateLimitError` (429 or Front Door
  block) stops the loop: the remaining plants are marked failed and
  `coordinator.enter_cool_down` is called (no retry of the blocked POST). Logging is transition-only per plant:
  first failure (or a different one, e.g. `HTTP 403` → `HTTP 404`) at WARNING,
  the same failure again at DEBUG, success after a failure once at INFO; the
  last failure per plant lives on `coordinator.c2c_failures` (`:205`). Plants
  are labelled by `_plant_labels:46` from their selected thermostats' names
  (entry.data has no plant name), or `plant …<last 4>` (`api.mask_plant_id`, shared with the config flow)
  when none has a name — never by full plant id at INFO+. The webhook URL
  is logged through `api.redact_url` (host masked, scheme + path kept).
- **Background retry** `_schedule_c2c_retry:141` — on any failed plants, a
  self-rescheduling `async_call_later` chain retries **only the failed ones**
  with backoff `C2C_RETRY_DELAYS = [60,120,300,600,600,600]s` (`const.py`), so a
  transient cloud error (e.g. HTTP 500) self-heals without a manual reload.
  While `coordinator.in_cool_down` it defers **without** consuming an attempt
  (DEBUG). If every pending plant failed with `HTTP 404`
  (`_c2c_unavailable:153`, C2C not available for the account) it logs one
  WARNING and jumps straight to slow mode (no repair issue since 1.5.20: the
  404 is on Legrand's side and the user cannot fix it). After the schedule is exhausted it
  switches **once** (one WARNING)
  to slow mode: a retry every `C2C_SLOW_RETRY` (6 h, `const.py`) until success
  or unload, so push returns by itself after a long Legrand-side fault (each
  attempt = one call per failed plant). Slow-mode attempts log at DEBUG; the
  final success logs once at INFO. The pending timer handle is stored on
  `coordinator.c2c_retry_unsub`. `coordinator.c2c_unloading` is set first thing in unload; `_schedule_c2c_retry` and `_retry`
  check it, so an attempt still in flight when unload starts never re-arms.
- `async_unload_entry:361` — sets `c2c_unloading`, cancels any pending C2C
  retry timer (`_cancel_c2c_retry:353`), unloads platforms, then cancels again
  (anything armed during the awaits); if unloading the platforms fails the
  entry stays loaded, so `c2c_unloading` is reset to False; **does not** unregister the webhook or remove C2C
  subscriptions (the subscription is intentionally left in place so a reinstall
  reuses it — see §6).

## 5. HTTP session (`cloud_session.py`) and auth.py (`auth.py`)

- `async_get_cloud_session(hass)` is the single source of the HTTP session for
  the Legrand cloud: `api.py` (`X8000Api._session`) and `auth.py`
  (`_request_token`) both take it, never `async_get_clientsession`. Built with
  `async_create_clientsession(hass, auto_cleanup=False,
  cookie_jar=aiohttp.DummyCookieJar())` — HA's connector, TLS context and
  User-Agent, but no cookies stored or sent. Why: Legrand sets `dtCookie` and
  `My_prod_session` on every response, and when aiohttp sends them back the
  Azure Front Door answers 403 "Request blocked" (root cause found 29-11; HA's
  shared session kept them for the whole process). One session per HA
  instance, cached in `hass.data[DATA_CLOUD_SESSION]`, created on first use
  (config flow or entry setup) and detached on `EVENT_HOMEASSISTANT_CLOSE`;
  `auto_cleanup=False` because HA's cleanup would detach it on the unload of
  whichever entry created it while other entries still use it.
- `exchange_code_for_tokens`, `refresh_access_token` (retry/backoff, cloud
  session), with typed errors: `TokenInvalidGrantError` (permanent, drives
  reauth) vs `TokenTransientError` (retriable). Refresh-token fallback preserved.

## 6. api.py — `X8000Api` (`api.py`)

- Serialization: `Semaphore(1)` — one in-flight request at a time.
- Header auth: `header["Authorization"] = data["access_token"]` (**raw token, no
  "Bearer " prefix**) set at `:58`, re-set on refresh at `:313`.
- `call_count` property (`:89`) → `usage_stats["total"]`.
- `usage_stats` (`:70`) — `{"total": n, <device_id>: n, ...}`; per-device counter
  parsed from URL in `_increment_usage_counter:152` (`/value/{id}`); global bump
  `:155`, per-device `:170`. Persisted via HA `Store` (`_save_usage_data`),
  restored with a date reset (`_load_usage_data`). The day is the **quota day,
  00:00 UTC** (Legrand's reset, user observation; not in Legrand's public docs):
  module helpers `quota_day_start()` / `quota_day()` (with `const.QUOTA_DAY_LENGTH`,
  where the source of the reset time is noted), used by `_check_quota_day_reset` and by the coordinator's projections. Reset
  rule: only a later quota day resets; a stored date ahead of the UTC day (an
  upgrade from ≤ 1.5.19, which stored the local date, between local midnight and
  00:00 UTC) keeps its stats and is re-dated to today.
- Store version 1.2 (`STORAGE_MINOR_VERSION`, `_UsageStore._async_migrate_func`:
  1.1 data is kept as is; a missing key means no history). Adds the demand
  accumulator `usage_stats["base_demand_offset"]` (`base_demand_today` =
  total + offset; `add_base_demand`), `yesterday_base_demand` (set at the
  quota-day rollover only when the day ended was yesterday, else None) and
  `auto_state` `{"day", "algorithm", "reason"}` (`set_auto_state`).
  `usage_stats["status_reads"]` (`STATUS_READS_KEY`, `status_read_count`,
  `add_status_reads`): calls spent by status reads today, counted by the
  coordinator's `_read_status`; reset with the counters. Every reset (00:00
  UTC, a finished stored day, a fresh store) builds the dict with
  `polling.new_day_usage_stats`, which sets `usage_stats["status_reads_full_day"]`
  (`STATUS_READS_FULL_DAY_KEY`); a same-day restart restores it with the stats.
  `status_read_count` (`polling.counted_status_reads`) is None without it (the
  upgrade day, when reads before the upgrade were not counted). Both keys live
  in `const.py` (read by the pure helpers). No minor bump: new keys of the free
  `stats` dict, read with a default.
  `ensure_quota_day()` rolls the day before paced/auto read the counters.
- Request loop status handling: 401 → locked refresh **at most once per
  request**, then one retry; a second 401 raises `AuthBrokenError`
  (re-authentication). 429 → `RateLimitError`; 403 with the Front Door
  "Request blocked" body (`is_front_door_block`) → `FrontDoorBlockedError`
  (subclass of `RateLimitError`, counted as a rate limit, no retry — defensive:
  its cause, cookies sent back, is removed by the cloud session, §5); 5xx →
  retry. The double-checked lock compares against a `sent_token` snapshot.
- `_async_request(client_error_level=…)` — log level for an expected 4xx
  (default ERROR); `set_subscribe_c2c_notifications` passes DEBUG because the
  C2C transition log in `__init__` reports it.
- Id masking: `mask_id` (`…<last PLANT_ID_LOG_SUFFIX_LEN>`), `mask_plant_id`
  (`plant …xxxx`), `_log_path` (path without the endpoint, plant id masked)
  used by the DEBUG "API Call #" line.
- Network/timeout handling: `aiohttp.ClientError` **and** `asyncio.TimeoutError`
  (the total-timeout the aiohttp `ClientTimeout` raises) are caught together as
  transient conditions — one-line `WARNING` + retry with backoff, never a
  `_LOGGER.exception` traceback (that path is reserved for genuinely unexpected
  errors). `_async_request` takes per-call `timeout` (default `HTTP_TIMEOUT_TOTAL`
  20s) and `retry_on_timeout` overrides. `set_subscribe_c2c_notifications` uses
  `HTTP_TIMEOUT_SUBSCRIPTION` (45s) + `retry_on_timeout=False` — the slow
  webhook-validating POST gets a longer ceiling without multiplying it by
  `max_attempts`; its retries are owned by the C2C backoff (`_schedule_c2c_retry`).
- Exceptions: `X8000ApiError` (base), `RateLimitError` (+ `FrontDoorBlockedError`), `GatewayOfflineError`,
  `AuthError`, `AuthBrokenError`, `AuthRetryableError`. `GatewayOfflineError` =
  404 whose body says "Gateway Offline" (thermostat off the Legrand cloud); it is
  raised **without** logging — the coordinator names the device and logs only on
  transitions. Other 4xx still log `HTTP Client Error` here.
- Failure logging is **transition-only per call kind** (`_call_kind:64`:
  method + path with ids → `{id}`, e.g. `POST /plants/{id}/subscription`) and
  failure (HTTP status or network-error class): `_note_failure:331` logs the
  first/different failure at its level (4xx ERROR, persistent 5xx/408 and
  network give-up WARNING) with the cloud message and Front Door reference
  (`_error_detail`), repeats at DEBUG; `_note_success` logs the recovery once
  at INFO; per-attempt retry lines are DEBUG while the kind is known failing.
  WARNING+ lines carry the call kind, never the URL (no plant/module ids).
- `X8000ApiError` carries `status` (None for network errors, original exception
  as `__cause__`), `message`, `ref`.
- `check_api_endpoint_health:787` returns an `EndpointHealth` (`failure`:
  `HealthFailure.HTTP/NETWORK/AUTH` or None, `status`, `detail`) instead of a
  bool; unexpected exceptions propagate. The config flow maps it to a
  translated abort (`_abort_unhealthy`).
- Command write: `set_chronothermostat_status(plant_id, topology_id, payload)`
  (used by climate/select). `set_subscribe_c2c_notifications` (used by __init__).
  `get_subscriptions_c2c_notifications` / `delete_subscribe_c2c_notifications`
  are **not** called on removal — the C2C subscription is intentionally left in
  place so a reinstall reuses it (409 = success). Their one real caller is the
  **reconfigure flow** (`config_flow._async_cleanup_old_subscriptions`), which
  best-effort deletes the *old-URL* subscriptions when the external URL changes.

## 7. coordinator.py — `X8000Coordinator` (`coordinator.py`)

Live state initialized in `__init__` from `entry.options`:
`normal_interval`, `cool_down_interval`, `debounce_time`, `notify_errors`,
`daily_api_quota`, `passive_multiplier`,
`skipped_count`, `in_cool_down`. Smart-polling diagnostics also live here:
`current_tier`, `current_interval_active`, `current_interval_passive`.
Polling algorithm: `polling_algorithm` (the option, the only stored one;
`smart_polling_enabled` is a property = option != off), `active_algorithm`
(tiered / paced this cycle, None with smart polling off), `_paced_interval`,
`c2c_slow_retry_plan` (set by `__init__._schedule_c2c_retry`).

Key methods:
- `zones` — the `polling.ZoneSnapshot` (active, passive, unread, weight W) from
  the last known modes (`_zone_snapshot`); the one count (ENG-01). Refreshed at
  the start of every cycle and in the `async_update_listeners` override, which
  runs after a cycle stores its data, on `async_set_updated_data` (webhook) and
  from `notify_listeners_only` (commands, after `apply_optimistic` patched the
  mode). Read by paced, the demand accumulator, the projections and the
  *Active Thermostats* sensor.
- `linear_projected_calls` (property) — `polling.linear_projection`:
  `call_count / day_fraction`, raw count before `PROJECTION_MIN_DAY_FRACTION`.
  The tiered veto's input; the `linear_projection` attribute.
- `projected_daily_calls` (property) — `polling.forward_projection` at the
  current pace: used + W × T / tick + other calls ahead (rate of
  `call_count − status_read_count`; 0 when `status_read_count` is None, the
  upgrade day). No reads while frozen; every zone at each
  tick when smart polling is off or in Cool Down. Backs the *Projected Daily
  Calls* state; `demand_at_base` (tick = base) is auto's in-day input;
  `projected_over_budget` (state > quota) is the sensor's `over_budget`.
- `_async_update_data:` (adaptive poll loop):
  - algorithm — `_resolve_algorithm` (tiered option: tiered, no other work;
    paced; auto: `polling.auto_day_start` once per quota day, then
    `polling.auto_in_day_switch` tiered → paced only, on the forward demand
    at base, no day-fraction gate), then
    `_account_base_demand` (W × elapsed / base; `_read_status` takes the
    status reads' real calls back out). Leaving paced restores the base tick.
  - paced — `_paced_cycle`: `polling.paced_interval` on `quota − used −
    reserve`, reserve = `polling.paced_reserve` = max(C2C slow retries left
    today `polling.known_c2c_calls`, other calls ahead `polling.other_calls_ahead`
    via `_other_calls_ahead`, the same estimate as the forward projection; on
    the upgrade day it is 0, so the reserve is the known C2C retries),
    frozen floor shared
    (`polling.frozen_threshold`), `update_interval` = the tick (not in Cool
    Down); zones due by `polling.is_due`. Cool Down recovery restores the tick
    of the algorithm in use (`_interval_after_cool_down`).
  - budget net (tiered) — if smart polling, derive tier from
    `remaining = daily_api_quota - call_count`: **frozen** (< `FROZEN` floor →
    skip all scheduled polls, rely on free webhooks), then a **pacing veto**
    (`on_track = linear_projected_calls < quota` → stay Normal; relaxation only,
    never applied to frozen), then **survival**, **economy**, **normal**.
    Thresholds are quota fractions, active intervals are
    `normal_interval × factor`, passive = `active × passive_multiplier`.
    Publishes `current_tier` + enforced intervals for the diagnostics.
  - per-device skip logic (frozen short-circuit, then active vs passive by
    `mode`), copies old data on skip.
  - success/cool-down recovery `:228–246`; inline 429 abort `:225–226`.
  - typed excepts `:450–494`; generic safety-net `:495`. The inline 429
    abort is shielded from the generic net by an `except UpdateFailed: raise`.
  - offline gateways: `offline_topologies` set. `GatewayOfflineError` → WARNING
    on the first offline poll, DEBUG while it persists, INFO "back online" via
    `_mark_gateway_online` on the next poll/webhook with data. An offline device
    is **excluded from the preserve-last-known fallback**, so its entities go
    unavailable whether it dropped at boot or mid-run; with no data it is also
    never skipped by smart polling, so recovery is seen on the next cycle.
  - per-device `X8000ApiError` (5xx, timeout, other 4xx): transition-only via
    `api_failures` (topology_id → `api.failure_signature`, e.g. `HTTP 500`):
    ERROR on a new/different failure, DEBUG while the same one repeats, INFO
    "API calls recovered" in `_mark_gateway_online` on the next fresh data.
  - logs name devices via `_label(topology_id)` → the name from
    `topology_names` (filled from `selected_thermostats` in `__init__`), or
    `api.mask_id(topology_id)` when there is none — never the full id.
- `enter_cool_down:664` — sets `in_cool_down`, fires `{DOMAIN}_event` (raw ids:
  automation contract), persistent notification via `_notify` (translated), sets
  cool-down interval (applies from the next scheduled refresh),
  `notify_listeners_only()`; does not raise. Also called by the C2C subscription
  on a `RateLimitError`.
- `_trigger_rate_limit_abort:651` — `enter_cool_down` + **raises `UpdateFailed`**.
- `program_number(value):65` (module function) — program number as int or None;
  used by the climate preset match.
- `async_force_token_refresh:719` (button target).
- `notify_listeners_only` → `async_update_listeners()`.
- **Problems shown in the UI** (ids and translation keys in `const.py`, texts in
  `translations/*.json` → `exceptions`, loaded once at setup by
  `async_load_texts` and read sync by `_text`; HA has no translation category
  for persistent notifications, `exceptions` is the closest documented one):
  - `_notify(id, key, **placeholders)` — persistent notification, gated by
    `notify_errors`, created on transitions only; `_dismiss(id)` is not gated;
    `dismiss_notifications()` clears the per-device and budget notices at
    unload (their transition state resets on reload).
  - Cool Down → one notice (`NOTIFICATION_ID_COOL_DOWN`), dismissed on recovery.
  - Gateway offline → one notice per topology, dismissed in `_mark_gateway_online`.
  - Persistent API error → one notice per topology on a new failure signature,
    dismissed on the device's first fresh data.
  - Budget frozen → one notice per entry on entering `TIER_FROZEN`, dismissed
    when the tier leaves it. Survival/economy stay log-only.
  - `command_error(key, topology_id, error=None, **placeholders)` → a
    translated `HomeAssistantError` raised by climate/select when a command is
    refused (Cool Down, no data, unknown option) or fails; the log line stays.
  - C2C unavailable (subscription 404 → slow retry) is log-only: one WARNING
    on entering slow mode. The persistent repair issue of 1.5.18–1.5.19 is
    deleted at every setup (`__init__._delete_legacy_c2c_issue`, a no-op when
    absent) until that cleanup is removed.
- `apply_optimistic(topology_id, patch)` → merges a command payload into
  `data[topology_id]` so the post-command re-parse reads the new state.
- `update_from_webhook:796` — debounce via monotonic (`:808`), hybrid plant_map
  lookup, `_extract_chronothermostats`, `_get_topology_id`.

## 8. webhook.py (`webhook.py`)

- `X8000WebhookHandler.handle_webhook` — validates dict, filters keys,
  pushes to every coordinator via `update_from_webhook`. Registered with
  `local_only=False`.

## 9. config_flow.py (`config_flow.py`)

- Steps: `user` (client_id/secret/subscription_key/external_url) → auth-code
  (paste redirected `browser_url`) → `select_thermostats`.
- `async_step_reconfigure`: **menu** with three self-contained sub-flows —
  `reconfigure_url`, `reconfigure_credentials`, `reconfigure_devices`. None
  mutates the running entry until it completes and validates; an aborted/failed
  dialog leaves the production entry untouched.
  - `reconfigure_url`: edit `external_url` (the C2C webhook target) in place.
    Best-effort deletes the old-URL subscriptions via
    `_async_cleanup_old_subscriptions` (uses the loaded `coordinator.api`), then
    `async_update_reload_and_abort` — reload re-subscribes the new URL (409/200).
  - `reconfigure_credentials`: renew `client_id`/`client_secret`/`subscription_key`
    (old values pre-filled) and re-run OAuth. New secrets live only in flow-local
    `self.data` (+ `_reconfig_entry_id`); the OAuth dance reuses
    `async_step_get_authorize_code`, which — when `_reconfig_entry_id` is set —
    finalizes by `async_update_reload_and_abort` **only after** health-check +
    token exchange + `get_plants()==200` validate the new creds. Preserves
    `external_url` and `selected_thermostats` (entity_ids/history kept); plant
    re-selection is skipped.
  - `reconfigure_devices`: re-select exposed thermostats (add/remove). Re-scans
    live topology via the loaded `coordinator.api` (current tokens, no OAuth),
    pre-checks the currently-selected (keyed on `topology_id`), rebuilds
    `selected_thermostats` preserving unchanged entries. Plants that drop out
    entirely get their C2C subscription deleted (`_async_delete_plant_subscriptions`,
    reversible). De-selected devices are **not** force-removed — they go
    "unavailable" and are user-removable via `async_remove_config_entry_device`
    (`__init__.py`), which only permits deleting orphaned thermostats (never a
    still-selected one nor the shared service device).
  - Reconfigure flow needs HA ≥ 2024.4; the integration minimum is HA 2026.11.0
    (`MIN_REQUIRED_HA_VERSION`, set by the native climate temperature API in `climate.py`).
- Every abort reason / form error is a translation key under `config.abort` /
  `config.error` in all 6 `translations/*.json` (no raw text). Cloud failures:
  `api_http_error` ({status}, {message}), `api_network_error` ({error}),
  `api_auth_failed`, `plants_timeout`, `plants_error` ({status}),
  `no_thermostats`; placeholders passed via `async_abort(description_placeholders=…)`.
  Log lines name plants by their plant name from GET /plants (`_plant_names`).
- `single_instance_allowed`. Stores `access_token_expires_on` (datetime) in
  `entry.data`. **No `async_get_options_flow`** — intentional; config numbers/
  switches own the tuning options. All install-time `entry.data` (credentials,
  external_url, device selection) is user-editable via the reconfigure menu.

## 10. Entities

### climate.py — `X8000Climate` (`climate.py`)
- `_update_state_from_coordinator` maps thermometer/setPoint/mode/function/
  loadState → hvac_mode/action/preset.
- Optimistic set + revert-on-failure for hvac_mode/temperature/preset. On success
  also calls `coordinator.apply_optimistic(topology_id, payload)` so the immediate
  `notify_listeners_only()` re-parse reads the new state instead of clobbering the
  optimistic value with the stale cache.
- `in_cool_down` gates commands; `available` requires `topology_id` in
  `coordinator.data`. `unique_id = {DOMAIN}_{topology_id}_climate`.
- `extra_state_attributes` only when logger DEBUG.

### sensor.py (`sensor.py`)
- `X8000BaseSensor` + `_get_nested_value` safe path walker (`:176`).
- Per device: Temperature, Humidity, TargetTemperature (all `MEASUREMENT`,
  LTS-enabled), Mode (`MODE_MAP`), Status (`X8000LoadStateSensor`,
  `LOAD_STATE_MAP`), BoostTimeRemaining (0 when inactive), Program,
  `X8000DeviceApiCountSensor`.
- Singletons: `X8000GlobalApiCountSensor` (`:524`, `TOTAL_INCREASING`,
  DIAGNOSTIC, listens to every coordinator tick), `X8000SkippedPollsSensor`
  (`:578`), `X8000TokenExpirySensor` (`:630`), `X8000PollingTierSensor`
  (`:694`), `X8000ProjectedCallsSensor` (`:777`, state = forward projection;
  attributes `linear_projection`, `demand_at_base`, `daily_quota`,
  `over_budget`), `X8000ActiveThermostatsSensor` (`:846`, `MEASUREMENT`,
  state = `zones.active`; attributes `passive`, `unread`, `read_weight`).
- `X8000DeviceApiCountSensor.native_value:933` →
  `api.usage_stats.get(topology_id, 0)`.

### binary_sensor.py (`binary_sensor.py`)
- `X8000AuthProblemBinarySensor` (device class PROBLEM) — **on** only when
  `api.auth_broken` (permanent failure driving reauth); always `available`.

### select.py (`select.py`)
- `X8000BoostSelect` options `["off","30","60","90"]`; heuristically infers the
  current option from `activationTime` (`_update_state_from_coordinator:163`).
- `X8000ProgramSelect` options = program names; optimistic write + revert (both
  merge into the coordinator cache via `apply_optimistic`).
- `X8000PollingAlgorithmSelect` — *Smart Energy Saving* (service device,
  CONFIG, English `_attr_name` for a stable entity_id
  `select.*smart_energy_saving`, translation key `polling_algorithm` for the
  state labels, options off/tiered/paced/auto) → `coordinator.set_polling_algorithm`, persists the
  option, requests a refresh.

### number.py (`number.py`)
- `X8000BaseNumber._update_config_entry:111` — writes `entry.options` (no
  `await` on `async_update_entry`, correct), then conditional refresh.
- `UpdateInterval` (shows `normal_interval`, not the cool-down penalty),
  `CoolDown` (force_refresh=True), `Debounce`, `DailyQuota`, `PassiveMultiplier`.

### switch.py (`switch.py`)
- `X8000NotifyErrorsSwitch` — mutates coordinator + persists to options (the
  Smart Energy Saving switch became a select in 1.2).

### button.py (`button.py`)
- `X8000ForceTokenButton` → `coordinator.async_force_token_refresh()`. Always
  available (must work when API is broken).

---

## 11. Cross-cutting conventions
- Every `extra_state_attributes` returns `{}` unless `_LOGGER.isEnabledFor(DEBUG)`
  — raw payloads are debug-only.
- Config entities (`number`/`switch`/`button`) are always `available` so the user
  can retune while the API is down.
- `unique_id` pattern: `{DOMAIN}_{topology_id}_{role}` for device entities,
  `{DOMAIN}_{role}_{entry_id}` for service-level ones.
- Device grouping: real thermostats under `(DOMAIN, topology_id)`; the singleton
  diagnostics/config entities under a virtual "BtLegrand Service"
  `(DOMAIN, entry_id)` device.
