"""Pure decisions of the polling algorithms (paced pace, auto choice, demand).

No Home Assistant import: the coordinator owns the state and calls these
functions every cycle, so the rules live in one place (ENG-01) and run in host
tests without the Home Assistant harness. Every value comes from const.py.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from .const import (
    ALGORITHM_OFF,
    ALGORITHM_PACED,
    ALGORITHM_TIERED,
    AUTO_DAY_HYSTERESIS,
    AUTO_REASON_DAY_START_KEPT,
    AUTO_REASON_DAY_START_PACED,
    AUTO_REASON_DAY_START_TIERED,
    AUTO_REASON_NO_HISTORY,
    AUTO_REASON_SWITCHED_PACED,
    AUTO_SWITCH_MARGIN,
    FROZEN_BUDGET_FRACTION,
    FROZEN_BUDGET_MIN,
    CONF_POLLING_ALGORITHM,
    LEGACY_CONF_SMART_POLLING,
    PACED_DUE_TOLERANCE,
    PASSIVE_MODES,
    PROJECTION_MIN_DAY_FRACTION,
)


def is_passive_mode(mode: str | None) -> bool:
    """Return True for a mode polled as passive (off, antifrost)."""
    return (mode or "").lower() in PASSIVE_MODES


def frozen_threshold(quota: float) -> float:
    """Calls left below which scheduled polling freezes (both algorithms)."""
    return min(FROZEN_BUDGET_MIN, quota * FROZEN_BUDGET_FRACTION)


def read_weight(n_active: int, n_passive: int, passive_multiplier: float) -> float:
    """Reads per active interval: W = active + passive / multiplier."""
    return n_active + n_passive / passive_multiplier


def known_c2c_calls(
    next_retry: datetime | None,
    plants: int,
    day_end: datetime,
    retry_period: timedelta,
) -> int:
    """Calls of the scheduled C2C slow retries still due before ``day_end``.

    One call per failing plant at ``next_retry`` and every ``retry_period``
    after it; a retry exactly at ``day_end`` belongs to the next quota day.
    """
    if next_retry is None or plants <= 0 or next_retry >= day_end:
        return 0
    return plants * math.ceil((day_end - next_retry) / retry_period)


def paced_interval(
    base: timedelta,
    time_left: timedelta,
    weight: float,
    quota: float,
    used: float,
    known: float,
) -> timedelta | None:
    """Paced tick: I = max(base, W x T / B), B = quota - used - known.

    Returns None when no budget is left for polling (B <= 0): the caller then
    freezes, as the frozen floor does. The reserve is 0 (user decision 30-11):
    the pace corrects itself after every command and frozen guards the end.
    """
    budget = quota - used - known
    if budget <= 0:
        return None
    return max(base, time_left * (weight / budget))


def is_due(
    elapsed: timedelta, interval: timedelta, multiplier: float
) -> bool:
    """Paced due rule: elapsed >= interval x multiplier - interval x tolerance.

    ``multiplier`` is 1 for an active zone and the passive multiplier for a
    passive one, so a passive zone is read every M-th tick even while the tick
    drifts.
    """
    return elapsed >= interval * multiplier - interval * PACED_DUE_TOLERANCE


def base_demand(weight: float, elapsed: timedelta, base: timedelta) -> float:
    """Calls polling at base would have cost over ``elapsed``: W x elapsed / base."""
    return weight * (elapsed / base)


def auto_day_start(
    yesterday_demand: float | None, previous: str | None, quota: float
) -> tuple[str, str]:
    """Algorithm and reason for a new quota day in auto.

    Paced when yesterday's demand at base is at least quota x (1 + H), tiered
    when at most quota x (1 - H), otherwise the previous choice (tiered if
    none). No history (first day, or a day not measured) -> tiered.
    """
    if yesterday_demand is None:
        return ALGORITHM_TIERED, AUTO_REASON_NO_HISTORY
    demand = round(yesterday_demand)
    upper = round(quota * (1 + AUTO_DAY_HYSTERESIS))
    lower = round(quota * (1 - AUTO_DAY_HYSTERESIS))
    if yesterday_demand >= quota * (1 + AUTO_DAY_HYSTERESIS):
        return ALGORITHM_PACED, (
            f"{AUTO_REASON_DAY_START_PACED}: yesterday {demand} >= {upper}"
        )
    if yesterday_demand <= quota * (1 - AUTO_DAY_HYSTERESIS):
        return ALGORITHM_TIERED, (
            f"{AUTO_REASON_DAY_START_TIERED}: yesterday {demand} <= {lower}"
        )
    kept = previous if previous in (ALGORITHM_TIERED, ALGORITHM_PACED) else ALGORITHM_TIERED
    return kept, f"{AUTO_REASON_DAY_START_KEPT}: yesterday {demand} in band"


def auto_in_day_switch(
    projected: float, day_fraction: float, quota: float, now: datetime
) -> str | None:
    """Reason to switch tiered -> paced inside the day, or None to stay.

    Only once the projection is meaningful (day fraction at least
    PROJECTION_MIN_DAY_FRACTION) and above quota x (1 + margin). The caller
    applies it to tiered only: paced goes back to tiered only at 00:00 UTC.
    """
    if day_fraction < PROJECTION_MIN_DAY_FRACTION:
        return None
    threshold = quota * (1 + AUTO_SWITCH_MARGIN)
    if projected <= threshold:
        return None
    return (
        f"{AUTO_REASON_SWITCHED_PACED}: projection {round(projected)} > "
        f"{round(threshold)} at {now.strftime('%H:%M')} UTC"
    )


def migrated_polling_options(options: dict) -> dict:
    """Options of a 1.1 config entry rewritten for 1.2 (Smart Energy Saving select).

    The old switch key goes away: False -> 'off', True or missing -> 'tiered'
    (today's behaviour). An explicit algorithm already stored is kept.
    """
    migrated = dict(options)
    enabled = migrated.pop(LEGACY_CONF_SMART_POLLING, True)
    migrated.setdefault(
        CONF_POLLING_ALGORITHM, ALGORITHM_TIERED if enabled else ALGORITHM_OFF
    )
    return migrated
