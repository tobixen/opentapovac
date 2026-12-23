"""HTTP client for the daemon; the CLI uses it when the daemon answers."""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

import aiohttp


class DaemonError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(msg)
        self.status = status


class NoDaemon(Exception):
    """No daemon answered; behind a proxy there may be one all the same."""


LOCALHOST = ("127.0.0.1", "::1", "localhost")
PING_TIMEOUT = 2  # seconds


def _check_login(r: aiohttp.ClientResponse) -> None:
    """A 401 comes from the proxy, with a body that is not the daemon's JSON."""
    if r.status == 401:
        raise DaemonError(401, f"{r.url.origin()} refused the login: check `daemon_credentials` in the config")


async def _reply(r: aiohttp.ClientResponse) -> Any:
    """The daemon's JSON; an error of its own, or a page from the proxy, raises."""
    _check_login(r)
    try:
        data = await r.json()
    except (aiohttp.ContentTypeError, json.JSONDecodeError):
        raise DaemonError(r.status, f"{r.url.origin()} answered HTTP {r.status}, and not as the daemon does") from None
    if r.status >= 400:
        raise DaemonError(r.status, data.get("error", str(data)))
    return data


def same_origin(a: str, b: str) -> bool:
    """Whether two URLs have the same scheme, host and port."""

    def origin(url: str) -> tuple[str, str | None, int | None]:
        parts = urlsplit(url)
        return parts.scheme, parts.hostname, parts.port or {"http": 80, "https": 443}.get(parts.scheme)

    try:
        return origin(a) == origin(b)
    except ValueError:  # a port that is no number
        return False


class DaemonClient:
    def __init__(self, url: str, timeout: float = 120, auth: tuple[str, str] | None = None):
        """`auth`: user and password for the reverse proxy in front of the daemon."""
        self.url = url.rstrip("/")
        parts = urlsplit(self.url)
        if parts.username is not None or parts.password is not None:
            raise ValueError("no login in the daemon's URL, please: put it in the file `daemon_credentials` names")
        if auth and parts.scheme != "https" and parts.hostname not in LOCALHOST:
            raise ValueError(f"not sending the daemon password in the clear: {self.url} is not https")
        # given with each request, not to the session: aiohttp then drops it on a redirect to another host
        login = base64.b64encode(":".join(auth).encode()).decode() if auth else ""
        self._auth = {"Authorization": f"Basic {login}"} if auth else {}
        self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))

    async def close(self) -> None:
        await self._session.close()

    async def ping(self) -> None:
        """Raise `NoDaemon` unless the daemon answers; a refused login is a `DaemonError`, as there is one behind it."""
        timeout = aiohttp.ClientTimeout(total=PING_TIMEOUT)
        try:
            async with self._session.get(self.url + "/ping", timeout=timeout, headers=self._auth) as r:
                data = await _reply(r)
        except DaemonError as e:
            if e.status == 401:
                raise
            raise NoDaemon(str(e)) from None
        except TimeoutError:
            raise NoDaemon(f"no answer from {self.url} within {PING_TIMEOUT} s") from None
        except aiohttp.ClientError as e:
            raise NoDaemon(f"no answer from {self.url}: {e}") from None
        if not isinstance(data, dict) or data.get("ok") is not True:
            raise NoDaemon(f"{self.url} is not the daemon")

    async def _call(self, method: str, path: str, body: Any = None) -> Any:
        if method == "POST" and body is None:
            body = {}  # the daemon takes JSON POSTs only
        async with self._session.request(method, self.url + path, json=body, headers=self._auth) as r:
            return await _reply(r)

    async def submit(self, request: dict[str, Any]) -> dict[str, Any]:
        return await self._call("POST", "/jobs", request)

    async def job(self, job_id: str) -> dict[str, Any]:
        return await self._call("GET", f"/jobs/{job_id}")

    async def answer(self, job_id: str, choice: str) -> dict[str, Any]:
        return await self._call("POST", f"/jobs/{job_id}/answer", {"choice": choice})

    async def status(self) -> dict[str, Any]:
        return await self._call("GET", "/status")

    async def stop(self) -> None:
        await self._call("POST", "/stop")

    async def home(self) -> None:
        await self._call("POST", "/home")

    async def pause(self) -> None:
        await self._call("POST", "/pause")

    async def resume(self) -> None:
        await self._call("POST", "/resume")

    async def goto(self, point: tuple[int, int] | None = None, room: str | None = None) -> list[int]:
        body = {"room": room} if room is not None else {"x": point[0], "y": point[1]} if point else {}
        return (await self._call("POST", "/goto", body))["point"]

    async def rooms(self, refresh: bool = False) -> dict[str, Any]:
        return await self._call("POST", "/rooms/refresh") if refresh else await self._call("GET", "/rooms")

    async def use_map(self, map_id: int) -> dict[str, Any]:
        return await self._call("POST", f"/maps/{map_id}/use")

    async def map_png(self, refresh: bool = False, max_age: float | None = None) -> bytes:
        """`max_age`: hours of tracks to show (0: all; None: the daemon's default)."""
        if refresh:
            await self._call("POST", "/map/refresh")
        params = {} if max_age is None else {"max_age": max_age}
        async with self._session.get(self.url + "/map.png", params=params, headers=self._auth) as r:
            if r.status >= 400:
                await _reply(r)
            return await r.read()

    async def events(self, backlog: int = 0) -> AsyncIterator[dict[str, Any]]:
        """Follow the daemon's event stream (no total timeout)."""
        async with self._session.get(
            self.url + "/events",
            params={"backlog": backlog},
            timeout=aiohttp.ClientTimeout(total=None),
            headers=self._auth,
        ) as r:
            if r.status >= 400:
                await _reply(r)
            async for line in r.content:
                if line.startswith(b"data: "):
                    yield json.loads(line[6:])
