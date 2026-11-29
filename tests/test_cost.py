from datetime import UTC, datetime
from itertools import pairwise

from hsveitur.statistics import (
    HourlyStat,
    RateSegment,
    baseline_from_stat,
    build_cost_stats,
    cost_at,
    effective_rate,
    has_gap,
    resumed_cost,
    stats_from_rows,
    with_rate,
)


def test_effective_rate_includes_vat_and_sums_parts():
    # Rates from real bills: grid 4.83 + 3.41 + 1.01, energy 7.92 (ex VAT)
    assert effective_rate(9.25, 7.92, True) == 21.2908
    assert effective_rate(9.25, 7.92, False) == 17.17


def test_effective_rate_one_part_or_none():
    assert effective_rate(None, 7.92, False) == 7.92
    assert effective_rate(9.25, None, False) == 9.25
    assert effective_rate(None, None, True) is None


def test_cost_single_segment():
    segs = [RateSegment(100.0, 20.0)]
    assert cost_at(100.0, segs) == 0.0
    assert cost_at(90.0, segs) == 0.0  # below the anchor: clipped
    assert cost_at(101.5, segs) == 30.0


def test_cost_rate_change_keeps_history():
    segs = with_rate([], 20.0, 100.0)
    segs = with_rate(segs, 25.0, 110.0)
    assert cost_at(110.0, segs) == 200.0
    assert cost_at(112.0, segs) == 250.0  # 10 kWh @ 20 + 2 kWh @ 25


def test_with_rate_unchanged_and_superseded():
    segs = with_rate([], 20.0, 100.0)
    assert with_rate(segs, 20.0, 150.0) is segs
    # changed twice before any new data: last segment is replaced, not stacked
    segs = with_rate(with_rate(segs, 25.0, 110.0), 30.0, 110.0)
    assert segs == [RateSegment(100.0, 20.0), RateSegment(110.0, 30.0)]


def test_cost_stats_idempotent_on_overlap():
    segs = [RateSegment(100.0, 10.0)]
    hours = [
        HourlyStat(datetime(2026, 11, 20, h, tzinfo=UTC), 100.0 + h, float(h))
        for h in (1, 2, 3)
    ]
    once = build_cost_stats(hours, segs)
    again = build_cost_stats(hours[1:], segs)
    assert [c.sum for c in once] == [10.0, 20.0, 30.0]
    assert again == once[1:]


def _hour(h: int, index: float) -> HourlyStat:
    return HourlyStat(datetime(2026, 11, 20, h, tzinfo=UTC), index, index - 100.0)


def test_gap_detection():
    assert not has_gap(None, 105.0)  # nothing priced yet
    assert not has_gap(105.0, 104.0)  # normal overlapping re-fetch
    assert not has_gap(105.0, 105.0)
    assert has_gap(105.0, 106.0)  # cost was off while energy moved on
    # The next backfill chunk starts right after the last priced hour: no gap.
    h1 = datetime(2026, 11, 20, 1, tzinfo=UTC)
    assert not has_gap(105.0, 106.0, h1, datetime(2026, 11, 20, 2, tzinfo=UTC))
    assert has_gap(105.0, 108.0, h1, datetime(2026, 11, 20, 4, tzinfo=UTC))


def test_cost_off_then_on_prices_each_gap_hour():
    # Priced at 10 ISK/kWh up to index 105 (hour 1), then cost tracking was off.
    # It is back on at 20 ISK/kWh; hours 2-3 come from the recorder, 4-5 are fetched.
    segs = with_rate([RateSegment(100.0, 10.0)], 20.0, 105.0)
    gap = [_hour(2, 106.0), _hour(3, 108.0)]
    fetched = [_hour(4, 109.0), _hour(5, 110.0)]
    sums = [c.sum for c in build_cost_stats(gap + fetched, segs)]
    assert sums == [70.0, 110.0, 130.0, 150.0]
    # Each hour costs its own kWh x 20, no lump in the first fetched hour.
    per_hour = [b - a for a, b in pairwise([50.0, *sums])]
    assert per_hour == [20.0, 40.0, 20.0, 20.0]


def test_stats_from_recorder_rows():
    start = datetime(2026, 11, 20, 2, tzinfo=UTC)
    rows = [
        {"start": start.timestamp(), "state": 106.0, "sum": 6.0},
        {"start": start.timestamp() + 3600, "state": None, "sum": None},
    ]
    assert stats_from_rows(rows) == [HourlyStat(start, 106.0, 6.0)]


def test_baseline_recovered_from_last_stat():
    # sum = round(index - baseline, 4), so the baseline comes back exactly.
    assert baseline_from_stat(50049.79, 1.39) == 50048.4


def test_resumed_cost_continues_on_top_and_keeps_history():
    last = datetime(2026, 11, 20, 2, tzinfo=UTC)
    state = resumed_cost(last, 500.0, 103.0, 20.0)
    segs = [RateSegment(*seg) for seg in state["segments"]]
    after = datetime.fromisoformat(state["floor"])
    hours = [_hour(h, 100.0 + h) for h in range(1, 6)]
    stats = build_cost_stats(hours, segs, state["offset"], after)
    # Hours 1-2 were priced before (unknown rates) and are not rewritten.
    assert [c.start.hour for c in stats] == [3, 4, 5]
    assert [c.sum for c in stats] == [500.0, 520.0, 540.0]
