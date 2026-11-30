"""Host tests of the pure polling decisions (analysis §11.6, items 2-5 and 7)
and of the 1.1 -> 1.2 Smart Energy Saving option migration.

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
    FROZEN_BUDGET_FRACTION,
    FROZEN_BUDGET_MIN,
    LEGACY_CONF_SMART_POLLING,
    PACED_DUE_TOLERANCE,
    PASSIVE_MODES,
    POLLING_ALGORITHMS,
    PROJECTION_MIN_DAY_FRACTION,
    QUOTA_DAY_LENGTH,
)
from btlegrand_x8000.polling import (
    auto_day_start,
    auto_in_day_switch,
    base_demand,
    frozen_threshold,
    is_due,
    is_passive_mode,
    known_c2c_calls,
    migrated_polling_options,
    paced_interval,
    read_weight,
)

BASE = timedelta(minutes=DEFAULT_UPDATE_INTERVAL)
QUOTA = DEFAULT_BTLG_DAILY_QUOTA
M = DEFAULT_PASSIVE_MULTIPLIER
DAY_START = datetime(2026, 1, 1, tzinfo=timezone.utc)
DAY_END = DAY_START + QUOTA_DAY_LENGTH
RETRY_PERIOD = timedelta(seconds=C2C_SLOW_RETRY)
# Scenario clock times of §11.6 item 2: the day start and 20:00 UTC.
EVENING = DAY_START + timedelta(hours=20)


def _expected_tick(weight: float, now: datetime, used: int, known: int = 0) -> timedelta:
    """The documented formula I = max(base, W x T / B) for the scenario."""
    budget = QUOTA - used - known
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
    """B <= 0 (used plus known C2C calls reach the quota) -> None = frozen."""
    known = known_c2c_calls(EVENING, 1, DAY_END, RETRY_PERIOD)
    used = QUOTA - known + used_over
    assert paced_interval(BASE, DAY_END - EVENING, 1, QUOTA, used, known) is None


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
    reason = auto_in_day_switch(THRESHOLD + 1, PROJECTION_MIN_DAY_FRACTION, QUOTA, EVENING)
    assert reason is not None
    assert reason.startswith(AUTO_REASON_SWITCHED_PACED)


def test_auto_in_day_stays_at_threshold():
    assert auto_in_day_switch(THRESHOLD, PROJECTION_MIN_DAY_FRACTION, QUOTA, EVENING) is None


def test_auto_in_day_not_before_min_day_fraction():
    early = PROJECTION_MIN_DAY_FRACTION / 2
    assert auto_in_day_switch(THRESHOLD * 2, early, QUOTA, DAY_START) is None


def test_auto_in_day_never_proposes_tiered():
    """Only tiered -> paced exists inside the day: a low projection gives no
    reason at all (paced goes back to tiered only at 00:00 UTC)."""
    assert auto_in_day_switch(0, 1, QUOTA, EVENING) is None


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
