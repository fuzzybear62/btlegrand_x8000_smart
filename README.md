# Legrand / Bticino Smarther X8000 — Home Assistant Integration

A fault-tolerant Home Assistant integration for **Legrand / Bticino Smarther X8000**
chronothermostats, built for the *non-Netatmo* firmware line (the "**NOT Netatmo**"
variant that talks to the Legrand *Eliot / Works with Legrand* developer cloud, not
the Netatmo Energy API).

The design goal is **stability under a strict daily API quota**. The Legrand
developer cloud enforces a hard daily call limit; exceeding it returns `429` and can
temporarily lock the account. This integration layers an adaptive polling scheduler,
a budget-aware throttle, and a fail-fast cool-down state machine on top of a
cloud-to-cloud (C2C) webhook push so that responsiveness stays high while call
volume stays inside the quota.

> **`iot_class`: `cloud_polling`.** The integration is classified as *cloud polling*.
> It reaches the devices exclusively through the Legrand cloud REST API on an
> adaptive polling schedule. Incoming C2C webhooks are an *optimization on top* of
> polling (they deliver instant state pushes and do **not** count against the API
> quota), but the cloud-polling loop remains the source of truth and the fallback,
> so `cloud_polling` — not `cloud_push` — is the correct classification.

---

## Table of Contents

1. [Features](#features)
2. [Requirements](#requirements)
3. [Installation](#installation)
   - [Via the Marketplace (recommended)](#via-the-marketplace-recommended)
   - [Manual installation](#manual-installation)
4. [Configuration](#configuration)
   - [Setup flow](#setup-flow)
   - [Tunable options](#tunable-options)
   - [Reconfiguring after install](#reconfiguring-after-install)
5. [Architecture](#architecture)
6. [Core Logic & Algorithms](#core-logic--algorithms)
7. [Entities](#entities)
8. [Diagnostics](#diagnostics)
9. [Diagnostics dashboard](#diagnostics-dashboard)
10. [Logging](#logging)
11. [Troubleshooting](#troubleshooting)
12. [Disclaimer](#disclaimer)

---

## Features

- **Full climate control** — set operating mode (Auto / Manual / Boost / Off) and
  target temperature; read ambient temperature, humidity, and heating/idle load
  state.
- **Adaptive "smart" polling** — poll frequency is derived per device from its
  current mode, so idle/unused zones cost far fewer API calls than active ones.
- **Budget safety net** — a stateless throttle that widens polling intervals as the
  remaining daily quota shrinks, so the account reaches the quota reset (00:00 UTC)
  without a ban.
- **Fail-fast + cool-down** — an authentication or rate-limit failure on a single
  device aborts the whole cycle immediately and enters a timed cool-down, instead of
  hammering the API into a longer ban.
- **C2C webhook push** — instant updates when the setpoint or mode is changed from
  the physical device or the Legrand app; inbound webhooks are free (they don't
  consume quota).
- **Persistent token storage** — OAuth tokens are refreshed automatically (and
  *proactively*, before they expire) and persisted to the config entry, surviving
  restarts.
- **Self-healing auth with reauth prompt** — a *transient* auth-server blip only
  fails the current cycle and retries; a *permanent* failure (dead refresh token)
  raises Home Assistant's **Re-authenticate** flow so you can re-link the account
  in place, without removing the integration. The auth state is exposed as an
  **Authentication Problem** binary sensor and a **Token Expiry** sensor.
- **Granular telemetry** — diagnostic sensors for total and per-device API usage and
  for the number of polls the optimizer skipped.
- **Live retuning** — every tuning parameter is exposed as a Number/Switch entity and
  takes effect immediately, with no reload required.

---

## Requirements

- Home Assistant **2026.11.0** or newer (required by the native climate
  temperature API).
- A **Legrand developer account** (*Works with Legrand* / Eliot) with a registered
  application, providing:
  - **Client ID**
  - **Client Secret**
  - **Subscription Key**
- A publicly reachable **Home Assistant external URL** (HTTPS). This is required for
  the C2C webhook: the Legrand cloud must be able to `POST` push updates to your
  instance. Configure it under *Settings → System → Network → Home Assistant URL*.

---

## Installation

### Via the Marketplace (recommended)

This repository ships a `hacs.json` and is installable as a **custom repository**
of the Home Assistant **Marketplace** (the built-in successor of HACS since
Home Assistant 2026.11; HACS custom repositories carry over automatically):

1. In Home Assistant, open **Settings → Marketplace**.
2. Select **Add from link** (top right) and enter
   `https://github.com/fuzzybear62/btlegrand_x8000_smart` under **GitHub link**,
   then **Add** (the Marketplace asks for a GitHub connection the first time).
3. Open **"Legrand/Bticino Smarther X8000 (non-Netatmo)"** in the list and select
   **Install**, then **Install** again in the dialog.
4. **Restart Home Assistant** if asked (a repair under **Settings → System →
   Repairs** can do it for you).
5. Add the integration: **Settings → Devices & Services → Add Integration →**
   *Legrand/Bticino Smarther X8000*.

### Manual installation

1. Copy the folder `custom_components/btlegrand_x8000/` into your Home Assistant
   `config/custom_components/` directory. The final path must be
   `config/custom_components/btlegrand_x8000/manifest.json`.
2. **Restart Home Assistant.**
3. Add the integration as in step 5 above.

---

## Configuration

### Setup flow

The config flow is a three-step wizard (single instance only):

1. **Credentials** — enter your **Client ID**, **Client Secret**, **Subscription
   Key**, and confirm the **Home Assistant external URL** (pre-filled from your
   network settings).
2. **Authorization code** — the flow shows a Legrand authorization URL. Open it, log
   in, approve access, then **paste the full redirected browser URL** back into the
   form. The integration extracts the OAuth code and exchanges it for access and
   refresh tokens.
3. **Thermostat selection** — pick which of the discovered chronothermostats to add.

The refresh token is stored in the config entry and used to renew the access token
automatically; you should not need to repeat the authorization step under normal
operation.

### Tunable options

All parameters below are exposed as live **Number** / **Switch** entities under the
integration's *"BtLegrand Service"* device. Changes apply immediately (they mutate
the running coordinator and persist to the config entry) — no reload needed.

| Option | Entity type | Default | Range | Description |
| --- | --- | --- | --- | --- |
| **Update Interval** | Number | `15 min` | 1–120 min | Base polling interval for *active* devices (Tiered), or the fastest tick allowed (Paced). Lower = more responsive, more calls. |
| **Passive Zone Multiplier** | Number | `4 ×` | 1–12 | How much slower *passive* (Off / anti-frost) zones are polled vs active ones. `1` treats them like active zones; higher = fewer calls on dormant zones. |
| **Smart Energy Saving** | Select | `Tiered (adaptive)` | Off / Tiered / Paced / Auto | *Off* polls every device at the fixed Update Interval. The other options enable adaptive per-device scheduling (passive devices polled less often) and choose how the budget is spent: tiers that slow down only when the budget runs low, a constant pace that spreads the budget over the day, or an automatic choice. See [Polling algorithm](#3-polling-algorithm-tiered--paced--auto). |
| **Daily API Quota** | Number | `500` | 100–10000 | Your Legrand account's daily call limit. Drives the budget safety net. (Starter Kit default is 500.) |
| **Cool Down Interval** | Number | `60 min` | 15–180 min | Pause duration after a rate-limit / auth failure before the next attempt. |
| **Notify Errors** | Switch | `ON` | — | Raise persistent notifications for Cool Down, offline gateways, persistent API errors and an exhausted daily budget. |
| **Webhook Debounce** | Number | `1.0 s` | 0.5–5.0 s | Coalescing window for rapid webhook bursts (e.g. sliding the device's touch bar). |

> **Rule of thumb.** *Fewer calls:* raise **Update Interval** and/or **Passive Zone Multiplier**, or lower **Daily API Quota** (throttling engages sooner). *More responsive:* lower both. `Smart Energy Saving = Off` ignores both axes and polls every device at the fixed **Update Interval**.

#### Parameter reference (in depth)

Each knob below lists **what it does**, **how to think about it**, and a **worked
example**. All are live: editing the Number/Switch entity takes effect on the *next*
poll cycle — no reload.

**Update Interval** — `number`, default **15 min**, range **1–120 min**.
The base cadence at which an *active* zone (Manual / Boost / Automatic) is polled.
This is the single biggest lever on both responsiveness and daily call volume: every
other interval in the system is derived from it (passive zones, and all the budget
tiers, are multiples of this value).
> *Example.* One active thermostat at 15 min = 4 calls/hour = up to **96 calls/day**.
> Raise it to 30 min and that halves to **48 calls/day** at the cost of state that can
> be up to 30 min stale between webhook pushes. With webhooks working, real setpoint
> changes still arrive instantly regardless of this value — the interval only bounds
> how long a *missed* push can go unnoticed.

**Passive Zone Multiplier** — `number`, default **4×**, range **1–12**.
How much *slower* a passive zone (Off / Protection anti-frost) is polled compared to
an active one. A passive zone rarely changes on its own, so it doesn't need the full
cadence. Effective passive interval = `Update Interval × this`.
> *Example.* At the defaults a passive zone is polled every `15 × 4 = 60 min`
> (~24 calls/day instead of ~96 — about **75% fewer** on that zone). Set it to `1` to
> treat Off/anti-frost zones exactly like active ones (useful if you frequently flip
> them from the app and want them tracked tightly); set it to `12` for a summer-idle
> radiator you almost never touch (`15 × 12 = 180 min`, ~8 calls/day).

**Smart Energy Saving** — `select`, default **Tiered (adaptive)**; options *Off* /
*Tiered (adaptive)* / *Paced (constant)* / *Auto*. It replaces the on/off switch of
earlier versions. Any option but *Off* enables *both* adaptive axes: per-device
active/passive classification **and** the budget safety net. Choose **Off** and every
selected thermostat is polled uniformly at the flat **Update Interval**, ignoring mode
and ignoring remaining quota.
> *Example.* 5 thermostats, 3 of them Off. *Tiered:* 2 active @15 min + 3 passive @60 min
> ≈ `2×96 + 3×24 = 264` calls/day. *Off:* all 5 @15 min ≈ `5×96 = 480` calls/day — and
> no throttle to stop it overrunning a 500 quota. Avoid *Off* unless you are debugging.

The other options choose how the budget is spent. *Tiered* polls at the Update Interval and slows down only when
the budget runs low (the tiers below). *Paced* spreads the remaining budget evenly to
the 00:00 UTC reset, never faster than the Update Interval. *Auto* picks one of the
two each quota day. Details in [Polling algorithm](#3-polling-algorithm-tiered--paced--auto).
> *Example.* Tiered fits a setup whose usual day stays under the quota: full speed
> all day. Paced fits a setup that would overshoot it every day: a slightly slower
> but steady cadence instead of full speed in the morning and Survival in the evening.

**Daily API Quota** — `number`, default **500**, range **100–10000**.
Your Legrand account's real daily call ceiling — **not** a limit the integration
imposes, but the number it *budgets against*. It's the denominator for every budget
tier (Economy < 20%, Survival < 8%, Frozen < 2%) and for **Projected Daily Calls**.
Set it to your account's actual limit; the Starter Kit is **500/day**.
> *Example.* At quota 500 the tiers fire at 100 / 40 / 5 calls remaining (the Frozen
> floor is `min(5, 2%)`, so it's a flat 5 here). Raise it to 1000 (a larger plan) and
> Economy/Survival now fire at 200 / 80 while Frozen stays at 5, so throttling engages
> later and you get more responsiveness for the same safety margin. Setting it *lower*
> than your true limit is a valid way to stay conservative.

**Cool Down Interval** — `number`, default **60 min**, range **15–180 min**.
After a rate-limit (`429`) or auth failure the integration goes dormant for this long
before probing again, so a temporary ban isn't extended by continued hammering.
> *Example.* A `429` at 14:00 with the default → no calls until 15:00, then one probe;
> on success normal polling resumes. Shorten it (e.g. 15 min) only if your account's
> bans are short; the Legrand cloud tends to punish repeated early retries, so the
> 60 min default is deliberately cautious.

**Notify Errors** — `switch`, default **ON**.
When on, the integration raises a **persistent notification** in the HA sidebar when it
enters Cool Down, when a thermostat's gateway goes offline, when API calls for a
thermostat keep failing, and when the daily API budget is exhausted (polling frozen).
Each notice is raised once, when the problem starts, and disappears by itself when
it clears. Entering Cool Down also fires a `btlegrand_x8000_event`
(`type: rate_limit_exceeded`) on the event bus, which you can hang an automation off.
Turn it off for a silent, self-healing recovery. Two things are shown regardless of
this switch: a one-time **WARNING** in the log when the Legrand cloud refuses the
push (C2C) subscription (it is on Legrand's side; polling keeps working), and an
**error message** in the UI when a thermostat command is refused (Cool Down, no data
yet) or fails.
> *Example.* Keep it on to get pinged the first time your quota is too low for your
> setup; automate on the bus event to, say, flash a light or send a phone notification.

**Webhook Debounce** — `number`, default **1.0 s**, range **0.5–5.0 s**.
A coalescing window for bursts of push events. Sliding the temperature on the device's
touch bar emits many webhooks in a second; this groups them so the entity updates once
they settle, instead of flickering through every intermediate value.
> *Example.* Dragging 19.0 → 21.5 °C might fire 8 pushes in ~0.8 s. With the 1.0 s
> window the entity lands once on 21.5 °C. Raise it toward 5 s only if you see
> flickering; lower it toward 0.5 s for snappier single taps.

### Reconfiguring after install

Three install-time choices can be changed in place — without removing and
re-adding the integration — via **Settings → Devices & Services → (entry) → ⋮ →
Reconfigure**, which opens a menu with three options: **external URL**,
**Legrand credentials**, and **thermostat selection**. None of them touches the
running integration until the change is validated — if you cancel or
authorization fails, the entry keeps working on its current settings, so a
reconfigure can never leave you worse off.

**Change external URL (webhook target).** Useful when your domain / DDNS changes
or you enable/disable a reverse proxy: without it, the Legrand push subscription
would keep pointing at the old URL and push updates would silently stop.
Reconfigure retargets the subscription to the new URL and best-effort removes the
subscription bound to the old one — no re-authentication and no device
re-selection. (Removing the old subscription is non-fatal: if it can't be reached,
it is left as a harmless orphan you can clean up manually.)

**Renew Legrand credentials (re-authenticate).** The `subscription key`,
`client id` and `client secret` from the Legrand developer portal belong to the
same registration and rotate together; a rotation also invalidates the OAuth
tokens. This option pre-fills the current values, lets you edit the ones that
changed, then runs the same browser authorization as first setup to obtain fresh
tokens. Your external URL and selected thermostats (and their history) are
preserved. The integration keeps running on the current credentials until the new
ones are validated against the Legrand cloud.

**Add / remove thermostats.** The exposed thermostats are chosen at install and
are not re-discovered on reload, so a thermostat added or removed in the Legrand
app won't appear/disappear on its own. This option re-scans your plant(s) and
shows the full list with the currently-added ones pre-checked: check new ones to
add them, uncheck ones to remove them. No re-authentication is needed. Removed
thermostats become **unavailable** — you can then delete each one from its device
page (**⋮ → Delete**); still-selected devices and their history are untouched. If
removing a thermostat empties a whole plant, that plant's push subscription is
cleaned up automatically.

---

## Architecture

```
config_flow ──► __init__.async_setup_entry
                     │  builds  X8000Api  +  X8000Coordinator
                     │  registers HA webhook + C2C subscription
                     ▼
              X8000Coordinator  ◄──── push ──── webhook.py  ◄──── Legrand cloud
               (single source of truth)
                     │  adaptive poll loop  (cloud_polling)
                     ▼
   climate · sensor · binary_sensor · select · number · switch · button  (CoordinatorEntity)
```

- **`X8000Api`** — serialized HTTP client (`Semaphore(1)`, one in-flight
  request), OAuth token refresh on `401`, rate-limit handling on `429`, and a
  persistent usage counter (per-device + global, reset at 00:00 UTC).
- **`X8000Coordinator`** — a `DataUpdateCoordinator` holding all live tuning state.
  It runs the adaptive poll loop *and* ingests webhook pushes, then fans both out to
  the entities.
- **Entities** are `CoordinatorEntity` subclasses reading
  `coordinator.data[topology_id]`. The tuning entities (`number`/`switch`/`button`)
  write straight into coordinator memory **and** persist to the config entry — there
  is intentionally no separate Options flow.
- **Commands** (climate set temperature / mode / preset) call the cloud, then apply
  the change **optimistically** *and* merge it into `coordinator.data` via
  `apply_optimistic()`, so the UI sticks immediately; the free webhook and the next
  scheduled poll reconcile it against the cloud.

A fuller `file:line` map lives in [`ARCHITECTURE.md`](ARCHITECTURE.md).

---

## Core Logic & Algorithms

### 1. Smart polling (state-aware scheduling)

When **Smart Energy Saving** is not *Off*, the coordinator classifies each device every
cycle instead of polling them uniformly:

- **Active devices** — in `Manual`, `Boost`, or `Automatic` mode. Polled at the base
  **Update Interval** (default 15 min) even when the boiler is idle, so demand
  changes are captured promptly.
- **Passive devices** — in `Off` or `Protection` (anti-frost) mode. Their interval is
  multiplied by the **Passive Zone Multiplier** (default 4× → 60 min), on the
  assumption they won't change without user action.

For a mix of unused zones (guest rooms, off-season devices) the default 4× avoids
roughly **75%** of their would-be calls. Every skipped poll is counted by the *Smart
Polling Skips* diagnostic sensor.

> **Webhooks are free.** A push from Legrand carries the full device state, so it
> updates the entity **without** an API call *and* resets the device's poll timer —
> i.e. real changes make polling *rarer*, not more frequent. Polling is only the
> safety net for missed pushes.

### 2. Budget safety net (quota-aware throttle)

The coordinator continuously compares `api_call_count` against the **Daily API
Quota**. As the remaining budget falls, it tightens the schedule so the day can be
finished without a ban. The tiers are **derived from the two user knobs** rather than
fixed magic numbers: thresholds scale with the quota, active intervals scale with the
**Update Interval**, and passive intervals are `active × Passive Zone Multiplier`.

| Remaining budget | Mode | Active interval | Passive interval | Example @ defaults |
| --- | --- | --- | --- | --- |
| **≥ 20% quota** | Normal | `base` | `base × M` | 15 / 60 min |
| **< 20% quota** | Economy | `base × 2` | `base × 2 × M` | 30 / 120 min |
| **< 8% quota** | Survival | `base × 4` | `base × 4 × M` | 60 / 240 min |
| **< 2% quota** (min 5 calls) | Frozen | — scheduled polling paused — | | rely on webhooks |

*(`base` = Update Interval, `M` = Passive Zone Multiplier.)*

**Frozen** is the end-of-day safety floor: with almost no budget left, scheduled
polls stop entirely and the integration relies on the free webhook push until the
quota resets at 00:00 UTC. This prevents a self-inflicted rate-limit ban.

**Time-aware pacing (relaxation only).** The Economy / Survival tiers above are
additionally *vetoed* whenever the linear projection (calls used ÷ fraction of the
day elapsed, the `linear_projection` attribute of **Projected Daily Calls**) is still
within the quota — i.e. when the current pace would comfortably finish the day under budget,
the integration stays at Normal cadence even though the absolute remaining looks low.
This removes the annoying case of throttling late in the day (e.g. 90 calls left at
23:00, which is plenty). The veto can only *relax*, never tighten: a one-off burst
raises the projection and simply falls through to the absolute tiers, and the Frozen
floor is never vetoed. In short — throttling engages only when you are *both* low on
budget *and* on track to overshoot it.

Entering *Economy* logs at `INFO`; entering *Survival* and *Frozen* log at `WARNING`.
The live state is exposed by the **Polling Tier** diagnostic sensor.

### 3. Polling algorithm (tiered / paced / auto)

The **Smart Energy Saving** select chooses how the budget is spent (default *Tiered*,
which is the behaviour described above; *Off* disables the adaptive polling).

- **Tiered (adaptive)** — the base Update Interval with the Economy / Survival /
  Frozen tiers of the budget safety net.
- **Paced (constant)** — every cycle the tick is recomputed so the remaining budget
  lasts until the 00:00 UTC reset:
  `I = max(base, W × T / B)`, where `T` is the time left to 00:00 UTC,
  `W = active zones + passive zones / M` (the current mode mix) and
  `B = quota − calls used − reserve`. The *reserve* keeps aside the calls that are
  not status reads still due today: the larger of the scheduled C2C slow retries and
  the *other calls ahead* of **Projected Daily Calls** (commands, token, C2C at
  today's rate; the larger, not the sum, because that rate already holds the C2C
  calls made so far). So a Paced day ends on the quota, not above it. On the day of
  the upgrade to this version from an earlier one the other calls ahead are unknown (see
  **Projected Daily Calls**), so until 00:00 UTC the reserve is the scheduled C2C
  slow retries only. Passive zones are
  read every `M`-th tick. There are no Economy / Survival tiers: a command or a
  retry raises `I` a little for the rest of the day. The Frozen floor is the same as
  Tiered's (and `B ≤ 0` freezes too). The tick is never shorter than the Update
  Interval, so on a light day Paced polls exactly like Tiered's Normal tier.
- **Auto** — decides at the start of each quota day from *yesterday's demand at
  base*: the calls yesterday would have cost polling every zone at the Update
  Interval, plus every other call (commands, C2C, token). Paced when that demand
  was at least `quota × 1.05`, Tiered when at most `quota × 0.95`, otherwise the
  previous day's choice (the band avoids flip-flopping). With no history (first
  day, or Home Assistant off across a whole day) it starts with Tiered. Inside the
  day it switches Tiered → Paced once the *demand at base* going forward (the
  `demand_at_base` attribute of **Projected Daily Calls**: calls used + the reads
  left until 00:00 UTC at the Update Interval with the current zones + the other
  calls at today's rate) exceeds `quota × 1.10`. It reads the zones on now, so it can
  switch at any hour, the first one included; it goes back to Tiered only at the next
  00:00 UTC. The choice survives restarts.

*Example @ defaults (quota 500, base 15 min).* 6 active zones all day:
`6 × 1440 / 500 ≈ 17.3 min` per tick with Paced, steady until midnight; Tiered
would poll at 15 min until late afternoon, then slow down to 30 and 60 min.
5 zones: `5 × 1440 / 500 = 14.4` → the base 15 min wins, same as Tiered.

### 4. Fail-fast & cool-down

The Legrand API punishes hammering, so failures short-circuit the cycle:

1. **Fail-fast** — an authentication error or a `429` on *any* device aborts the
   entire update cycle at once, rather than repeating the failing call across the
   remaining devices.
2. **Cool-down** — the integration enters a dormant state for the **Cool Down
   Interval** (default 60 min) during which no API calls are made. If *Notify
   Errors* is on, a persistent notification is raised and a `{DOMAIN}_event` fires on
   the bus (`type: rate_limit_exceeded`).
3. **Auto-recovery** — when the timer expires, a single probe call is attempted; on
   success, normal operation resumes automatically.

Authentication failures are split by kind so a temporary auth-server hiccup is not
treated as a dead account:

- **Transient** (network blip, `5xx` from the token endpoint) — only the current
  cycle fails and the next poll retries; the stored tokens are presumed still valid,
  so no reauth is requested.
- **Permanent** (the refresh token itself is rejected — e.g. credentials rotated in
  the Legrand portal) — the coordinator raises `ConfigEntryAuthFailed`, which turns
  on the **Authentication Problem** binary sensor and surfaces Home Assistant's
  **Re-authenticate** button. Completing that flow re-runs the browser authorization
  and mints fresh tokens in place, preserving your external URL, device selection,
  and history. The **Force Token Refresh** button also works while auth is broken.

### 5. Webhook subscriptions (removal & reinstall)

To receive instant push updates, the integration registers a **C2C subscription** on
the Legrand cloud pointing at your Home Assistant webhook URL.

When you *remove* the integration, this cloud-side subscription is **intentionally
left in place** — by design, not an oversight:

- The webhook URL is stable (derived from your external URL + a fixed webhook id), so
  a later **reinstall reuses the existing subscription**: the re-subscribe request
  returns `409 Already Active`, which is treated as success. Nothing is recreated.
- An orphaned subscription is harmless in the meantime: inbound webhooks **don't
  count against your daily quota**, and once the HA webhook is gone the pushes are
  simply answered with `404`.

Note the asymmetry with the **Reconfigure** flows: removing the integration
leaves the subscription in place (above), but reconfiguring *does* clean up the
now-stale subscription automatically — changing the **external URL** deletes the
old-URL subscription, and dropping the last thermostat of a plant via **Add /
remove thermostats** deletes that plant's subscription. Both are best-effort and
reversible (a re-subscribe just returns `409`/`200` on the next reload).

For any leftover stale subscription you still want to tidy up by hand, the API
client exposes `get_subscriptions_c2c_notifications` /
`delete_subscribe_c2c_notifications` for a manual one-off cleanup.

---

## Entities

Per selected thermostat:

| Entity | Platform | Notes |
| --- | --- | --- |
| **Climate** | `climate` | Heat / Cool / Auto / Off, target temperature, preset (Boost). Shows **Unavailable** (not *Off*) when the gateway is unreachable. |
| **Temperature** | `sensor` | Ambient temperature (measurement, long-term statistics). |
| **Humidity** | `sensor` | Relative humidity (measurement, LTS). |
| **Target Temperature** | `sensor` | Current setpoint (measurement, LTS). |
| **Mode** | `sensor` | Raw operating mode (text). |
| **Status** | `sensor` | Load state — heating / idle (text). |
| **Boost Time Remaining** | `sensor` | Minutes left on an active Boost (0 when inactive). |
| **Program** | `sensor` / `select` | Active schedule program; the select lets you change it. |
| **Boost** | `select` | Off / 30 / 60 / 90 min. |
| **API Usage (per device)** | `sensor` | Diagnostic: calls that targeted this device today. |

Under the singleton *"BtLegrand Service"* device:

| Entity | Platform | Notes |
| --- | --- | --- |
| **Update Interval** | `number` | Base active interval. |
| **Passive Zone Multiplier** | `number` | How much slower Off/anti-frost zones are polled. |
| **Cool Down Interval** | `number` | Post-error pause. |
| **Webhook Debounce** | `number` | Push coalescing window. |
| **Daily API Quota** | `number` | Account limit for the budget net. |
| **Notify Errors** | `switch` | Persistent notifications on Cool Down, offline gateway, API errors, frozen budget. |
| **Smart Energy Saving** | `select` | Off / Tiered (adaptive) / Paced (constant) / Auto. |
| **Force Token Refresh** | `button` | Manually renews the OAuth token (works even when auth is broken). |
| **API Call Count (global)** | `sensor` | Diagnostic: total calls this quota day (resets at 00:00 UTC). |
| **Smart Polling Skips** | `sensor` | Diagnostic: polls avoided by the optimizer. |
| **Polling Tier** | `sensor` | Diagnostic: current throttle tier (disabled/normal/economy/survival/paced/frozen) + enforced intervals and the polling algorithm in attributes. |
| **Projected Daily Calls** | `sensor` | Diagnostic: calls we are on track to make by the 00:00 UTC reset at the current pace and zones; compare to the quota. |
| **Active Thermostats** | `sensor` | Diagnostic: zones polled as active; passive and unread zones and the read weight in attributes. |
| **Token Expiry** | `sensor` | Diagnostic (timestamp): when the current OAuth access token expires; `proactive_refresh_count` attribute counts pre-emptive renewals. |
| **Authentication Problem** | `binary_sensor` | Diagnostic (problem): **on** only when auth is *permanently* broken and reauth is required — a transient blip does not trip it. |

> The tuning entities are always `available` (even while the API is rate-limited), so
> you can retune the integration out of a cool-down.

---

## Diagnostics

Six diagnostic sensors let you *see* the adaptive machinery working instead of
trusting it blindly. Read them together: **Projected Daily Calls** answers "will I
overshoot?", **Polling Tier** answers "am I being throttled right now, and how hard?",
**Active Thermostats** answers "how many zones am I paying for?", and the three
counters explain "where did today's calls go?". Two further
**auth-health** diagnostics — **Token Expiry** and **Authentication Problem** —
answer "is my connection to Legrand about to need attention?" (see below).

**API Call Count (Global)** — `sensor`, unit `calls`, state class `total_increasing`.
The running total of API calls made this quota day across every device. Resets to `0`
at 00:00 UTC, when Legrand resets the quota (observed behaviour; Legrand's public
documentation does not state the reset time), and is persisted to `.storage/btlegrand_x8000.api_usage`, so it survives
restarts (a mid-day HA restart does **not** re-arm your whole quota). This is the raw
`calls_used` that the budget net subtracts from **Daily API Quota**.
> *Example.* Reading `264` at 18:00 UTC against a 500 quota means 236 calls of headroom
> left for the evening — comfortable. The same `264` at 10:00 UTC would be a warning sign
> (see Projected Daily Calls).

**API Usage (Per Device)** — `sensor` (one per thermostat), unit `calls`.
How many of the global calls targeted *this specific* thermostat today. The per-device
breakdown is what makes an over-budget day diagnosable.
> *Example.* If the global count is high and one bedroom device shows `96` while the
> others show `24`, that bedroom is stuck *active* (someone left it in Manual) — either
> that's intended, or bumping the **Passive Zone Multiplier** / switching it Off will
> reclaim ~72 calls/day.

**Smart Polling Skips** — `sensor`, unit `skips`, state class `total_increasing`.
A running tally of poll cycles the optimizer *chose not to make* — because a passive
zone wasn't due yet, or because the Frozen tier paused scheduled polling. It's the
direct measure of how much work smart polling saved you; a rising number is good.
Like *API Call Count*, it is **persisted across reloads and reset only at 00:00
UTC**. The *skips/day* history chart (which reads long-term statistics via `change`)
buckets by your local day, so when your time zone is not UTC each chart day mixes
two quota days; the total over several days still agrees.
> *Example.* 3 passive zones on the default 4× each skip 3 of every 4 cycles, so over
> a day this climbs by a few hundred. If it's stuck near `0`, either all zones are
> active or **Smart Energy Saving** is *Off* — you're paying full price.

**Polling Tier** — `sensor` (enum), states `disabled` / `normal` / `economy` /
`survival` / `paced` / `frozen`. The throttle state *this cycle* (`paced` while the
Paced algorithm sets the tick). Attributes expose the exact cadence being enforced so
the behaviour is observable, not guessed:
`active_interval_min`, `passive_interval_min`, `passive_multiplier`, `remaining_calls`,
`algorithm` (the one in use: `tiered` / `paced`, empty while Smart Energy Saving is
*Off*), `algorithm_option` (your choice: `off` / `tiered` / `paced` / `auto`),
`yesterday_base_demand` (Auto's input) and, in Auto only, `auto_reason` (why it chose,
e.g. `day_start_paced: yesterday 612 >= 525`).
> *Example.* `normal` with `active_interval_min: 15, passive_interval_min: 60` is the
> healthy resting state. Seeing `economy` (`active 30 / passive 120`) mid-afternoon
> means budget dropped under 20% *and* your pace was projected to overshoot. `frozen`
> means scheduled polling is paused until the 00:00 UTC reset and you're coasting on webhooks —
> data still updates on real changes, it just won't self-poll.

**Projected Daily Calls** — `sensor`, unit `calls`, state class `measurement`.
The calls the quota day will end with at the current pace, projected forward to the
00:00 UTC reset: `calls used + reads ahead + other calls ahead`, where
- *reads ahead* = `W × T / tick`: `W` the read weight of the zones now (see
  **Active Thermostats**), `T` the time left to 00:00 UTC and `tick` the active
  interval in use (none while Frozen; every zone at each tick while Smart Energy
  Saving is *Off* or in Cool Down);
- *other calls ahead* = the rate so far of the calls that are not status reads
  (commands, token, C2C) held until 00:00 UTC; in roughly the first hour of the day
  the rate is taken over that hour, so a couple of start-up calls do not explode.
  The rate needs the status reads counted since 00:00 UTC: on the day you upgrade
  to this version from an earlier one they are not, so until the next 00:00 UTC reset the
  other calls ahead are left out (taken as 0) and the projection reads lower.

This is the **single best gauge of real effectiveness**: it reacts as soon as zones
are switched on or off, instead of waiting for the calls to pile up. Attributes:
- `linear_projection` — `calls used ÷ fraction of the day elapsed` (the raw count in
  roughly the first hour): the input of the Tiered pacing veto;
- `demand_at_base` — the same forward projection with `tick` = Update Interval:
  the input of Auto's in-day switch;
- `daily_quota`, and `over_budget` (`true` when the state exceeds the quota).

In Paced the state sits at about the quota: Paced plans its reads on the budget left
after the other calls ahead, so reads ahead + other calls ahead fill it exactly (a
little below when the scheduled C2C retries are the larger reserve).
> *Example @ defaults (base 15 min, multiplier 4).* 3 active + 4 off zones,
> `W = 3 + 4/4 = 4`, at 12:00 UTC with 216 calls used (192 reads + 24 other): projected
> `216 + 4 × 48 + 24 = 432`, the same as the linear `216 ÷ 0.5`. Switch all 7 zones on
> at 12:00: `W = 7`, projected `216 + 7 × 48 + 24 = 576` (`over_budget: true`) at once,
> while the linear figure still reads 432; in Auto, the demand at base above
> `550` moves the day to Paced.

> *Known limit.* Modes come from the last read (or push), so a passive zone turned on
> outside Home Assistant without a webhook is counted as active only at its next
> read, up to `passive multiplier × tick` later.

**Active Thermostats** — `sensor`, unit `thermostats`, state class `measurement`,
diagnostic. The zones polled as *active* (last known mode not Off / anti-frost), so
its history shows how many zones the day paid for. Attributes: `passive` (Off /
anti-frost zones), `unread` (no data yet, polled as active until the first read) and
`read_weight` (`W = active + unread + passive ÷ multiplier`, the reads per active
interval that Paced, Auto and the projection use). It updates at every poll cycle,
webhook push and command; the same known limit as above applies.

**Token Expiry** — `sensor` (device class `timestamp`), diagnostic.
When the current OAuth *access* token expires. The integration renews it
*proactively* a couple of minutes before that moment, so a `401` mid-request is the
exception, not the rule. The `proactive_refresh_count` attribute tallies how many
renewals pre-empted a `401` — a steadily rising count is healthy (the proactive path
is doing its job); it says nothing about the long-lived *refresh* token.
> *Example.* A timestamp ~1 h in the future that keeps sliding forward every cycle is
> normal. If it goes stale and **Authentication Problem** turns on, the refresh token
> itself was rejected — use **Re-authenticate**.

**Authentication Problem** — `binary_sensor` (device class `problem`), diagnostic.
**On** only when authentication is *permanently* broken — the refresh token was
rejected and every cycle now raises `ConfigEntryAuthFailed` until you re-link the
account. A *transient* auth-server blip deliberately does **not** trip it. It mirrors
exactly the condition that drives Home Assistant's **Re-authenticate** prompt, so you
can hang an automation (notify, etc.) off it instead of only watching the HA notice.
> *Example.* Rotate your Legrand `client_secret` in the portal and the old refresh
> token dies → this turns on within a cycle and HA shows **Re-authenticate**. Finish
> that flow and it clears itself.

Raw device payloads are exposed via each entity's `extra_state_attributes` **only
when the integration logger is at `DEBUG`** — they are debug aids, not normal state.

---

## Diagnostics dashboard

A ready-made **Sections** view that visualises the diagnostics above — live *and*
historical — ships under [`dashboards/`](dashboards/):

- [`dashboards/diagnostics_section.yaml`](dashboards/diagnostics_section.yaml) — the
  complete `type: sections` view (paste under `views:` in the raw config editor).
- [`dashboards/diagnostics_templates.yaml`](dashboards/diagnostics_templates.yaml) —
  two helper template sensors.

**What it shows.** Three bands: (1) *today at a glance* — two radial gauges for
**budget used** and **projected** usage (both as a % of the quota, colour-shifting
green→amber→red at the Economy/Survival/over-budget thresholds), plus tiles for the
current **Polling Tier** and **skips**; (2) *today's dynamics* — a **tier timeline**
(mapped to throttle depth off→frozen) and a **projected-vs-used-vs-quota** chart; (3)
*last 30 days* — **calls/day vs quota** and **skips/day**. Per-device usage is left
to native HA **tiles** (see below), which read better in a Sections/grid view than a
custom per-device chart.

**Prerequisites.**

1. **ApexCharts Card** from the Marketplace ([RomRider/apexcharts-card](https://github.com/RomRider/apexcharts-card)) — the whole section is built on it.
2. The two helper sensors: merge `diagnostics_templates.yaml` into your
   `configuration.yaml` (`template:` block) and restart / reload templates. They
   express usage as a percentage of the *live* Daily API Quota, so the gauges stay
   correct even after you retune the quota.

**Install.** `diagnostics_section.yaml` is a **complete Sections view** (`type:
sections`, three `type: grid` sections, side-by-side cards grouped in
`horizontal-stack`). Open the dashboard's **⋮ → Edit dashboard → ⋮ → Raw
configuration editor** and paste the whole block as a new item under the top-level
`views:` list. Every ApexCharts card sets an explicit `apex_config.chart.height`
because, unlike a native `gauge`, a custom card in a section has no intrinsic height
and would otherwise collapse to just its title.

**Adjust entity ids.** The YAML assumes the default service device name
*"BtLegrand Service"* (e.g. `sensor.btlegrand_service_api_call_count`); the ids are
grouped in a comment header for quick find/replace.
Verify every id under **Developer Tools → States** (filter `btlegrand`).

**Per-device usage.** Each thermostat exposes a `sensor.<thermostat>_api_usage`
counter (today's calls that hit *that* device). Rather than cramming all of them into
one chart, drop a native **tile** card per room straight into the Sections grid — it's
clearer and needs no extra dependency:

```yaml
- type: tile
  entity: sensor.cucina_api_usage
  name: Cucina
  icon: mdi:thermostat
```

> **Data lag.** The *today* charts read state history and populate immediately. The
> *30-day* charts read Home Assistant long-term statistics, so they fill in from the
> moment statistics begin accumulating (roughly hourly) — a brand-new install shows
> them building up over the first day.

---

## Logging

The integration follows Home Assistant's standard level conventions:

| Level | When it is used | Examples |
| --- | --- | --- |
| `DEBUG` | Verbose per-cycle / developer detail. Off by default. | webhook merge results, per-device skip decisions, token-refresh plumbing, raw HTTP status. |
| `INFO` | Sparse operational milestones — setup steps, user-initiated actions, once-per-day/hour events. | setup started, C2C subscribed, user changed a setting, quota reset at 00:00 UTC, token persisted. |
| `WARNING` | Unexpected but automatically handled. | `401` triggering a refresh, transient `5xx` being retried, entering *Survival* budget mode, a per-device update returning a bad status. |
| `ERROR` | A terminal failure the user may need to act on. | non-retriable `4xx` auth failure (bad credentials / code), token refresh giving up, `429` persistent rate limit, unexpected exceptions. |

A transient server error that is retried and recovers logs only at `WARNING`/`DEBUG`
— it does **not** leave a spurious `ERROR` behind. `ERROR` is reserved for failures
that actually surface to the user.

To enable verbose logs for this integration only, add to `configuration.yaml`:

```yaml
logger:
  default: warning
  logs:
    custom_components.btlegrand_x8000: debug
```

---

## Troubleshooting

### "Unavailable" vs "Off"

- **Off** — the thermostat is powered but switched off in software.
- **Unavailable** — the integration cannot reach the Legrand cloud, or the cloud
  cannot reach your physical gateway (gateway offline). Check connectivity.

### API count shows 0 after a restore

The counter is persisted to `.storage/btlegrand_x8000.api_usage`. Restoring a backup or
deleting the storage folder resets it. The budget safety net adapts to the new
(lower) count automatically and normalizes over the next 24 hours.

### Rate limit (`429`) errors

If you hit `429`, you have exceeded your account's daily limit:

1. Check whether other apps/integrations share the same Legrand account.
2. Ensure **Smart Energy Saving** is not *Off*.
3. Increase the **Update Interval** (e.g. 20–30 min).
4. Confirm the **Daily API Quota** matches your actual account limit so the budget
   net throttles correctly.

### No push updates (only periodic polling)

C2C push requires the Legrand cloud to reach your HA webhook. Verify your **external
URL** is a valid, publicly reachable HTTPS address and that any reverse proxy
forwards the webhook path.

---

## Disclaimer

This is a community custom integration and is **not** officially affiliated with,
endorsed by, or supported by Legrand or Bticino. Use at your own risk.

This is a personal project, shared as-is: no support or maintenance is promised;
issues and pull requests may go unanswered.
