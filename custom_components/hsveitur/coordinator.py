"""Coordinator: polls HS Veitur, imports statistics, tracks the latest reading."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    list_statistic_ids,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import AuthError, HsVeiturClient, HsVeiturError, Reading
from .const import (
    CHUNK_DELAY_SECONDS,
    CONF_BACKFILL_MONTHS,
    CONF_ENERGY_RATE,
    CONF_GRID_RATE,
    CONF_INCLUDE_VAT,
    CURRENCY,
    DEFAULT_BACKFILL_MONTHS,
    DOMAIN,
    MAX_CHUNK,
    STATISTICS_SOURCE,
    UPDATE_INTERVAL,
)
from .statistics import (
    READING_HOUR_OFFSET,
    STATE_VERSION,
    HourlyStat,
    RateSegment,
    baseline_from_stat,
    build_cost_stats,
    build_hourly_stats,
    cost_from_rows,
    effective_rate,
    fetch_start,
    has_gap,
    initial_baseline,
    migrate_state,
    resumed_cost,
    shift_cost,
    stale_dips,
    stat_hour,
    stats_from_rows,
    with_rate,
)

_LOGGER = logging.getLogger(__name__)

type HsVeiturConfigEntry = ConfigEntry[HsVeiturCoordinator]

ALIGNED_KEY = f"{DOMAIN}.aligned"
_EPOCH = datetime(2000, 1, 1, tzinfo=UTC)  # before any HS Veitur data
_DATA_ALIGNED = f"{DOMAIN}_aligned"


class _StateStore(Store[dict]):
    async def _async_migrate_func(
        self, old_major_version: int, old_minor_version: int, old_data: dict
    ) -> dict:
        return migrate_state(old_data, old_major_version)


class AlignedStatistics:
    """Statistic IDs known to be filed at the right hours (see READING_HOUR_OFFSET).

    Shared by all entries and kept when an entry is removed, so that a re-add can
    tell statistics this version wrote (continue them as they are) from ones that
    0.2.0 or earlier filed 2 h late (realign them).
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self._store = Store[dict](hass, 1, ALIGNED_KEY)
        self._ids: set[str] | None = None
        self._lock = asyncio.Lock()

    async def _load(self) -> set[str]:
        if self._ids is None:
            data = await self._store.async_load() or {}
            self._ids = set(data.get("ids", []))
        return self._ids

    async def ids(self) -> set[str]:
        async with self._lock:
            return set(await self._load())

    async def add(self, new: set[str]) -> None:
        async with self._lock:
            ids = await self._load()
            if new <= ids:
                return
            ids |= new
            await self._store.async_save({"ids": sorted(ids)})


def aligned_statistics(hass: HomeAssistant) -> AlignedStatistics:
    if _DATA_ALIGNED not in hass.data:
        hass.data[_DATA_ALIGNED] = AlignedStatistics(hass)
    return hass.data[_DATA_ALIGNED]


class HsVeiturCoordinator(DataUpdateCoordinator[dict[str, Reading]]):
    """data: meter_id -> latest reading."""

    config_entry: HsVeiturConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: HsVeiturConfigEntry, client: HsVeiturClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=UPDATE_INTERVAL,
        )
        self._client = client
        self._store = _StateStore(hass, STATE_VERSION, store_key(entry.entry_id))
        self._state: dict | None = None  # {"cursor": iso | None, "baselines": {}}
        # Energy statistic IDs still filed 2 h late, while a realign is in progress.
        self._realign: set[str] = set()

    async def _async_update_data(self) -> dict[str, Reading]:
        if self._state is None:
            stored = await self._store.async_load()
            self._state = stored or {"cursor": None, "baselines": {}}
            if stored is None or self._state.get("realign"):
                # A fresh Store (first setup or a re-add) may sit on top of
                # statistics that 0.2.0 or earlier filed 2 h late; so may a v1 one.
                self._realign = await self._unaligned_energy_ids()
                if self._realign:
                    self._state["realign"] = True
                else:
                    self._state.pop("realign", None)
        now = datetime.now(UTC).replace(tzinfo=None)
        months = self.config_entry.data.get(
            CONF_BACKFILL_MONTHS, DEFAULT_BACKFILL_MONTHS
        )
        start, full = fetch_start(self._state, now, months)
        if full:
            self._state["full_backfill_at"] = now.isoformat()
        if self._realign and (oldest := await self._oldest_stat_hour(self._realign)):
            start = min(start, oldest)

        latest: dict[str, Reading] = dict(self.data or {})
        first = True
        while start < now:
            if not first:
                await asyncio.sleep(CHUNK_DELAY_SECONDS)
            first = False
            end = min(start + MAX_CHUNK, now)
            try:
                readings = await self._client.get_readings(start, end)
            except AuthError as err:
                raise ConfigEntryAuthFailed from err
            except HsVeiturError as err:
                raise UpdateFailed(str(err)) from err
            await self._import(readings)
            for meter_id, meter_readings in _by_meter(readings).items():
                newest = max(meter_readings, key=lambda r: r.time)
                if meter_id not in latest or newest.time >= latest[meter_id].time:
                    latest[meter_id] = newest
            if readings:
                newest_time = max(r.time for r in readings)
                cursor = self._state["cursor"]
                if not cursor or newest_time > datetime.fromisoformat(cursor):
                    self._state["cursor"] = newest_time.isoformat()
            self._state["backfilled_to"] = end.isoformat()
            await self._store.async_save(self._state)
            start = end
        if self._state.pop("realign", None):  # kept until every chunk is through
            await self._store.async_save(self._state)
        self._realign = set()
        await aligned_statistics(self.hass).add(self._written_ids())
        if not self._state.get("repaired") and self._written_ids():
            await self._repair_dips()
        return latest

    async def _repair_dips(self) -> None:
        """Once per entry, flatten the rows a realign left behind (`stale_dips`).

        Runs after a realign, and on installs that 0.3.0 already realigned. Uses
        only the recorder, so running it again after an interruption is harmless.
        """
        assert self._state is not None
        recorder = get_instance(self.hass)
        # Reads and writes run on separate threads: wait for this poll's writes.
        await recorder.async_block_till_done()
        ids = self._written_ids()
        listed = await self._recorder_job(list_statistic_ids, ids)
        for meta in listed:
            statistic_id = meta["statistic_id"]
            found = await self._recorder_job(
                statistics_during_period,
                _EPOCH,
                None,
                {statistic_id},
                "hour",
                None,
                {"state", "sum"},
            )
            fixed = stale_dips(stats_from_rows(found.get(statistic_id, [])))
            if not fixed:
                continue
            meter_id = statistic_id.split("_", 1)[1]
            build = (
                _energy_metadata
                if statistic_id == _energy_id(meter_id)
                else _cost_metadata
            )
            async_add_external_statistics(
                self.hass,
                build(meter_id, meta.get("name") or f"HS Veitur {meter_id}"),
                [StatisticData(start=s.start, state=s.state, sum=s.sum) for s in fixed],
            )
        await recorder.async_block_till_done()
        self._state["repaired"] = True
        await self._store.async_save(self._state)

    def _written_ids(self) -> set[str]:
        """Statistics this entry writes, all at the right hours once realigned."""
        assert self._state is not None
        return {_energy_id(m) for m in self._state["baselines"]} | {
            _cost_id(m) for m in self._state.get("cost", {})
        }

    async def _unaligned_energy_ids(self) -> set[str]:
        """Energy statistics in the recorder that no version since 0.2.0 has marked."""
        listed = await self._recorder_job(list_statistic_ids, None, "sum")
        aligned = await aligned_statistics(self.hass).ids()
        return {
            m["statistic_id"]
            for m in listed
            if m["statistic_id"].startswith(f"{STATISTICS_SOURCE}:energy_")
            and m["statistic_id"] not in aligned
        }

    async def _realign_cost(self, meter_id: str) -> dict | None:
        """Move cost rows that 0.2.0 or earlier filed 2 h late; return the cost state.

        For a meter this entry has no cost state for (re-added): with a v1 Store, the
        kept rate segments re-price every re-imported hour instead. Call it before
        any energy write for the meter in this poll, so the energy row read here
        still matches the last cost row.
        """
        cost_id = _cost_id(meter_id)
        if cost_id in await aligned_statistics(self.hass).ids():
            return None
        listed = await self._recorder_job(list_statistic_ids, {cost_id})
        if not listed:
            return None
        rows = await self._recorder_job(
            statistics_during_period, _EPOCH, None, {cost_id}, "hour", None, {"sum"}
        )
        old = cost_from_rows(rows.get(cost_id, []))
        if not old:
            return None
        last = old[-1]
        energy = stats_from_rows(
            await self._energy_rows(meter_id, _EPOCH, last.start + timedelta(hours=1))
        )
        if not energy:
            return None  # can't place the resume point; leave the rows as they are
        assert self._state is not None
        cost = resumed_cost(
            last.start - READING_HOUR_OFFSET, last.sum, energy[-1].state, self._rate()
        )
        # Save first: if HA stops before the write lands, the rows stay 2 h late,
        # which is better than moving them twice.
        self._state.setdefault("cost", {})[meter_id] = cost
        await self._store.async_save(self._state)
        async_add_external_statistics(
            self.hass,
            _cost_metadata(
                meter_id, listed[0].get("name") or f"HS Veitur {meter_id} cost"
            ),
            [
                StatisticData(start=c.start, state=c.sum, sum=c.sum)
                for c in shift_cost(old)
            ],
        )
        return cost

    async def _oldest_stat_hour(self, ids: set[str]) -> datetime | None:
        """Oldest hour of `ids`, as naive API time (for re-aligning history)."""
        # Find the oldest month cheaply, then the exact hour within it.
        months = await self._recorder_job(
            statistics_during_period,
            _EPOCH,
            None,
            ids,
            "month",
            None,
            {"state"},
        )
        starts = [r[0]["start"] for r in months.values() if r]
        if not starts:
            return None
        month = datetime.fromtimestamp(min(starts), UTC)
        hours = await self._recorder_job(
            statistics_during_period,
            month,
            month + timedelta(days=32),
            ids,
            "hour",
            None,
            {"state"},
        )
        first = min((r[0]["start"] for r in hours.values() if r), default=min(starts))
        return datetime.fromtimestamp(first, UTC).replace(tzinfo=None)

    async def _recorder_job[T](self, func: Callable[..., T], *args: Any) -> T:
        """Run a recorder query in the recorder's executor."""
        return await get_instance(self.hass).async_add_executor_job(
            func, self.hass, *args
        )

    async def _last_row(self, statistic_id: str) -> dict | None:
        rows = await self._recorder_job(
            get_last_statistics, 1, statistic_id, True, {"state", "sum"}
        )
        found = rows.get(statistic_id)
        return found[0] if found else None

    async def _energy_rows(
        self, meter_id: str, start: datetime, end: datetime
    ) -> list[dict]:
        statistic_id = _energy_id(meter_id)
        rows = await self._recorder_job(
            statistics_during_period,
            start,
            end,
            {statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        return rows.get(statistic_id, [])

    async def _import(self, readings: list[Reading]) -> None:
        assert self._state is not None
        for meter_id, meter_readings in _by_meter(readings).items():
            automatic = sorted(
                (r for r in meter_readings if r.is_automatic), key=lambda r: r.time
            )
            if not automatic:
                continue
            baseline = self._state["baselines"].get(meter_id)
            fresh = baseline is None
            if baseline is None:
                # A re-added entry has a fresh Store: continue the existing statistic.
                last = await self._last_row(_energy_id(meter_id))
                if (
                    last
                    and last.get("state") is not None
                    and last.get("sum") is not None
                ):
                    baseline = baseline_from_stat(last["state"], last["sum"])
                else:
                    baseline = initial_baseline(automatic[0])
                self._state["baselines"][meter_id] = baseline
            stats = build_hourly_stats(automatic, baseline)
            name = automatic[0].delivery_point_name or meter_id
            # Both read the recorder before this import's energy write: the recorder
            # runs writes and reads in separate threads, in no fixed order.
            costs = self._state.setdefault("cost", {})
            if meter_id not in costs and _energy_id(meter_id) in self._realign:
                await self._realign_cost(meter_id)
            if (
                fresh
                and meter_id not in costs
                and (resumed := await self._resume_cost(meter_id, automatic, stats))
            ):
                costs[meter_id] = resumed
            async_add_external_statistics(
                self.hass,
                _energy_metadata(meter_id, f"HS Veitur {name}"),
                [StatisticData(start=s.start, state=s.state, sum=s.sum) for s in stats],
            )
            await self._import_cost(meter_id, name, automatic, stats)

    def _rate(self) -> float | None:
        opts = self.config_entry.options
        return effective_rate(
            opts.get(CONF_GRID_RATE),
            opts.get(CONF_ENERGY_RATE),
            opts.get(CONF_INCLUDE_VAT, True),
        )

    async def _gap_stats(
        self, meter_id: str, last_hour: datetime | None, before: datetime
    ) -> list[HourlyStat]:
        """Energy hours after the last priced hour and before `before`, from the recorder."""
        if last_hour is None:  # state from before last_hour was tracked
            last = await self._last_row(_cost_id(meter_id))
            if last is None:
                return []
            last_hour = datetime.fromtimestamp(last["start"], UTC)
        after = last_hour + timedelta(hours=1)
        if after >= before:
            return []
        return stats_from_rows(await self._energy_rows(meter_id, after, before))

    async def _resume_cost(
        self,
        meter_id: str,
        automatic: list[Reading],
        stats: list[HourlyStat],
    ) -> dict | None:
        """Cost state that continues an existing cost statistic (Store lost on re-add).

        The old rate segments are gone, so earlier hours stay as they are and
        everything after the last cost row is priced at the current rate.
        """
        last = await self._last_row(_cost_id(meter_id))
        if last is None or last.get("sum") is None:
            return None
        start = datetime.fromtimestamp(last["start"], UTC)
        energy = stats_from_rows(
            await self._energy_rows(meter_id, start, start + timedelta(hours=1))
        )
        if energy:
            index = energy[0].state
        else:  # no energy row for that hour: price from the first new reading on
            later = [r for r in automatic if stat_hour(r.time) > start]
            index = initial_baseline(later[0]) if later else stats[-1].state
        return resumed_cost(start, last["sum"], index, self._rate())

    async def _import_cost(
        self,
        meter_id: str,
        name: str,
        automatic: list[Reading],
        stats: list[HourlyStat],
    ) -> None:
        """Import a cumulative ISK statistic priced from the user's own rates."""
        assert self._state is not None
        rate = self._rate()
        if rate is None:
            return
        cost = self._state.setdefault("cost", {}).setdefault(
            meter_id, {"segments": [], "last_index": None}
        )
        segments = [RateSegment(*seg) for seg in cost["segments"]]
        # A new rate applies from the newest index already priced onwards.
        at_index = cost["last_index"]
        last_hour = (
            datetime.fromisoformat(cost["last_hour"]) if cost.get("last_hour") else None
        )
        to_price = stats
        if has_gap(at_index, stats[0].state, last_hour, stats[0].start):
            # Cost was off while energy kept importing: price the hours in between
            # too (at the current rate), so they don't all land in one hour.
            to_price = (
                await self._gap_stats(meter_id, last_hour, stats[0].start) + stats
            )
        if at_index is None:
            at_index = initial_baseline(automatic[0])
        segments = with_rate(segments, rate, at_index)
        cost["segments"] = [[seg.from_index, seg.rate] for seg in segments]
        cost["last_index"] = max(at_index, stats[-1].state)
        newest = to_price[-1].start
        cost["last_hour"] = max(newest, last_hour or newest).isoformat()
        async_add_external_statistics(
            self.hass,
            _cost_metadata(meter_id, f"HS Veitur {name} cost"),
            [
                StatisticData(start=c.start, state=c.sum, sum=c.sum)
                for c in build_cost_stats(
                    to_price,
                    segments,
                    cost.get("offset", 0.0),
                    datetime.fromisoformat(cost["floor"])
                    if cost.get("floor")
                    else None,
                )
            ],
        )


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.{entry_id}"


def _energy_id(meter_id: str) -> str:
    return f"{STATISTICS_SOURCE}:energy_{meter_id}"


def _cost_id(meter_id: str) -> str:
    return f"{STATISTICS_SOURCE}:cost_{meter_id}"


def _energy_metadata(meter_id: str, name: str) -> StatisticMetaData:
    return StatisticMetaData(
        has_sum=True,
        mean_type=StatisticMeanType.NONE,
        name=name,
        source=STATISTICS_SOURCE,
        statistic_id=_energy_id(meter_id),
        unit_class="energy",
        unit_of_measurement="kWh",
    )


def _cost_metadata(meter_id: str, name: str) -> StatisticMetaData:
    return StatisticMetaData(
        has_sum=True,
        mean_type=StatisticMeanType.NONE,
        name=name,
        source=STATISTICS_SOURCE,
        statistic_id=_cost_id(meter_id),
        unit_class=None,
        unit_of_measurement=CURRENCY,
    )


def _by_meter(readings: list[Reading]) -> dict[str, list[Reading]]:
    grouped: dict[str, list[Reading]] = defaultdict(list)
    for reading in readings:
        grouped[reading.meter_id].append(reading)
    return grouped
