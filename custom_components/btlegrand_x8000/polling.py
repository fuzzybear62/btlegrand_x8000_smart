"""Pure decisions of the polling algorithms (paced pace, auto choice, demand,
zone snapshot and end-of-day projections).

No Home Assistant import: the coordinator owns the state and calls these
functions every cycle, so the rules live in one place (ENG-01) and run in host
tests without the Home Assistant harness. Every value comes from const.py.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Iterable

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
    OTHER_CALLS_MIN_ELAPSED,
    CONF_POLLING_ALGORITHM,
    LEGACY_CONF_SMART_POLLING,
    PACED_DUE_TOLERANCE,
    PASSIVE_MODES,
    PROJECTION_MIN_DAY_FRACTION,
    STATUS_READS_FULL_DAY_KEY,
    STATUS_READS_KEY,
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


@dataclass(frozen=True)
class ZoneSnapshot:
    """Zones by polling class at one moment, and the read weight they make.

    ``active`` and ``passive`` come from the last known mode; ``unread`` zones
    have no data yet and are polled as active (read at the next cycle), so
    ``weight`` = (active + unread) + passive / multiplier.
    """

    active: int
    passive: int
    unread: int
    weight: float

    @property
    def total(self) -> int:
        """Every zone, whatever its class: the reads per tick with no slow-down."""
        return self.active + self.passive + self.unread


def zone_snapshot(modes: Iterable[str | None], passive_multiplier: float) -> ZoneSnapshot:
    """Count the zones from their last known modes; None marks a zone not read yet."""
    active = passive = unread = 0
    for mode in modes:
        if mode is None:
            unread += 1
        elif is_passive_mode(mode):
            passive += 1
        else:
            active += 1
    return ZoneSnapshot(
        active, passive, unread,
        read_weight(active + unread, passive, passive_multiplier),
    )


def linear_projection(used: int, day_fraction: float) -> int:
    """End-of-day calls extrapolated linearly: used / day fraction.

    Below PROJECTION_MIN_DAY_FRACTION the extrapolation is noise, so the raw
    count is returned. The tiered on_track veto reads this figure.
    """
    if day_fraction < PROJECTION_MIN_DAY_FRACTION:
        return used
    return round(used / day_fraction)


def new_day_usage_stats() -> dict:
    """Daily usage stats of a quota day whose counters start now, together.

    Every reset of the usage store (00:00 UTC, a finished stored day, a fresh
    store) creates the dict here, so call_count and status reads both count
    from zero and the full-day marker holds (const.STATUS_READS_FULL_DAY_KEY).
    """
    return {"total": 0, STATUS_READS_FULL_DAY_KEY: True}


def counted_status_reads(stats: dict) -> int | None:
    """Status-read calls of the quota day, or None when not counted from its start.

    Without the full-day marker (the day began under code that did not count
    status reads, e.g. the upgrade day) the count misses the earlier reads, so
    total - status reads is not the other calls (user decision D1, 30-11).
    """
    if not stats.get(STATUS_READS_FULL_DAY_KEY):
        return None
    return stats.get(STATUS_READS_KEY, 0)


def other_calls_ahead(
    used: int, status_reads: int | None, elapsed: timedelta, time_left: timedelta
) -> float:
    """Calls other than status reads (commands, token, C2C) still due today.

    Their rate so far, (used - status reads) / elapsed, held until 00:00 UTC.
    The elapsed time is floored at OTHER_CALLS_MIN_ELAPSED (first-hour noise,
    and no division by zero at the start of the day). ``status_reads`` None
    (not counted since 00:00 UTC, counted_status_reads) makes the estimate
    unknown: 0, so the paced reserve falls back to the known C2C retries and
    the projections leave the other calls out until the next quota day
    (user decision D1, 30-11, the 1.6.1 behaviour).
    """
    if status_reads is None:
        return 0.0
    other = max(0, used - status_reads)
    return other * (time_left / max(elapsed, OTHER_CALLS_MIN_ELAPSED))


def forward_projection(
    used: int,
    status_reads: int | None,
    elapsed: timedelta,
    time_left: timedelta,
    weight: float,
    tick: timedelta | None,
) -> float:
    """End-of-day calls going forward: used + reads ahead + other calls ahead.

    Reads ahead = W x T / tick, T the time to 00:00 UTC; ``tick`` None means
    no scheduled read is made (frozen), so no reads are ahead.
    """
    reads_ahead = weight * (time_left / tick) if tick else 0.0
    return used + reads_ahead + other_calls_ahead(used, status_reads, elapsed, time_left)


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


def paced_reserve(known_c2c: float, other_ahead: float) -> float:
    """Calls paced keeps aside for non-read calls until 00:00 UTC.

    max(known C2C slow retries, other calls ahead at today's rate). The rate
    of other_calls_ahead already includes the C2C calls made so far today, so
    adding the scheduled retries on top would count them twice while they keep
    failing; the max still covers retries that started only recently (the rate
    has not caught up yet), as the scheduled ones are certain. Paced recomputes
    every cycle, so any residual error is corrected at the next tick.
    """
    return max(known_c2c, other_ahead)


def paced_interval(
    base: timedelta,
    time_left: timedelta,
    weight: float,
    quota: float,
    used: float,
    reserve: float,
) -> timedelta | None:
    """Paced tick: I = max(base, W x T / B), B = quota - used - reserve.

    ``reserve`` is paced_reserve: the non-read calls expected until 00:00 UTC
    (user decision D2 30-11), so reads ahead + other calls ahead end on the
    quota, not above it. Returns None when no budget is left for polling
    (B <= 0): the caller then freezes, as the frozen floor does.
    """
    budget = quota - used - reserve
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


def auto_in_day_switch(demand: float, quota: float, now: datetime) -> str | None:
    """Reason to switch tiered -> paced inside the day, or None to stay.

    ``demand`` is the forward demand at base: the end-of-day calls if the rest
    of the day were polled at the base interval. Switch when it exceeds
    quota x (1 + margin). No day-fraction gate: the reads ahead are not an
    extrapolation, the other-calls term has its own floor, and a needless
    switch costs nothing (paced runs at base while the budget covers W x T).
    The caller applies it to tiered only: paced goes back at 00:00 UTC.
    """
    threshold = quota * (1 + AUTO_SWITCH_MARGIN)
    if demand <= threshold:
        return None
    return (
        f"{AUTO_REASON_SWITCHED_PACED}: demand at base {round(demand)} > "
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
