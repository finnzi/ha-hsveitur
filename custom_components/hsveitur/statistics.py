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
    if time.tzinfo is not None:
        time = time.astimezone(UTC)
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
    latest_allowed = now - OVERLAP
    if state.get("cursor"):
        return min(datetime.fromisoformat(state["cursor"]) - OVERLAP, latest_allowed), False
    # No readings yet. An empty answer may be temporary, so re-ask for the whole
    # history, backing off exponentially after repeated empty full backfills: in
    # between, resume after the last chunk that came back (or that an interrupted
    # backfill reached).
    tried = state.get("full_backfill_at")
    empty_retries = max(0, int(state.get("empty_full_backfills", 0)))
    retry_interval = FULL_BACKFILL_RETRY * (2 ** min(empty_retries, 4))
    if state.get("backfilled_to") and tried:
        elapsed = now - datetime.fromisoformat(tried)
        if timedelta(0) <= elapsed < retry_interval:
            return (
                min(
                    datetime.fromisoformat(state["backfilled_to"]) - OVERLAP,
                    latest_allowed,
                ),
                False,
            )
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


@dataclass(frozen=True)
class MeterEpoch:
    """Cumulative offset and baseline active from `from_hour` onwards after a reset."""

    from_hour: datetime  # tz-aware UTC
    baseline: float
    offset: float


def initial_baseline(first: Reading) -> float:
    """Baseline such that the first reading's own delta is counted."""
    return round(first.index_value - first.delta_value, 4)


def _epoch_for_hour(
    hour: datetime, baseline: float, epochs: list[MeterEpoch]
) -> tuple[float, float]:
    """Return (baseline, offset) active at `hour`."""
    active_baseline = baseline
    active_offset = 0.0
    for ep in epochs:
        if ep.from_hour <= hour:
            active_baseline = ep.baseline
            active_offset = ep.offset
        else:
            break
    return active_baseline, active_offset


def build_hourly_stats(
    readings: list[Reading],
    baseline: float,
    automatic_only: bool = True,
    epochs: list[MeterEpoch] | None = None,
) -> list[HourlyStat]:
    """One stat per hour, from the last reading in that hour.

    Based on the cumulative index, so irregular or missing rows are harmless
    and re-importing overlapping ranges is idempotent.
    """
    by_hour: dict[datetime, Reading] = {}
    for reading in sorted(readings, key=lambda r: (r.time, r.index_value)):
        if automatic_only and not reading.is_automatic:
            continue
        by_hour[stat_hour(reading.time)] = reading
    sorted_epochs = sorted(epochs or [], key=lambda e: e.from_hour)
    stats: list[HourlyStat] = []
    for hour, r in sorted(by_hour.items()):
        active_baseline, active_offset = _epoch_for_hour(
            hour, baseline, sorted_epochs
        )
        stats.append(
            HourlyStat(
                start=hour,
                state=r.index_value,
                sum=round(active_offset + (r.index_value - active_baseline), 4),
            )
        )
    return stats


def detect_meter_reset(
    prev_hour: datetime | None,
    prev_index: float | None,
    prev_sum: float | None,
    readings: list[Reading],
    baseline: float,
    epochs: list[MeterEpoch] | None = None,
) -> list[MeterEpoch]:
    """Detect sustained meter resets/rollovers in `readings`.

    Returns any newly detected MeterEpoch objects in chronological order.
    """
    by_hour: dict[datetime, Reading] = {}
    for r in sorted(readings, key=lambda r: (r.time, r.index_value)):
        if r.is_automatic:
            by_hour[stat_hour(r.time)] = r
    items = sorted(by_hour.items())
    if not items:
        return []

    sorted_epochs = sorted(epochs or [], key=lambda e: e.from_hour)
    last_epoch_hour = sorted_epochs[-1].from_hour if sorted_epochs else None

    if prev_hour is not None and prev_index is not None and items[0][0] > prev_hour:
        cur_hour = prev_hour
        cur_index = prev_index
        cur_baseline, cur_offset = _epoch_for_hour(prev_hour, baseline, sorted_epochs)
        cur_sum = (
            prev_sum
            if prev_sum is not None
            else round(cur_offset + (cur_index - cur_baseline), 4)
        )
        start_idx = 0
    else:
        cur_hour, first_r = items[0]
        cur_index = first_r.index_value
        cur_baseline, cur_offset = _epoch_for_hour(cur_hour, baseline, sorted_epochs)
        cur_sum = round(cur_offset + (cur_index - cur_baseline), 4)
        start_idx = 1

    new_epochs: list[MeterEpoch] = []
    for idx in range(start_idx, len(items)):
        hour, r = items[idx]
        hour_baseline, hour_offset = _epoch_for_hour(hour, baseline, sorted_epochs)
        if (last_epoch_hour is not None and hour <= last_epoch_hour) or (
            hour_baseline,
            hour_offset,
        ) != (cur_baseline, cur_offset):
            cur_baseline, cur_offset = hour_baseline, hour_offset
            cur_hour = hour
            cur_index = r.index_value
            cur_sum = round(cur_offset + (cur_index - cur_baseline), 4)
            continue
        if r.index_value < cur_index - 1e-6:
            later = items[idx + 1 :]
            confirmed = (
                bool(later)
                and later[0][1].index_value < cur_index - 1e-6
                and later[0][1].index_value >= r.index_value - 1e-6
            ) or (
                not later
                and cur_index > 0
                and r.index_value < 0.1 * cur_index
                and r.delta_value >= 0
            )
            if not confirmed:
                continue
            new_ep = MeterEpoch(
                from_hour=hour,
                baseline=initial_baseline(r),
                offset=cur_sum,
            )
            new_epochs.append(new_ep)
            sorted_epochs.append(new_ep)
            cur_baseline = new_ep.baseline
            cur_offset = new_ep.offset
            cur_hour = hour
            cur_index = r.index_value
            cur_sum = round(cur_offset + (cur_index - cur_baseline), 4)
            continue
        cur_hour = hour
        cur_index = r.index_value
        cur_sum = round(cur_offset + (cur_index - cur_baseline), 4)
    return new_epochs


def stale_dips(
    rows: list[HourlyStat], fix_trailing: bool = False
) -> list[HourlyStat]:
    """Corrections for old rows that re-aligning the history left behind.

    Moving every reading READING_HOUR_OFFSET earlier leaves an old row in place
    wherever no new row lands on its hour: next to a gap in the readings, and after
    the newest one. Such a row holds either the right total already, or a lower one
    than the row before it, which shows as a negative hour followed by the same
    amount again. Give those the previous row's values.

    Drops that later recover (including multi-row dips) are repaired. Trailing drops
    are repaired only when `fix_trailing=True` (immediately after a realign), so real
    resets at the tail are otherwise left alone. `rows` must be in time order.
    """
    if not rows:
        return []
    fixes: list[HourlyStat] = []
    peak_state = rows[0].state
    peak_sum = rows[0].sum
    dipped: list[HourlyStat] = []
    for row in rows[1:]:
        if row.sum < peak_sum - 1e-6:
            dipped.append(row)
        else:
            if dipped:
                fixes.extend(
                    HourlyStat(d.start, peak_state, peak_sum) for d in dipped
                )
                dipped.clear()
            peak_state = row.state
            peak_sum = row.sum
    if fix_trailing and dipped:
        fixes.extend(HourlyStat(d.start, peak_state, peak_sum) for d in dipped)
    return fixes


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
        if len(segments) >= 2 and segments[-2].rate == rate:
            return segments[:-1]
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


def rebase_cost_for_reset(
    cost_state: dict[str, Any],
    prev_hour: datetime,
    prev_index: float,
    new_baseline: float,
    rate: float | None,
) -> dict[str, Any]:
    """Re-anchor cost state after a meter reset so cumulative ISK keeps rising."""
    segments = [RateSegment(*seg) for seg in cost_state.get("segments", [])]
    new_offset = round(
        cost_state.get("offset", 0.0) + cost_at(prev_index, segments), 4
    )
    return {
        "segments": [[new_baseline, rate]] if rate is not None else [],
        "last_index": new_baseline,
        "offset": new_offset,
        "floor": prev_hour.isoformat(),
        "last_hour": prev_hour.isoformat(),
    }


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
    with the realigned energy. Any old row whose hour isn't overwritten by a shifted
    row (at internal gaps as well as at the tail) gets the latest shifted sum before
    it so no negative cost dip remains.
    """
    if not rows:
        return []
    rows = sorted(rows, key=lambda c: c.start)
    shifted = [CostStat(c.start - READING_HOUR_OFFSET, c.sum) for c in rows]
    shifted_starts = {c.start for c in shifted}
    flattened: list[CostStat] = []
    idx = 0
    for old in rows:
        if old.start in shifted_starts:
            continue
        while idx + 1 < len(shifted) and shifted[idx + 1].start < old.start:
            idx += 1
        flattened.append(CostStat(old.start, shifted[idx].sum))
    return sorted(shifted + flattened, key=lambda c: c.start)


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
