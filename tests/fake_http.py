"""A minimal stand-in for aiohttp.ClientSession.post, enough for HsVeiturClient."""

import json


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


class FakeSession:
    def __init__(self, status: int, body: str) -> None:
        self._response = FakeResponse(status, body)

    def post(self, url, params=None, timeout=None):
        return self._response
