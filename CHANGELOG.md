# Changelog

All notable changes to this project are documented here. This project adheres
to [Semantic Versioning](https://semver.org/).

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
  to the topology id (e.g. `Camera Edo (a57708b2…)`) instead of the bare id.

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
