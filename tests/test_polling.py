"""Host tests of the pure polling decisions (analysis §11.6, items 2-5 and 7),
of the zone snapshot and end-of-day projections, and of the 1.1 -> 1.2 Smart
Energy Saving option migration.

Every interval, threshold and default comes from ``const.py`` or ``polling.py``
(ENG-01, ENG-03): the tests choose only the scenario (zone counts, clock time,
calls used) and check the rule against the named values.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import json
from pathlib import Path

import pytest

from btlegrand_x8000.const import (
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
    C2C_SLOW_RETRY,
    CONF_POLLING_ALGORITHM,
    DEFAULT_BTLG_DAILY_QUOTA,
    DEFAULT_PASSIVE_MULTIPLIER,
    DEFAULT_POLLING_ALGORITHM,
    DEFAULT_UPDATE_INTERVAL,
    ECONOMY_INTERVAL_FACTOR,
    FROZEN_BUDGET_FRACTION,
    FROZEN_BUDGET_MIN,
    LEGACY_CONF_SMART_POLLING,
    OTHER_CALLS_MIN_ELAPSED,
    PACED_DUE_TOLERANCE,
    PASSIVE_MODES,
    POLLING_ALGORITHMS,
    PROJECTION_MIN_DAY_FRACTION,
    QUOTA_DAY_LENGTH,
    STATUS_READS_FULL_DAY_KEY,
    STATUS_READS_KEY,
)
from btlegrand_x8000.polling import (
    auto_day_start,
    auto_in_day_switch,
    base_demand,
    counted_status_reads,
    forward_projection,
    frozen_threshold,
    is_due,
    is_passive_mode,
    known_c2c_calls,
    linear_projection,
    migrated_polling_options,
    new_day_usage_stats,
    other_calls_ahead,
    paced_interval,
    paced_reserve,
    read_weight,
    zone_snapshot,
)

BASE = timedelta(minutes=DEFAULT_UPDATE_INTERVAL)
QUOTA = DEFAULT_BTLG_DAILY_QUOTA
M = DEFAULT_PASSIVE_MULTIPLIER
DAY_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
DAY_END = DAY_START + QUOTA_DAY_LENGTH
RETRY_PERIOD = timedelta(seconds=C2C_SLOW_RETRY)
# Scenario clock times of §11.6 item 2: the day start and 20:00 UTC.
EVENING = DAY_START + timedelta(hours=20)


def _expected_tick(weight: float, now: datetime, used: int, reserve: float = 0) -> timedelta:
    """The documented formula I = max(base, W x T / B) for the scenario."""
    budget = QUOTA - used - reserve
    return max(BASE, (DAY_END - now) * (weight / budget))


# --- item 2: paced tick ----------------------------------------------------

@pytest.mark.parametrize("n_active, n_passive", [(7, 0), (5, 2)])
@pytest.mark.parametrize("now, used_fraction", [(DAY_START, 0.0), (EVENING, 0.8)])
def test_paced_interval_follows_formula(n_active, n_passive, now, used_fraction):
    """I for 7+0 and 5+2 zones at 00:00 and 20:00 UTC, never below base."""
    weight = read_weight(n_active, n_passive, M)
    used = round(QUOTA * used_fraction)
    tick = paced_interval(BASE, DAY_END - now, weight, QUOTA, used, 0)
    assert tick == _expected_tick(weight, now, used)
    assert tick >= BASE


def test_paced_interval_floor_is_base():
    """A light day (one zone) paces at the base interval, as tiered Normal."""
    tick = paced_interval(BASE, QUOTA_DAY_LENGTH, read_weight(1, 0, M), QUOTA, 0, 0)
    assert tick == BASE


def test_read_weight_counts_passive_as_fraction():
    """W = active + passive / M: M passive zones weigh one active zone."""
    assert read_weight(0, M, M) == read_weight(1, 0, M)


def test_paced_interval_reserves_known_c2c_calls():
    """Scheduled C2C slow retries shrink the budget, so the tick grows."""
    weight = read_weight(7, 0, M)
    plain = paced_interval(BASE, QUOTA_DAY_LENGTH, weight, QUOTA, 0, 0)
    known = known_c2c_calls(DAY_START, 2, DAY_END, RETRY_PERIOD)
    reserved = paced_interval(BASE, QUOTA_DAY_LENGTH, weight, QUOTA, 0, known)
    assert reserved == _expected_tick(weight, DAY_START, 0, known)
    assert reserved > plain


def test_known_c2c_calls():
    """One call per plant every slow period; none at or after the day end."""
    per_day = QUOTA_DAY_LENGTH // RETRY_PERIOD
    assert known_c2c_calls(DAY_START, 2, DAY_END, RETRY_PERIOD) == 2 * per_day
    assert known_c2c_calls(DAY_END - RETRY_PERIOD, 2, DAY_END, RETRY_PERIOD) == 2
    assert known_c2c_calls(DAY_END, 2, DAY_END, RETRY_PERIOD) == 0
    assert known_c2c_calls(None, 2, DAY_END, RETRY_PERIOD) == 0
    assert known_c2c_calls(DAY_START, 0, DAY_END, RETRY_PERIOD) == 0


@pytest.mark.parametrize("drift", [0.98, 1.02])
def test_passive_zone_read_every_mth_tick_while_tick_drifts(drift):
    """With I drifting each tick, a passive zone is read every M-th tick and
    an active zone every tick."""
    tick = BASE * 2
    since_passive = since_active = timedelta(0)
    passive_reads, active_reads, ticks = [], 0, M * 6
    for n in range(1, ticks + 1):
        since_passive += tick
        since_active += tick
        tick = tick * drift
        if is_due(since_active, tick, 1):
            active_reads += 1
            since_active = timedelta(0)
        if is_due(since_passive, tick, M):
            passive_reads.append(n)
            since_passive = timedelta(0)
    assert active_reads == ticks
    gaps = {b - a for a, b in zip(passive_reads, passive_reads[1:])}
    assert gaps == {M}


def test_due_tolerance_is_half_tick():
    """Due from interval x multiplier minus the tolerance, not before."""
    edge = BASE * M - BASE * PACED_DUE_TOLERANCE
    assert is_due(edge, BASE, M)
    assert not is_due(edge - timedelta(seconds=1), BASE, M)


def test_passive_modes():
    """Off and antifrost are passive, case-insensitively; others are active."""
    for mode in PASSIVE_MODES:
        assert is_passive_mode(mode.upper())
    assert not is_passive_mode("automatic")
    assert not is_passive_mode(None)


# --- item 3: frozen floor --------------------------------------------------

def test_frozen_threshold_shared_value():
    """The floor both algorithms use: min(FROZEN_BUDGET_MIN, quota x fraction)."""
    assert frozen_threshold(QUOTA) == min(FROZEN_BUDGET_MIN, QUOTA * FROZEN_BUDGET_FRACTION)
    small_quota = FROZEN_BUDGET_MIN / FROZEN_BUDGET_FRACTION / 2
    assert frozen_threshold(small_quota) == small_quota * FROZEN_BUDGET_FRACTION


@pytest.mark.parametrize("used_over", [0, 1])
def test_paced_no_budget_freezes(used_over):
    """B <= 0 (used plus the reserve reach the quota) -> None = frozen."""
    known = known_c2c_calls(EVENING, 1, DAY_END, RETRY_PERIOD)
    used = QUOTA - known + used_over
    assert paced_interval(BASE, DAY_END - EVENING, 1, QUOTA, used, known) is None


# --- D2 (30-11): paced reserves the non-read calls ahead -------------------

def test_paced_reserve_is_the_larger_estimate():
    """max(known C2C, other ahead): the rate already holds past C2C calls."""
    assert paced_reserve(4, 27.0) == 27.0
    assert paced_reserve(8, 3.0) == 8
    assert paced_reserve(0, 0.0) == 0


# Field figures 30-11 (paced): quota 500, 397 used, ~10.4 h to 00:00 UTC,
# tick 38.89 min with the whole remaining budget; other calls ahead ~27.
FIELD_NOW = DAY_START + timedelta(hours=13, minutes=36)
FIELD_USED = 397
FIELD_STATUS_READS = 362
FIELD_WEIGHT = 6.42


def _field_projection(reserve: float) -> float:
    """Forward projection at the field point with paced planned on ``reserve``."""
    tick = paced_interval(
        BASE, DAY_END - FIELD_NOW, FIELD_WEIGHT, QUOTA, FIELD_USED, reserve
    )
    return forward_projection(
        FIELD_USED, FIELD_STATUS_READS, FIELD_NOW - DAY_START,
        DAY_END - FIELD_NOW, FIELD_WEIGHT, tick,
    )


def test_paced_projection_lands_on_quota_with_reserve():
    """Bug 30-11: planned on the whole budget, paced projected quota + other calls."""
    other = other_calls_ahead(
        FIELD_USED, FIELD_STATUS_READS, FIELD_NOW - DAY_START, DAY_END - FIELD_NOW
    )
    assert other > 0
    assert _field_projection(0) == pytest.approx(QUOTA + other)
    assert _field_projection(paced_reserve(0, other)) == pytest.approx(QUOTA)


def _paced_day(weight: int, other_per_hour: int, reserve_on: bool) -> int:
    """Calls at 00:00 UTC of a simulated paced day.

    Each tick reads ``weight`` zones (unless frozen) and the other calls arrive
    at a steady rate, counted as whole calls as they happen.
    """
    now, used, reads = DAY_START, 0, 0
    while now < DAY_END:
        other_ahead = other_calls_ahead(used, reads, now - DAY_START, DAY_END - now)
        reserve = paced_reserve(0, other_ahead) if reserve_on else 0
        tick = paced_interval(BASE, DAY_END - now, weight, QUOTA, used, reserve)
        if tick is None or QUOTA - used < frozen_threshold(QUOTA):
            tick = BASE
        else:
            used += weight
            reads += weight
        now = min(now + tick, DAY_END)
        other_so_far = int(other_per_hour * ((now - DAY_START) / timedelta(hours=1)))
        used = reads + other_so_far
    return used


@pytest.mark.parametrize("weight, other_per_hour", [(5, 10), (7, 6), (7, 10), (10, 10)])
def test_paced_day_ends_within_quota_with_other_calls(weight, other_per_hour):
    """With the reserve a heavy paced day ends on the quota, not above it.

    Without it the overshoot grows with the other calls; with it only the
    granularity of the last read batch is left (at most one tick of reads,
    as the frozen floor can be smaller than W).
    """
    without = _paced_day(weight, other_per_hour, reserve_on=False)
    with_reserve = _paced_day(weight, other_per_hour, reserve_on=True)
    assert without > QUOTA + weight
    assert with_reserve < without
    assert with_reserve <= QUOTA + weight



# Upgrade day 30-11 (D1 reopened): 1.6.x started counting status reads at the
# upgrade, mid quota day, so total - status reads held every earlier read.
# Field: quota 500, 90 calls left; the reads made before the upgrade (~385)
# were missing from status_reads, so the other calls ahead read ~264 > 90.
UPGRADE_USED = QUOTA - 90
UPGRADE_STATUS_READS = UPGRADE_USED - 385


def _stats_from_disk(stats: dict) -> dict:
    """The stats dict as a restart restores it (JSON store, kept as-is same day)."""
    return json.loads(json.dumps(stats))


def test_reset_stats_carry_the_full_day_marker():
    """Every reset starts total and status reads together: the day is fully counted."""
    stats = new_day_usage_stats()
    assert stats["total"] == 0
    assert counted_status_reads(stats) == 0


def test_upgrade_day_stats_are_not_fully_counted():
    """Stats of a day begun before 1.6.1 (no marker) give an unknown count."""
    stats = {"total": UPGRADE_USED, STATUS_READS_KEY: UPGRADE_STATUS_READS}
    assert counted_status_reads(stats) is None
    assert other_calls_ahead(
        UPGRADE_USED, None, FIELD_NOW - DAY_START, DAY_END - FIELD_NOW
    ) == 0


def test_restart_mid_day_keeps_the_marker():
    """A restart restores the same-day stats with the marker and the count."""
    stats = new_day_usage_stats()
    stats["total"] = FIELD_USED
    stats[STATUS_READS_KEY] = FIELD_STATUS_READS
    restored = _stats_from_disk(stats)
    assert restored[STATUS_READS_FULL_DAY_KEY] is True
    assert counted_status_reads(restored) == FIELD_STATUS_READS


@pytest.mark.parametrize("known_c2c", [0, 8])
def test_upgrade_day_paced_not_frozen_reserve_is_known(known_c2c):
    """Bug 30-11: with 90 calls left paced froze on the upgrade day; now it plans.

    The other calls ahead are unknown, so the reserve is the known C2C retries
    (1.6.1 behaviour) and the budget is quota - used - known.
    """
    elapsed, time_left = FIELD_NOW - DAY_START, DAY_END - FIELD_NOW
    stats = {"total": UPGRADE_USED, STATUS_READS_KEY: UPGRADE_STATUS_READS}
    raw = other_calls_ahead(UPGRADE_USED, UPGRADE_STATUS_READS, elapsed, time_left)
    assert QUOTA - UPGRADE_USED - paced_reserve(known_c2c, raw) <= 0  # 1.6.2: frozen
    other = other_calls_ahead(
        UPGRADE_USED, counted_status_reads(stats), elapsed, time_left
    )
    reserve = paced_reserve(known_c2c, other)
    assert reserve == known_c2c
    tick = paced_interval(BASE, time_left, FIELD_WEIGHT, QUOTA, UPGRADE_USED, reserve)
    assert tick is not None
    assert QUOTA - UPGRADE_USED >= frozen_threshold(QUOTA)
    assert forward_projection(
        UPGRADE_USED, None, elapsed, time_left, FIELD_WEIGHT, tick
    ) == pytest.approx(UPGRADE_USED + FIELD_WEIGHT * (time_left / tick))


def test_full_day_keeps_the_d2_reserve():
    """A fully counted day keeps D2: reserve = other calls ahead at today's rate."""
    elapsed, time_left = FIELD_NOW - DAY_START, DAY_END - FIELD_NOW
    stats = new_day_usage_stats()
    stats["total"] = FIELD_USED
    stats[STATUS_READS_KEY] = FIELD_STATUS_READS
    counted = counted_status_reads(stats)
    assert counted == FIELD_STATUS_READS
    other = other_calls_ahead(FIELD_USED, counted, elapsed, time_left)
    assert other == pytest.approx(
        (FIELD_USED - FIELD_STATUS_READS) * (time_left / elapsed)
    )
    assert paced_reserve(0, other) == other
    assert _field_projection(paced_reserve(0, other)) == pytest.approx(QUOTA)

# --- item 4: auto at the day start ----------------------------------------

UPPER = QUOTA * (1 + AUTO_DAY_HYSTERESIS)
LOWER = QUOTA * (1 - AUTO_DAY_HYSTERESIS)


def test_auto_day_start_no_history_is_tiered():
    assert auto_day_start(None, ALGORITHM_PACED, QUOTA) == (
        ALGORITHM_TIERED, AUTO_REASON_NO_HISTORY
    )


def test_auto_day_start_above_band_is_paced():
    algorithm, reason = auto_day_start(UPPER, ALGORITHM_TIERED, QUOTA)
    assert algorithm == ALGORITHM_PACED
    assert reason.startswith(AUTO_REASON_DAY_START_PACED)


def test_auto_day_start_below_band_is_tiered():
    algorithm, reason = auto_day_start(LOWER, ALGORITHM_PACED, QUOTA)
    assert algorithm == ALGORITHM_TIERED
    assert reason.startswith(AUTO_REASON_DAY_START_TIERED)


@pytest.mark.parametrize(
    "previous, expected",
    [(ALGORITHM_PACED, ALGORITHM_PACED), (ALGORITHM_TIERED, ALGORITHM_TIERED),
     (None, ALGORITHM_TIERED)],
)
def test_auto_day_start_in_band_keeps_previous(previous, expected):
    algorithm, reason = auto_day_start(QUOTA, previous, QUOTA)
    assert algorithm == expected
    assert reason.startswith(AUTO_REASON_DAY_START_KEPT)


def test_base_demand_one_tick():
    """Demand at base of one base tick is the weight: one read per zone."""
    weight = read_weight(5, 2, M)
    assert base_demand(weight, BASE, BASE) == weight


# --- item 5: auto inside the day ------------------------------------------

THRESHOLD = QUOTA * (1 + AUTO_SWITCH_MARGIN)


def test_auto_in_day_switches_above_threshold():
    reason = auto_in_day_switch(THRESHOLD + 1, QUOTA, EVENING)
    assert reason is not None
    assert reason.startswith(AUTO_REASON_SWITCHED_PACED)


def test_auto_in_day_stays_at_threshold():
    assert auto_in_day_switch(THRESHOLD, QUOTA, EVENING) is None


def test_auto_in_day_has_no_day_fraction_gate():
    """The forward demand is not an extrapolation: it may switch at 00:00."""
    assert auto_in_day_switch(THRESHOLD * 2, QUOTA, DAY_START) is not None


def test_auto_in_day_never_proposes_tiered():
    """Only tiered -> paced exists inside the day: a low demand gives no
    reason at all (paced goes back to tiered only at 00:00 UTC)."""
    assert auto_in_day_switch(0, QUOTA, EVENING) is None


# --- zone snapshot ----------------------------------------------------------

ACTIVE_MODE = "automatic"
PASSIVE_MODE = sorted(PASSIVE_MODES)[0]


def _modes(n_active: int, n_passive: int, n_unread: int = 0) -> list[str | None]:
    """Last known modes of a scenario; None is a zone not read yet."""
    return [ACTIVE_MODE] * n_active + [PASSIVE_MODE] * n_passive + [None] * n_unread


def test_zone_snapshot_counts_classes():
    zones = zone_snapshot(_modes(3, 4), M)
    assert (zones.active, zones.passive, zones.unread) == (3, 4, 0)
    assert zones.weight == read_weight(3, 4, M)


def test_zone_snapshot_unread_weighs_as_active():
    """A zone with no data yet is counted apart but polled (and weighed) as
    active; a zone with data but no mode is active."""
    zones = zone_snapshot(_modes(2, 3, 2) + [""], M)
    assert (zones.active, zones.passive, zones.unread) == (3, 3, 2)
    assert zones.weight == read_weight(3 + 2, 3, M)


def test_zone_snapshot_total_counts_every_class():
    """total (the reads per tick with no passive slow-down) is every zone."""
    assert zone_snapshot(_modes(2, 3, 2) + [""], M).total == 3 + 3 + 2


# --- forward projection -----------------------------------------------------

# Scenario clock times: the first half hour (inside the other-calls floor),
# midday and late evening.
CLOCKS = [timedelta(minutes=30), timedelta(hours=12), timedelta(hours=22)]
# Scenario other calls (commands, token, C2C) per hour elapsed.
OTHER_PER_HOUR = 2


def _scenario(weight: float, elapsed: timedelta) -> tuple[int, int]:
    """(used, status reads) of a day polled at base with W since 00:00 UTC."""
    reads = round(weight * (elapsed / BASE))
    other = round(OTHER_PER_HOUR * elapsed / timedelta(hours=1))
    return reads + other, reads


@pytest.mark.parametrize("n_active, n_passive", [(7, 0), (3, 4)])
@pytest.mark.parametrize("elapsed", CLOCKS)
def test_forward_projection_follows_formula(n_active, n_passive, elapsed):
    """used + W x T / tick + (used - reads) x T / max(elapsed, floor)."""
    weight = read_weight(n_active, n_passive, M)
    used, reads = _scenario(weight, elapsed)
    time_left = QUOTA_DAY_LENGTH - elapsed
    expected = (
        used + weight * (time_left / BASE)
        + (used - reads) * (time_left / max(elapsed, OTHER_CALLS_MIN_ELAPSED))
    )
    got = forward_projection(used, reads, elapsed, time_left, weight, BASE)
    assert got == pytest.approx(expected)


def test_forward_projection_seven_zones_over_quota_from_the_start():
    """7 active zones at base cost 7 x 96 reads a day: over the quota already
    at 00:30, which the linear projection cannot see (raw count then)."""
    weight = read_weight(7, 0, M)
    elapsed = CLOCKS[0]
    used, reads = _scenario(weight, elapsed)
    forward = forward_projection(
        used, reads, elapsed, QUOTA_DAY_LENGTH - elapsed, weight, BASE
    )
    assert forward > QUOTA
    assert linear_projection(used, elapsed / QUOTA_DAY_LENGTH) == used


def test_other_calls_rate():
    """Other calls keep their rate so far; none when all calls were reads."""
    elapsed = timedelta(hours=12)
    time_left = QUOTA_DAY_LENGTH - elapsed
    assert other_calls_ahead(100, 100, elapsed, time_left) == 0
    assert other_calls_ahead(124, 100, elapsed, time_left) == pytest.approx(24)


def test_other_calls_rate_floor_first_minutes():
    """Before the floor the elapsed time is the floor; zero elapsed is safe."""
    early = OTHER_CALLS_MIN_ELAPSED / 6
    time_left = QUOTA_DAY_LENGTH - early
    assert other_calls_ahead(2, 0, early, time_left) == pytest.approx(
        2 * (time_left / OTHER_CALLS_MIN_ELAPSED)
    )
    assert other_calls_ahead(2, 0, timedelta(0), QUOTA_DAY_LENGTH) == pytest.approx(
        2 * (QUOTA_DAY_LENGTH / OTHER_CALLS_MIN_ELAPSED)
    )


def test_other_calls_never_negative():
    """Reads counted on a day the total missed (clock step) give no negative rate."""
    assert other_calls_ahead(10, 12, timedelta(hours=1), timedelta(hours=1)) == 0


@pytest.mark.parametrize("elapsed", CLOCKS)
def test_demand_at_base_vs_current_tick(elapsed):
    """The demand at base equals the projection at base and exceeds the one at
    a slower tick (economy) by W x T x (1/base - 1/tick)."""
    weight = read_weight(3, 4, M)
    used, reads = _scenario(weight, elapsed)
    time_left = QUOTA_DAY_LENGTH - elapsed
    slower = BASE * ECONOMY_INTERVAL_FACTOR
    at_base = forward_projection(used, reads, elapsed, time_left, weight, BASE)
    at_tick = forward_projection(used, reads, elapsed, time_left, weight, slower)
    assert at_base - at_tick == pytest.approx(
        weight * (time_left / BASE - time_left / slower)
    )


def test_forward_projection_frozen_has_no_reads_ahead():
    """No tick (frozen): only the calls used and the other calls ahead."""
    elapsed = timedelta(hours=22)
    time_left = QUOTA_DAY_LENGTH - elapsed
    got = forward_projection(490, 400, elapsed, time_left, read_weight(7, 0, M), None)
    assert got == pytest.approx(490 + other_calls_ahead(490, 400, elapsed, time_left))


def _demand_at_base(n_active: int, n_passive: int, elapsed: timedelta,
                    used: int, reads: int) -> float:
    weight = read_weight(n_active, n_passive, M)
    return forward_projection(
        used, reads, elapsed, QUOTA_DAY_LENGTH - elapsed, weight, BASE
    )


def test_auto_switch_fires_on_forward_demand():
    """A 3+4 day that turns 7+0 at 01:00 UTC switches at once; staying 3+4
    it never does (its demand at base, about 4 x 96 + other, is below)."""
    elapsed = timedelta(hours=1)
    used, reads = _scenario(read_weight(3, 4, M), elapsed)
    turned_on = _demand_at_base(7, 0, elapsed, used, reads)
    unchanged = _demand_at_base(3, 4, elapsed, used, reads)
    at = DAY_START + elapsed
    assert auto_in_day_switch(turned_on, QUOTA, at) is not None
    assert auto_in_day_switch(unchanged, QUOTA, at) is None


# --- linear projection (tiered veto input, unchanged) -----------------------

@pytest.mark.parametrize(
    "used, day_fraction",
    [(10, PROJECTION_MIN_DAY_FRACTION / 2), (250, 0.5), (480, 22 / 24), (0, 1.0)],
)
def test_linear_projection_unchanged(used, day_fraction):
    """Same values as the coordinator's former projected_daily_calls."""
    before = used if day_fraction < PROJECTION_MIN_DAY_FRACTION else round(used / day_fraction)
    assert linear_projection(used, day_fraction) == before


# --- item 7 (pure part): the tick Cool Down recovery restores --------------

def test_paced_tick_is_what_recovery_restores():
    """The coordinator restores the paced tick it last computed; that tick is
    paced_interval's value and never below base (tiered restores base)."""
    weight = read_weight(7, 0, M)
    tick = paced_interval(BASE, DAY_END - EVENING, weight, QUOTA, QUOTA // 2, 0)
    assert tick is not None and tick >= BASE


# --- Smart Energy Saving select: off option and 1.1 -> 1.2 migration ------

TRANSLATIONS_DIR = (
    Path(__file__).resolve().parent.parent
    / "custom_components" / "btlegrand_x8000" / "translations"
)


def test_off_is_an_option_and_default_stays_tiered():
    """The select offers off (the old switch turned off); the default for new
    installs is still tiered, today's behaviour."""
    assert ALGORITHM_OFF in POLLING_ALGORITHMS
    assert DEFAULT_POLLING_ALGORITHM == ALGORITHM_TIERED
    assert DEFAULT_POLLING_ALGORITHM in POLLING_ALGORITHMS


@pytest.mark.parametrize(
    ("legacy", "expected"),
    [(False, ALGORITHM_OFF), (True, ALGORITHM_TIERED)],
)
def test_migration_maps_switch_state(legacy, expected):
    """Switch off -> off, switch on -> tiered; the old key is dropped and the
    other options are kept."""
    migrated = migrated_polling_options(
        {LEGACY_CONF_SMART_POLLING: legacy, "update_interval": DEFAULT_UPDATE_INTERVAL}
    )
    assert migrated[CONF_POLLING_ALGORITHM] == expected
    assert LEGACY_CONF_SMART_POLLING not in migrated
    assert migrated["update_interval"] == DEFAULT_UPDATE_INTERVAL


def test_migration_missing_switch_key_is_tiered():
    """An install that never touched the switch had it on: tiered."""
    assert migrated_polling_options({}) == {CONF_POLLING_ALGORITHM: ALGORITHM_TIERED}


def test_migration_keeps_explicit_algorithm():
    """An algorithm already stored (re-run) is not overwritten."""
    migrated = migrated_polling_options(
        {LEGACY_CONF_SMART_POLLING: False, CONF_POLLING_ALGORITHM: ALGORITHM_PACED}
    )
    assert migrated == {CONF_POLLING_ALGORITHM: ALGORITHM_PACED}


@pytest.mark.parametrize(
    "language", sorted(p.stem for p in TRANSLATIONS_DIR.glob("*.json"))
)
def test_select_states_translated(language):
    """Parity: every option of the select has a state label in every language,
    and the old option label is gone."""
    data = json.loads((TRANSLATIONS_DIR / f"{language}.json").read_text())
    states = data["entity"]["select"][CONF_POLLING_ALGORITHM]["state"]
    assert set(states) == set(POLLING_ALGORITHMS)
    assert LEGACY_CONF_SMART_POLLING not in data["options"]["step"]["init"]["data"]
