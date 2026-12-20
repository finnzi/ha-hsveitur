from datetime import UTC, datetime
from itertools import pairwise

from hsveitur.statistics import (
    CostStat,
    HourlyStat,
    RateSegment,
    baseline_from_stat,
    build_cost_stats,
    cost_at,
    cost_from_rows,
    effective_rate,
    has_gap,
    rebase_cost_for_reset,
    resumed_cost,
    shift_cost,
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
    assert effective_rate(0.0, None, False) == 0.0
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
    # reverting back to previous rate at the same anchor collapses the segment
    assert with_rate(segs, 20.0, 110.0) == [RateSegment(100.0, 20.0)]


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


def test_shift_cost_moves_rows_two_hours_earlier_and_flattens_the_rest():
    def at(h: int) -> datetime:
        return datetime(2026, 11, 20, 10 + h, tzinfo=UTC)

    old = [CostStat(at(h), 10.0 * (1 + h)) for h in range(4)]
    shifted = sorted(shift_cost(old), key=lambda c: c.start)
    # Row h moves to h - 2; the old rows at hours 2 and 3 are left over and get
    # the newest sum, so they show no cost until new hours are priced over them.
    assert shifted == [CostStat(at(h - 2), 10.0 * (1 + h)) for h in range(4)] + [
        CostStat(at(2), 40.0),
        CostStat(at(3), 40.0),
    ]
    assert shift_cost([]) == []


def test_shift_cost_flattens_internal_gaps():
    def at(h: int) -> datetime:
        return datetime(2026, 11, 20, h, tzinfo=UTC)

    # Gap at hours 13-14: shifting by -2h leaves old rows at 11, 12, 15, 16.
    old = [
        CostStat(at(10), 100.0),
        CostStat(at(11), 110.0),
        CostStat(at(12), 120.0),
        CostStat(at(15), 150.0),
        CostStat(at(16), 160.0),
    ]
    shifted = shift_cost(old)
    sums = [c.sum for c in shifted]
    assert sums == sorted(sums)  # monotonically non-decreasing: zero dips!
    assert CostStat(at(11), 120.0) in shifted
    assert CostStat(at(12), 120.0) in shifted
    assert CostStat(at(15), 160.0) in shifted
    assert CostStat(at(16), 160.0) in shifted


def test_rebase_cost_for_reset_preserves_accumulated_cost():
    prev_hour = datetime(2026, 11, 20, 11, tzinfo=UTC)
    old_cost = {"segments": [[100.0, 10.0]], "offset": 50.0}
    rebased = rebase_cost_for_reset(old_cost, prev_hour, 120.0, 0.0, 20.0)
    assert rebased["offset"] == 250.0  # 50 + (120 - 100) * 10
    assert rebased["floor"] == prev_hour.isoformat()
    assert rebased["segments"] == [[0.0, 20.0]]
    assert cost_at(2.0, [RateSegment(*s) for s in rebased["segments"]]) + rebased["offset"] == 290.0


def test_cost_from_recorder_rows_and_resume_with_cost_off():
    start = datetime(2026, 11, 20, 10, tzinfo=UTC)
    rows = [{"start": start.timestamp(), "sum": 5.0}, {"start": 0, "sum": None}]
    assert cost_from_rows(rows) == [CostStat(start, 5.0)]
    # With cost off there is no rate yet; the first rate set later applies from `index`.
    resumed = resumed_cost(start, 5.0, 1000.0, None)
    assert resumed["segments"] == []
    assert resumed["last_index"] == 1000.0
