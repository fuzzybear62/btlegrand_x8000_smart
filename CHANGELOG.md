# Changelog

All notable changes to this project are documented here. This project adheres
to [Semantic Versioning](https://semver.org/).

## [1.6.3] - 2026-11-30

### Fixed
- *Paced* no longer freezes, with calls still left, on the day this version
  is installed over an earlier one (1.6.2 and before). Status reads were counted only from the upgrade,
  so the earlier reads looked like other calls and the reserve exceeded the
  remaining budget. The other calls ahead are now used only when status reads
  have been counted since 00:00 UTC; otherwise, until the next reset, the
  reserve is the scheduled C2C slow retries (as in 1.6.1) and *Projected Daily
  Calls* leaves the other calls out.

## [1.6.2] - 2026-11-30

### Added
- Manifest category `climate.thermostats_heating` (Marketplace catalog metadata).

### Changed
- *Paced* reserves the calls that are not status reads still due today
  (commands, token, C2C): the budget it spreads is quota − calls used − the
  larger of the scheduled C2C slow retries and the other calls at today's rate.
  A Paced day now ends on the quota instead of slightly above it, and
  *Projected Daily Calls* in Paced sits at about the quota.

## [1.6.1] - 2026-11-30

### Added
- **Active Thermostats** diagnostic sensor on the *BtLegrand Service* device:
  the zones polled as active, with `passive`, `unread` and `read_weight` in
  attributes (state class measurement, so its history is kept).

### Changed
- *Projected Daily Calls* now projects forward at the current pace: calls used
  + the reads left until 00:00 UTC with the zones on now + the other calls
  (commands, token, C2C) at today's rate. It reacts when zones are switched on
  or off. New attributes `linear_projection` (the former figure, still the
  Tiered pacing veto's input, unchanged) and `demand_at_base`; `over_budget`
  follows the new state.
- *Auto* switches Tiered → Paced inside the day on the forward demand at base
  (`demand_at_base` above quota + 10%), at any hour of the day; `auto_reason`
  reads `switched_paced: demand at base N > 550 at HH:MM UTC`.

## [1.6.0] - 2026-11-30

### Breaking
- The *Smart Energy Saving* switch is replaced by the *Smart Energy Saving*
  select (Off / Tiered / Paced / Auto). The migration keeps your setting
  (switch off → *Off*, on → *Tiered*) and removes the old switch entity, so
  automations and dashboards using `switch.*smart_energy_saving` must move to
  the select, `select.*smart_energy_saving` (same name, new domain).

### Added
- **Smart Energy Saving** select on the *BtLegrand Service* device (*Off*
  polls every zone at the Update Interval, as the old switch turned off):
  - *Tiered (adaptive)* — the default, unchanged: base interval with the
    Economy / Survival / Frozen tiers.
  - *Paced (constant)* — spreads the remaining daily budget evenly to the
    00:00 UTC reset: tick = max(Update Interval, weight × time left / budget),
    with the current active/passive mix and the scheduled C2C slow retries
    reserved. No Economy / Survival; the Frozen floor is kept.
  - *Auto* — picks Paced or Tiered each quota day from yesterday's demand at
    base (±5% band), and switches Tiered → Paced inside the day when the
    projection exceeds the quota by 10%. The choice survives restarts.
- *Polling Tier* gains the `paced` state and the attributes `algorithm`,
  `algorithm_option`, `yesterday_base_demand` and, in Auto, `auto_reason`;
  its states are translated.
- Host tests for the pure polling decisions (`tests/`, plain pytest).

### Changed
- Config entry version 1.2: the `smart_polling_enabled` option becomes
  `polling_algorithm` (`off` when it was false, `tiered` otherwise). The usage store moves to version 1.2 (adds the
  demand at base and the auto state; old data is kept).
- *Update Interval* is the base interval for Tiered and the fastest tick
  allowed for Paced.

## [1.5.21] - 2026-11-29

### Changed
- **Errors are no longer silently swallowed.** Entity state writes no longer
  wrap `async_write_ha_state()` in a silent `except`: Home Assistant's
  coordinator already logs a failing listener with its traceback and goes on
  with the others. The per-module usage counter and the nested-value reader
  of the sensors drop their catch-all (the reader now catches only a failed
  type cast).
- Docstrings in technical English on the API endpoint wrappers, the C2C
  retry callback and the remaining undocumented entity methods.

## [1.5.20] - 2026-11-29

### Changed
- **Daily API usage follows Legrand's quota day (00:00 UTC).** The call and
  skip counters, the *Projected Daily Calls* sensor and the budget tiers now
  reset and plan at 00:00 UTC, when Legrand resets the 500 calls/day quota
  (observed; Legrand's public documentation does not state the time), instead
  of local midnight. In Central Europe the old counter reset 1–2 h early and
  believed it had a fresh quota while Legrand still counted the old day. The
  stored counter is kept across the upgrade (a date ahead of the UTC day is
  not reset). Daily history charts still bucket by the local day.

### Removed
- **C2C repair issue.** Legrand's push service answers 404 for the account and
  there is nothing to fix in Home Assistant or on the developer portal, so the
  repair issue added in 1.5.18 is gone; the one-time WARNING in the log stays.
  An issue left by 1.5.18–1.5.19 is deleted at setup.

## [1.5.19] - 2026-11-29

### Fixed
- **Front Door 403 "Request blocked" removed at its root.** The Legrand cloud
  sets the cookies `dtCookie` and `My_prod_session` on every response; Home
  Assistant's shared HTTP session stored them for the whole HA process and
  sent them back, and the Azure Front Door answered 403 "Request blocked"
  from the second call on (it survived integration reloads; only a restart
  gave one good call). Every call to the Legrand cloud (API and auth host,
  config flow included) now goes through one integration-owned session
  (`cloud_session.py`) that never stores or sends cookies. The 403 →
  `FrontDoorBlockedError` → Cool Down handling of 1.5.15 stays as a defensive
  net; the block was not a rate limit, as 1.5.15 assumed.

## [1.5.18] - 2026-11-29

### Added
- **Problems shown in the Home Assistant UI**, each raised once when it starts
  and cleared by itself when it ends:
  - persistent notification per thermostat when its gateway goes offline, and
    when its API calls keep failing (cleared on the first successful update);
  - persistent notification when the daily API budget is exhausted and
    scheduled polling is frozen (cleared when polling resumes);
  - repair issue while the Legrand cloud refuses the C2C push subscription
    (HTTP 404, slow retry); cleared when a subscription succeeds.
  The notifications follow the *Notify Errors* switch; the repair issue does not.
- Thermostat commands (mode, temperature, preset, program, Boost) that are
  refused (Cool Down, no data yet, unknown option) or fail now show an error
  in the UI instead of failing silently. The log line is kept.

### Changed
- The Cool Down notification text is translated (en, it, de, es, fr, pt).
  Behaviour unchanged.

## [1.5.17] - 2026-11-28

### Fixed
- The "C2C subscription still failing" WARNING is logged once on the switch to
  slow retry; Cool Down deferrals at that stage no longer repeat it.

### Changed
- The climate fallback setpoints (20 °C manual, 21 °C Boost, used only when no
  target is known) are named constants in `const.py` with their rationale.
  Values unchanged.

## [1.5.16] - 2026-11-28

### Changed
- **Breaking: Home Assistant 2026.11.0 or newer is now required** (was
  2024.4.0). The thermostat entity uses the `native_*` climate temperature API
  added in 2026.11 (`native_temperature_unit`, `native_current_temperature`,
  `native_target_temperature`). Users on an older Home Assistant must update
  it before installing this version, or stay on 1.5.15.

### Fixed
- **No climate deprecation warnings on Home Assistant 2026.11+.** The warning
  "provides the deprecated _attr_temperature_unit" and the runtime "Detected
  code that writes/reads" reports are gone. Behaviour and the unit sent to the
  Legrand API are unchanged.
- **Quieter log during Cool Down.** While the C2C retry waits for the Cool
  Down to end, its reschedule line "Scheduled C2C subscription retry in …" is
  now DEBUG instead of one INFO line per minute. Normal retries still log it
  at INFO.

## [1.5.15] - 2026-11-28

### Fixed
- **A Front Door "Request blocked" is now a rate limit.** An HTTP 403 whose
  body is the Azure Front Door "Request blocked" page raises
  `FrontDoorBlockedError` (a `RateLimitError`): no retry at any layer, Cool
  Down is entered, and the C2C subscription stops for the remaining plants
  (they are retried by the C2C backoff once Cool Down ends). Other 403s are
  handled as before.
- **C2C 404 goes straight to slow retry.** When the subscription answers
  HTTP 404 (C2C notifications not available for the account), one WARNING
  says so and the retry switches to `C2C_SLOW_RETRY` (6 h) at once, instead
  of spending the fast backoff schedule. Polling keeps working.
- **401 refreshes the token once.** A request that gets 401 refreshes the
  token at most once and retries once; a second 401 raises `AuthBrokenError`
  (re-authentication), instead of refreshing on every attempt.
- **The climate preset matches the program number as int.** Legrand sends the
  number as a string; the comparison now normalises both sides, like the
  Program select.
- **"Loaded N devices" counts the selected thermostats.**

### Changed
- **Subscription POSTs are spaced.** With several plants, consecutive C2C
  subscription POSTs wait `C2C_SUBSCRIBE_SPACING` (10 s, empirical) to avoid
  bursts that trigger the cloud block.
- **Cool Down at setup defers the C2C subscription** to the background retry
  instead of skipping it until the next reload.
- **Fewer ids in logs.** Coordinator log lines name a device by its name (or a
  masked id when it has none); the DEBUG "API Call #" line shows the path with
  the plant id masked. Expected subscription 4xx are logged at DEBUG by the
  API layer and reported once by the C2C transition log.

## [1.5.14] - 2026-11-28

### Fixed
- **The config flow shows the real Legrand cloud error.** The endpoint health
  check used to swallow every exception and abort with the fixed text "API
  endpoint unreachable". It now reports why it failed. The flow aborts with a
  translated message that carries the HTTP status and the cloud's own message
  (e.g. `HTTP 403: Request blocked`), the network error class, or an
  authentication failure. As before, a failed check leaves the live entry
  untouched.
- **The C2C subscription no longer gives up.** After the backoff schedule
  (60s → 120s → 300s → 600s×3) is exhausted, the retry continues every 6 h
  (`C2C_SLOW_RETRY`) until it succeeds or the entry is unloaded. Before, the
  user had to reload. The switch to slow mode and the final success are each
  logged once. Each attempt costs one call per failed plant. Cool Down still
  defers a retry without using up an attempt. A retry already running when
  the entry unloads no longer schedules a new one.

### Changed
- **A persistent cloud error is logged on transitions only.** API failures are
  tracked per call kind (method + endpoint pattern, ids replaced by `{id}`) and
  status. The first failure logs at `ERROR`/`WARNING` with the Front Door
  request reference. Identical repeats log at `DEBUG`. Recovery logs once at
  `INFO`. Per-plant C2C failures and the per-thermostat "API Error" line of
  the update cycle follow the same rule (no more ERROR every poll).
- **Logs carry no external domain or plant ids.** The webhook URL is logged
  with its host masked (`https://***/api/webhook/...`). Plants are named after
  their thermostats (C2C) or by their plant name (config flow); without a name
  only the last 4 characters of the id are shown (`plant …1a2b`).
- **Authentication failures while listing plants** in the config flow now abort
  with the authentication message instead of an HTTP error without a status.
- **Every config-flow message is a translation key**, in all 6 languages. This
  replaces the raw-text abort reasons and adds the error keys that were
  missing (`value_empty`, `auth_callback_error`). The `invalid_url` error had a
  `{message}` placeholder that was never filled; it now states the rule.

## [1.5.13] - 2026-09-30

### Fixed
- **"Gateway Offline" no longer logs two ERRORs every poll.** When the Legrand
  cloud answers 404 "Gateway Offline" for a thermostat (device off the cloud, not
  an integration fault), the API layer raises a typed `GatewayOfflineError`
  without logging. The coordinator logs a single `WARNING` when the device goes
  offline, stays quiet (`DEBUG`) while it remains offline, and logs an `INFO`
  when it comes back (via poll or webhook).
- **Offline mid-run now goes unavailable.** A thermostat whose gateway drops
  while Home Assistant is running no longer keeps showing its last-known state
  indefinitely: it is excluded from the last-known fallback, so its entities
  become unavailable, the same as a device that is offline at startup. Polling
  continues, so recovery is picked up on the next cycle.

### Changed
- **Log lines name the thermostat.** Coordinator logs show the device name next
  to the topology id (e.g. `Living Room (1a2b3c4d…)`) instead of the bare id.

## [1.5.12] - 2026-09-13

### Fixed
- **C2C subscription timeouts no longer spam error tracebacks.** The subscription
  POST is validated by the Legrand cloud calling back the webhook URL, which
  routinely takes longer than the standard 20s timeout. Previously the resulting
  `asyncio.TimeoutError` fell through to the catch-all handler and was logged as
  an "Unexpected error" with a full stack trace (and an empty error message),
  without any retry. It is now handled as a transient network condition: a single
  one-line `WARNING` and a clean `X8000ApiError`, no traceback.
- **Longer, non-multiplied timeout for the subscription call.** The subscription
  POST now uses a dedicated 45s ceiling (`HTTP_TIMEOUT_SUBSCRIPTION`) and opts out
  of the HTTP-layer retry loop, so the wait isn't multiplied by `max_attempts`
  (which would block setup for minutes). Retries stay owned by the existing C2C
  backoff schedule (60s → 120s → 300s → 600s×3). Other API calls are unchanged
  (20s + exponential retry).

## [1.5.11] - 2026-09-07

### Added
- **Brand icon.** Bundled brand images under `custom_components/btlegrand_x8000/brand/`
  (`icon.png`, `icon@2x.png`, `logo.png`, `logo@2x.png`), reusing the official Bticino
  brand assets. On Home Assistant 2026.3.0+ these are served via the local brands proxy
  and take priority over the CDN, so the integration shows its icon in Settings →
  Devices & Services instead of the generic placeholder.

## [1.5.10] - 2026-09-07

### Added
- **INFO log line on successful setup.** When the integration finishes loading it
  now emits `Legrand/Bticino Smarther X8000 integration setup completed. Loaded N
  devices.`, matching the F454 integration. The count comes from the coordinator's
  loaded thermostats, falling back to the number of configured `selected_thermostats`
  when the first refresh was skipped (Cool Down).

## [1.5.9] - 2026-09-06

First tagged release (HACS-installable).

### Fixed
- **C2C subscription now auto-recovers from transient cloud failures.** When the
  Legrand/Bticino cloud returns a persistent error (e.g. HTTP 500) while
  registering the C2C webhook subscription at setup, the integration no longer
  stays unsubscribed until the next manual reload. It retries in the background
  with backoff (60s → 120s → 300s → 600s×3), re-attempting only the plants that
  failed, and defers (without consuming an attempt) while a rate-limit Cool Down
  is active. Polling remains active throughout; the pending retry timer is
  cancelled on unload.

[1.5.12]: https://github.com/fuzzybear62/btlegrand_x8000_smart/releases/tag/v1.5.12
[1.5.11]: https://github.com/fuzzybear62/btlegrand_x8000_smart/releases/tag/v1.5.11
[1.5.10]: https://github.com/fuzzybear62/btlegrand_x8000_smart/releases/tag/v1.5.10
[1.5.9]: https://github.com/fuzzybear62/btlegrand_x8000_smart/releases/tag/v1.5.9
