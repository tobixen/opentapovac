"""The daemon's HTTP API and the web page (docs/design.md §5).

Binds to localhost by default; put a reverse proxy with auth in front of it
for anything else.  No accounts here.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import html
import ipaddress
import json
import math
from importlib.resources import files
from urllib.parse import urlsplit

from aiohttp import web

from .. import __version__
from ..engine import MAP_MAX_AGE, AnswerError, Engine, JobRequest, PlanError
from ..payloads import MODE_LABELS
from ..robot import RobotError
from ..rooms import RoomTable
from ..tracks import KINDS

ENGINE: web.AppKey[Engine] = web.AppKey("engine", Engine)
ALLOWED_HOSTS: web.AppKey[set[str]] = web.AppKey("allowed_hosts", set)
STATIC = files(__package__) / "static"
KEEPALIVE = 15


def _error(status: int, msg: str) -> web.Response:
    return web.json_response({"error": msg}, status=status)


@web.middleware
async def errors(request: web.Request, handler):
    try:
        return await handler(request)
    except (PlanError, AnswerError) as e:
        return _error(400, str(e))
    except RobotError as e:
        return _error(502, f"robot: {e}")


def _hostname(host: str) -> str:
    """The host name without the port: example.org:8765 -> example.org, [::1]:8765 -> ::1."""
    return urlsplit(f"//{host}").hostname or ""


@web.middleware
async def same_site(request: web.Request, handler):
    """No accounts here, so keep other web pages out.

    The Host must be one we serve (against DNS rebinding), and a POST must be
    JSON (a cross-site form or no-cors fetch can't send that without a CORS
    preflight, which is never answered) from our own Origin, if it names one.
    """
    if _hostname(request.host) not in request.app[ALLOWED_HOSTS]:
        return _error(403, f"unknown host {request.host!r} (see allowed_hosts in the config)")
    if request.method == "POST":
        if request.content_type != "application/json":
            return _error(415, "POST bodies must be application/json")
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.host:
            return _error(403, f"cross-origin request from {origin}")
    return await handler(request)


def _who(request: web.Request) -> str:
    """Who sent a request, for the log: the basic-auth user (never the password),
    the address (the proxy's `X-Real-IP` when it comes from localhost) and the browser."""
    user = ""
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Basic "):
        try:
            user = base64.b64decode(auth[6:]).decode(errors="replace").partition(":")[0]
        except (binascii.Error, ValueError):
            pass
    addr = request.remote or ""
    try:
        if ipaddress.ip_address(addr).is_loopback:
            addr = request.headers.get("X-Real-IP", addr)
    except ValueError:
        pass
    return ", ".join(p for p in (user, addr, request.headers.get("User-Agent", "")[:120]) if p)


routes = web.RouteTableDef()


@routes.get("/")
async def index(request: web.Request) -> web.Response:
    text = (STATIC / "index.html").read_text().replace("{{version}}", html.escape(__version__))
    return web.Response(text=text, content_type="text/html")


@routes.get("/static/{name}")
async def static(request: web.Request) -> web.Response:
    name = request.match_info["name"]
    f = STATIC / name
    if "/" in name or name.startswith(".") or not f.is_file():
        raise web.HTTPNotFound()
    ctype = {"js": "text/javascript", "css": "text/css"}.get(name.rsplit(".", 1)[-1], "application/octet-stream")
    return web.Response(text=f.read_text(), content_type=ctype)


@routes.get("/ping")
async def ping(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "version": __version__})


@routes.get("/rooms")
async def rooms(request: web.Request) -> web.Response:
    engine = request.app[ENGINE]
    if not engine.rooms_known():
        try:
            await engine.refresh_rooms()
        except RobotError:
            if not len(engine.rooms):
                raise
    return web.json_response(_rooms(engine))


@routes.post("/rooms/refresh")
async def rooms_refresh(request: web.Request) -> web.Response:
    engine = request.app[ENGINE]
    await engine.refresh_rooms()
    return web.json_response(_rooms(engine))


def _rooms(engine: Engine) -> dict:
    """The rooms of every map (`maps`); `rooms`, `presets` and `default_mode` are those of the map with the base."""
    c = engine.config
    home = engine.book.home
    return {
        "rooms": _room_list(home.rooms if home else engine.rooms),
        "presets": c.presets,
        "modes": MODE_LABELS,
        "default_mode": c.defaults.mode,
        "timezone": c.timezone,
        "maps": [
            {
                "id": m.id,
                "label": m.label,
                "has_base": m.has_base,
                "locked": m.locked,
                "current": m.id == engine.map_id,
                "rooms": _room_list(m.rooms),
                "presets": m.config.presets,
                "default_mode": m.config.defaults.mode,
            }
            for m in sorted(engine.book, key=lambda m: not m.has_base)
        ],
    }


def _room_list(rooms: RoomTable) -> list[dict]:
    return [
        {"id": r.id, "label": r.label, "forbidden": r.forbidden, "carry_in": r.carry_in, "carry_out": r.carry_out}
        for r in rooms
    ]


def _map_id(request: web.Request) -> int | None:
    """`?map=ID`; None: the current map."""
    v = request.query.get("map")
    if v is None:
        return None
    if not v.isdigit():
        raise PlanError(f"map: not a map id: {v!r}")
    return int(v)


@routes.post(r"/maps/{id:\d+}/{what:use|lock}")
async def map_command(request: web.Request) -> web.Response:
    """`use`: make it the robot's current map; `lock`: protect it from being overwritten."""
    engine = request.app[ENGINE]
    do = engine.switch_map if request.match_info["what"] == "use" else engine.lock_map
    await do(int(request.match_info["id"]), by=_who(request))
    return web.json_response(_rooms(engine))


@routes.post("/jobs")
async def post_job(request: web.Request) -> web.Response:
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return _error(400, "body must be JSON")
    if not isinstance(body, dict):
        return _error(400, "body must be a JSON object")
    job = await request.app[ENGINE].submit(JobRequest.from_dict(body), by=_who(request))
    return web.json_response(job.to_dict(), status=201)


@routes.get("/jobs/{id}")
async def get_job(request: web.Request) -> web.Response:
    job = request.app[ENGINE].jobs.get(request.match_info["id"])
    if job is None:
        return _error(404, "no such job")
    return web.json_response(job.to_dict())


@routes.post("/jobs/{id}/answer")
async def answer(request: web.Request) -> web.Response:
    engine = request.app[ENGINE]
    job_id = request.match_info["id"]
    if job_id not in engine.jobs:
        return _error(404, "no such job")
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return _error(400, "body must be JSON")
    if not isinstance(body, dict) or not isinstance(body.get("choice"), str):
        return _error(400, 'body must be {"choice": "..."}')
    engine.answer(job_id, body["choice"], by=_who(request))
    return web.json_response(engine.jobs[job_id].to_dict())


@routes.post("/stop")
async def stop(request: web.Request) -> web.Response:
    await request.app[ENGINE].stop(by=_who(request))
    return web.json_response({"ok": True})


@routes.post("/home")
async def home(request: web.Request) -> web.Response:
    await request.app[ENGINE].home(by=_who(request))
    return web.json_response({"ok": True})


@routes.post("/pause")
async def pause(request: web.Request) -> web.Response:
    await request.app[ENGINE].pause(by=_who(request))
    return web.json_response({"ok": True})


@routes.post("/resume")
async def resume(request: web.Request) -> web.Response:
    await request.app[ENGINE].resume(by=_who(request))
    return web.json_response({"ok": True})


@routes.post("/goto")
async def goto(request: web.Request) -> web.Response:
    """`{"x": mm, "y": mm}` in the map's frame, or `{"room": name}`: send the robot there.

    `"map": ID`: refused unless it is the current one."""
    try:
        body = await request.json()
    except json.JSONDecodeError:
        return _error(400, "body must be JSON")
    if not isinstance(body, dict):
        return _error(400, "body must be a JSON object")
    engine = request.app[ENGINE]
    map_id = body.get("map")
    if map_id is not None and (not isinstance(map_id, int) or isinstance(map_id, bool)):
        return _error(400, "map must be a map id")
    if "room" in body:
        point = await engine.goto(room=str(body["room"]), by=_who(request), map_id=map_id)
    else:
        x, y = body.get("x"), body.get("y")
        if not all(isinstance(v, int) and not isinstance(v, bool) for v in (x, y)):
            return _error(400, 'goto takes {"x": mm, "y": mm} (integers) or {"room": name}')
        point = await engine.goto((x, y), by=_who(request), map_id=map_id)
    return web.json_response({"ok": True, "point": list(point)})


@routes.get("/map.json")
async def map_json(request: web.Request) -> web.Response:
    return web.json_response(await request.app[ENGINE].map_geometry(_map_id(request)))


@routes.get("/status")
async def status(request: web.Request) -> web.Response:
    return web.json_response(await request.app[ENGINE].status())


@routes.get("/events")
async def events(request: web.Request) -> web.StreamResponse:
    """Server-sent events: the last `backlog` events, then live ones."""
    log = request.app[ENGINE].events
    backlog = int(request.query.get("backlog", "0"))
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
    await resp.prepare(request)
    q = log.subscribe()
    try:
        for rec in log.recent(backlog) if backlog else []:
            await resp.write(f"data: {json.dumps(rec)}\n\n".encode())
        while True:
            try:
                rec = await asyncio.wait_for(q.get(), KEEPALIVE)
                await resp.write(f"data: {json.dumps(rec)}\n\n".encode())
            except TimeoutError:
                await resp.write(b": keepalive\n\n")
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        log.unsubscribe(q)
    return resp


@routes.get("/map.png")
async def map_png(request: web.Request) -> web.Response:
    """`map`: the map's id (default: the current one); `max_age`: hours of tracks to show (0: all, default 12); `show`: of the kinds vac,mop,move (default all)."""
    q = request.query
    try:
        hours = float(q["max_age"]) if "max_age" in q else MAP_MAX_AGE / 3600
    except ValueError:
        hours = -1
    if not 0 <= hours < math.inf:
        return _error(400, f"max_age: not a number of hours: {q['max_age']!r}")
    show = set(q["show"].split(",")) & KINDS if "show" in q else KINDS
    png = await request.app[ENGINE].map_png(max_age=hours * 3600 or None, show=show, map_id=_map_id(request))
    return web.Response(body=png, content_type="image/png")


@routes.post("/map/refresh")
async def map_refresh(request: web.Request) -> web.Response:
    await request.app[ENGINE].map_png(refresh=True, map_id=_map_id(request))
    return web.json_response({"ok": True})


class _AllowedHosts(set):
    """localhost, the listen address, and `allowed_hosts` from the config, read on every request."""

    def __init__(self, engine: Engine):
        super().__init__()
        self.engine = engine

    def __contains__(self, host: object) -> bool:
        c = self.engine.config
        listen = _hostname(c.listen.rpartition(":")[0] or "127.0.0.1")
        return host in {"localhost", "127.0.0.1", "::1", listen, *c.allowed_hosts}


def make_app(engine: Engine) -> web.Application:
    app = web.Application(middlewares=[same_site, errors])
    app[ENGINE] = engine
    app[ALLOWED_HOSTS] = _AllowedHosts(engine)
    app.add_routes(routes)
    return app


async def serve(engine: Engine, listen: str) -> None:
    """Run the daemon until cancelled."""
    host, _, port = listen.rpartition(":")
    runner = web.AppRunner(make_app(engine))
    await runner.setup()
    site = web.TCPSite(runner, host.strip("[]") or "127.0.0.1", int(port))
    await site.start()
    engine.events.emit("info", f"daemon listening on {listen}", code="daemon")
    watcher = asyncio.create_task(engine.watch())
    try:
        await asyncio.Event().wait()
    finally:
        watcher.cancel()
        await runner.cleanup()
