"""Turn readings into hourly external statistics. Pure logic is HA-free."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .api import Reading
from .const import FULL_BACKFILL_RETRY, OVERLAP, VAT_RATE

# A row dated T holds the meter index at the end of the hour starting T - 2 h.
# Found by comparing the hourly kWh against an EV charger's own power readings in
# Home Assistant: on 2026-11-26 and 2026-07-07 the charger ran from 17:00 UTC, but
# the extra kWh showed up on the rows dated 19:00 onwards. The lag was the same in
# winter and summer, so it is a fixed offset, not a daylight-saving effect.
READING_HOUR_OFFSET = timedelta(hours=2)

# Store layout version. 2: statistics shifted by READING_HOUR_OFFSET.
STATE_VERSION = 2


def stat_hour(time: datetime) -> datetime:
    """Start (tz-aware UTC) of the statistics hour that a reading dated `time` closes."""
    hour = time.replace(minute=0, second=0, microsecond=0, tzinfo=UTC)
    return hour - READING_HOUR_OFFSET


def fetch_start(
    state: dict[str, Any], now: datetime, months: int
) -> tuple[datetime, bool]:
    """Where the next poll starts fetching (naive API time), and whether that is
    the full history window.

    Never returns `now` or later, so a poll always asks for at least OVERLAP, even
    when the user chose 0 months of history.
    """
    if state.get("cursor"):
        return datetime.fromisoformat(state["cursor"]) - OVERLAP, False
    # No readings yet. An empty answer may be temporary, so re-ask for the whole
    # history, but at most once per FULL_BACKFILL_RETRY: in between, resume after
    # the last chunk that came back (or that an interrupted backfill reached).
    tried = state.get("full_backfill_at")
    if (
        state.get("backfilled_to")
        and tried
        and now - datetime.fromisoformat(tried) < FULL_BACKFILL_RETRY
    ):
        return datetime.fromisoformat(state["backfilled_to"]) - OVERLAP, False
    return now - max(timedelta(days=30 * months), OVERLAP), True


def migrate_state(data: dict[str, Any], old_version: int) -> dict[str, Any]:
    """Upgrade a saved coordinator state to STATE_VERSION.

    v1 -> v2: every hour was filed 2 h late. Forget how far we fetched (but keep the
    baselines and cost segments) so the next poll re-imports the whole history at
    the right hours. `realign` asks it to start at the oldest imported hour.
    """
    data = dict(data)
    if old_version < 2:
        data["cursor"] = None
        data.pop("backfilled_to", None)
        data["realign"] = True
    return data


@dataclass(frozen=True)
class HourlyStat:
    start: datetime  # tz-aware UTC, top of the hour
    state: float  # meter index (kWh)
    sum: float  # kWh since the baseline


def initial_baseline(first: Reading) -> float:
    """Baseline such that the first reading's own delta is counted."""
    return round(first.index_value - first.delta_value, 4)


def build_hourly_stats(
    readings: list[Reading], baseline: float, automatic_only: bool = True
) -> list[HourlyStat]:
    """One stat per hour, from the last reading in that hour.

    Based on the cumulative index, so irregular or missing rows are harmless
    and re-importing overlapping ranges is idempotent.
    """
    by_hour: dict[datetime, Reading] = {}
    for reading in sorted(readings, key=lambda r: r.time):
        if automatic_only and not reading.is_automatic:
            continue
        by_hour[stat_hour(reading.time)] = reading
    return [
        HourlyStat(
            start=hour,
            state=r.index_value,
            sum=round(r.index_value - baseline, 4),
        )
        for hour, r in sorted(by_hour.items())
    ]


def stale_dips(rows: list[HourlyStat]) -> list[HourlyStat]:
    """Corrections for old rows that re-aligning the history left behind.

    Moving every reading READING_HOUR_OFFSET earlier leaves an old row in place
    wherever no new row lands on its hour: next to a gap in the readings, and after
    the newest one. Such a row holds either the right total already, or a lower one
    than the row before it, which shows as a negative hour followed by the same
    amount again. Give those the previous row's values.

    Only a drop that the next row recovers from counts, so a real one (a reset or
    replaced meter) is left alone. `rows` must be in time order.
    """
    return [
        HourlyStat(row.start, before.state, before.sum)
        for before, row, after in zip(rows, rows[1:], rows[2:], strict=False)
        if row.sum < before.sum - 1e-6 and after.sum >= before.sum - 1e-6
    ]


@dataclass(frozen=True)
class RateSegment:
    """From this meter index (kWh) onwards, each kWh costs `rate` (ISK, final)."""

    from_index: float
    rate: float


@dataclass(frozen=True)
class CostStat:
    start: datetime  # tz-aware UTC, top of the hour
    sum: float  # ISK since the first segment started


def effective_rate(
    grid_rate: float | None, energy_rate: float | None, include_vat: bool
) -> float | None:
    """Final ISK/kWh, or None when no rate is configured (cost tracking off)."""
    if grid_rate is None and energy_rate is None:
        return None
    rate = (grid_rate or 0.0) + (energy_rate or 0.0)
    return round(rate * (1 + VAT_RATE) if include_vat else rate, 6)


def with_rate(
    segments: list[RateSegment], rate: float, at_index: float
) -> list[RateSegment]:
    """Return segments with `rate` in force from `at_index` onwards.

    Rates are tied to the cumulative meter index rather than to time, so cost is
    a pure function of the index: overlapping re-imports are idempotent and a
    rate change never rewrites hours that were already priced.
    """
    if segments and segments[-1].rate == rate:
        return segments
    if segments and at_index <= segments[-1].from_index:
        return [*segments[:-1], RateSegment(segments[-1].from_index, rate)]
    return [*segments, RateSegment(at_index, rate)]


def cost_at(index: float, segments: list[RateSegment]) -> float:
    """Cumulative cost (ISK) at a meter index."""
    total = 0.0
    for i, seg in enumerate(segments):
        end = segments[i + 1].from_index if i + 1 < len(segments) else index
        kwh = min(index, end) - seg.from_index
        if kwh > 0:
            total += kwh * seg.rate
    return round(total, 4)


def build_cost_stats(
    stats: list[HourlyStat],
    segments: list[RateSegment],
    offset: float = 0.0,
    after: datetime | None = None,
) -> list[CostStat]:
    """Cost stats for `stats`. `offset` is added to every sum, and hours at or
    before `after` are dropped, so an earlier, already priced history is never
    overwritten (see `resumed_cost`)."""
    return [
        CostStat(start=s.start, sum=round(offset + cost_at(s.state, segments), 4))
        for s in stats
        if after is None or s.start > after
    ]


def shift_cost(rows: list[CostStat]) -> list[CostStat]:
    """Move a cost statistic that 0.2.0 or earlier filed 2 h late to the right hours.

    Energy is realigned by fetching it again, but cost can't be: after a re-add the
    rates it was priced at are gone. Each hour's cost is tied to the same reading as
    its energy, though, so moving every row READING_HOUR_OFFSET earlier lines it up
    with the realigned energy. The old rows for the newest hours are left over;
    they get the newest sum (no cost) until new hours are priced over them.
    """
    if not rows:
        return []
    rows = sorted(rows, key=lambda c: c.start)
    last = rows[-1].start - READING_HOUR_OFFSET
    return [CostStat(c.start - READING_HOUR_OFFSET, c.sum) for c in rows] + [
        CostStat(c.start, rows[-1].sum) for c in rows if c.start > last
    ]


def has_gap(
    last_index: float | None,
    first_index: float,
    last_hour: datetime | None = None,
    first_hour: datetime | None = None,
) -> bool:
    """True when fetched data starts above the newest index already priced.

    That happens when cost tracking was off for a while (energy kept importing,
    cost did not) or when cost resumes after a re-add. The hours in between have
    no cost rows yet and must be priced too, or they land in one hour. When the
    fetched hours directly follow the last priced hour (the next backfill chunk),
    there is nothing in between.
    """
    if last_index is None or first_index <= last_index + 1e-6:
        return False
    if last_hour is not None and first_hour is not None:
        return first_hour > last_hour + timedelta(hours=1)
    return True


def stats_from_rows(rows: list[dict[str, Any]]) -> list[HourlyStat]:
    """Recorder statistics rows ({"start": epoch s, "state", "sum"}) -> HourlyStat."""
    return [
        HourlyStat(
            start=datetime.fromtimestamp(row["start"], UTC),
            state=row["state"],
            sum=row["sum"],
        )
        for row in rows
        if row.get("state") is not None and row.get("sum") is not None
    ]


def cost_from_rows(rows: list[dict[str, Any]]) -> list[CostStat]:
    """Recorder statistics rows ({"start": epoch s, "sum"}) -> CostStat."""
    return [
        CostStat(start=datetime.fromtimestamp(row["start"], UTC), sum=row["sum"])
        for row in rows
        if row.get("sum") is not None
    ]


def baseline_from_stat(state: float, total: float) -> float:
    """Recover the energy baseline from an imported row (sum = index - baseline)."""
    return round(state - total, 4)


def resumed_cost(
    last_start: datetime, last_sum: float, index: float, rate: float | None
) -> dict[str, Any]:
    """Cost state that continues an existing cost statistic whose rates are lost.

    The old segments can't be recovered, so keep the hours up to `last_start` as they
    are (`floor`) and price everything above `index` (the meter index at that hour)
    at `rate`, on top of `last_sum`. With cost tracking off (`rate` None), the first
    rate set later applies from `index`.
    """
    return {
        "segments": [[index, rate]] if rate is not None else [],
        "last_index": index,
        "offset": last_sum,
        "floor": last_start.isoformat(),
        "last_hour": last_start.isoformat(),
    }
