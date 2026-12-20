"""Client for the HS Veitur UsageData API. No Home Assistant imports."""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import aiohttp

from .const import (
    API_TIMEOUT_SECONDS,
    API_URL,
    CHUNK_DELAY_SECONDS,
    MAX_PAGES,
    PAGE_SIZE,
)

DATE_FORMAT = "%Y-%m-%dT%H:%M:%S"
ROW_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
AUTOMATIC_SOURCE = "Sjálfvirkar mælingar"

_LOGGER = logging.getLogger(__name__)


class HsVeiturError(Exception):
    """Base error."""


class AuthError(HsVeiturError):
    """Credentials rejected (the API answers HTTP 400 almost instantly)."""


class ApiError(HsVeiturError):
    """Any other API failure, including timeouts."""


@dataclass(frozen=True)
class Reading:
    """One usage row."""

    time: datetime  # naive; Iceland is UTC all year, so treated as UTC
    meter_id: str
    delivery_point_id: str
    delivery_point_name: str
    delta_value: float
    index_value: float
    data_source: str

    @property
    def is_automatic(self) -> bool:
        return self.data_source == AUTOMATIC_SOURCE


def parse_response(payload: Any) -> tuple[int, int, list[Reading]]:
    """Return (total_rows, rows_on_page, readings). Accepts the real and the documented shape.

    A response of the wrong shape raises ApiError. A single malformed row is skipped:
    statistics come from the cumulative index, so a missing row loses nothing.
    """
    if not isinstance(payload, dict):
        raise ApiError("Unexpected response from HS Veitur")
    if payload.get("success") is False:
        raise ApiError("HS Veitur returned an unsuccessful response")
    if "values" in payload:
        if not isinstance(payload["values"], dict):
            raise ApiError("Unexpected response from HS Veitur")
        values = payload["values"]
    else:
        values = payload
    info = values.get("Info")
    if "Info" in values and info is not None and not isinstance(info, dict):
        raise ApiError("Unexpected response from HS Veitur")
    if "UsageData" not in values:
        raise ApiError("Unexpected response from HS Veitur")
    raw_rows = values["UsageData"]
    if raw_rows is None:
        rows: list[Any] = []
    elif isinstance(raw_rows, list):
        rows = raw_rows
    else:
        raise ApiError("Unexpected response from HS Veitur")
    readings = []
    skipped = 0
    for row in rows:
        if not isinstance(row, dict):
            skipped += 1
            continue
        if row.get("type_data") != "Rafmagn" or row.get("type") != "A+":
            continue
        raw_index = row.get("index_value")
        if raw_index is None:
            continue
        raw_meter = row.get("meter_id")
        if raw_meter is None or not str(raw_meter).strip():
            skipped += 1
            continue
        raw_delta = row.get("delta_value")
        if isinstance(raw_index, bool) or isinstance(raw_delta, bool):
            skipped += 1
            continue
        try:
            index_value = float(raw_index)
            delta_value = float(0 if raw_delta is None else raw_delta)
            if not (math.isfinite(index_value) and math.isfinite(delta_value)):
                raise ValueError("Non-finite float")
            reading = Reading(
                time=datetime.strptime(row["date"], ROW_DATE_FORMAT),
                meter_id=str(raw_meter).strip(),
                delivery_point_id=str(row.get("delivery_point_id") or ""),
                delivery_point_name=str(row.get("delivery_point_name") or "").strip(
                    ", "
                ),
                delta_value=delta_value,
                index_value=index_value,
                data_source=str(row.get("data_source") or ""),
            )
        except (KeyError, TypeError, ValueError):
            skipped += 1
            continue
        readings.append(reading)
    if skipped:
        # Count only: rows contain the customer ID.
        _LOGGER.debug("Skipped %d malformed usage rows", skipped)
    try:
        total = int((info or {}).get("TotalNoRows") or len(rows))
    except (AttributeError, TypeError, ValueError):
        total = len(rows)
    return total, len(rows), readings


def _as_utc_naive(dt: datetime) -> datetime:
    if dt.tzinfo is not None:
        return dt.astimezone(UTC).replace(tzinfo=None)
    return dt


class HsVeiturClient:
    """Async client. Tokens travel in the query string, so never log URLs."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        public_key: str,
        private_key: str,
        customer_id: str,
    ) -> None:
        self._session = session
        self._params = {
            "public_token": public_key,
            "private_token": private_key,
            "customer_id": customer_id,
        }

    async def _fetch_page(
        self, start: datetime, end: datetime, page: int, page_size: int
    ) -> Any:
        params = {
            **self._params,
            "datefrom": _as_utc_naive(start).strftime(DATE_FORMAT),
            "dateto": _as_utc_naive(end).strftime(DATE_FORMAT),
            "page_size": str(page_size),
            "page": str(page),
        }
        try:
            async with self._session.post(
                API_URL,
                params=params,
                timeout=aiohttp.ClientTimeout(total=API_TIMEOUT_SECONDS),
                allow_redirects=False,
            ) as resp:
                # 400 is how the API rejects bad keys. It is the only 400 seen: a
                # malformed request with valid keys (dateto before datefrom) got
                # HTTP 200 with no rows in a live probe (2026-11-28). So a 400 here
                # means the keys, and re-authentication is the right response.
                if resp.status in (400, 401, 403):
                    raise AuthError("HS Veitur rejected the credentials")
                if resp.status != 200:
                    raise ApiError(f"HS Veitur returned HTTP {resp.status}")
                try:
                    return await resp.json(content_type=None)
                except ValueError:  # not JSON, e.g. an HTML error page
                    raise ApiError("Invalid response from HS Veitur") from None
        except TimeoutError:
            raise ApiError("Timed out waiting for HS Veitur") from None
        except aiohttp.ClientError as err:
            # str(err) can contain the request URL (with tokens): use only the type.
            raise ApiError(f"Connection error ({type(err).__name__})") from None

    async def validate(self, start: datetime, end: datetime) -> None:
        """One single-row call: raises AuthError/ApiError, otherwise returns."""
        parse_response(await self._fetch_page(start, end, 1, 1))

    async def get_readings(
        self, start: datetime, end: datetime, page_size: int = PAGE_SIZE
    ) -> list[Reading]:
        """Fetch every reading in [start, end], following pages."""
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        readings: list[Reading] = []
        fetched = 0
        page = 1
        while True:
            if page > 1:
                await asyncio.sleep(CHUNK_DELAY_SECONDS)
            total, on_page, batch = parse_response(
                await self._fetch_page(start, end, page, page_size)
            )
            readings.extend(batch)
            fetched += on_page
            if not on_page or fetched >= total:
                return readings
            if page >= MAX_PAGES:
                raise ApiError("HS Veitur pagination limit exceeded")
            page += 1
