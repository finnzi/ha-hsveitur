"""A minimal stand-in for aiohttp.ClientSession.post, enough for HsVeiturClient."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any


class FakeResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self._body = body

    async def json(self, content_type=None):
        return json.loads(self._body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _ErrorContext:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def __aenter__(self):
        raise self._exc

    async def __aexit__(self, *exc):
        return False


class FakeSession:
    def __init__(
        self,
        status_or_items: int | Sequence[FakeResponse | BaseException],
        body: str = "",
    ) -> None:
        if isinstance(status_or_items, int):
            self._items: list[FakeResponse | BaseException] = [
                FakeResponse(status_or_items, body)
            ]
        else:
            self._items = list(status_or_items)
        self.calls: list[dict[str, Any]] = []

    def post(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        timeout: Any = None,
        allow_redirects: bool = True,
    ):
        self.calls.append(
            {
                "url": url,
                "params": params,
                "timeout": timeout,
                "allow_redirects": allow_redirects,
            }
        )
        item = self._items.pop(0) if len(self._items) > 1 else self._items[0]
        if isinstance(item, BaseException):
            return _ErrorContext(item)
        return item
