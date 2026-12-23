"""Configuration: `~/.config/opentapovac/config.yaml`, see docs/design.md §7."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

DEFAULT_CONFIG = Path("~/.config/opentapovac/config.yaml")
DEFAULT_CREDENTIALS = Path("~/.config/tapo/credentials.yaml")


@dataclass
class Defaults:
    """Per-room clean settings used when a request leaves them out."""

    mode: str = "vac_then_mop"
    suction: int = 2
    water: int = 2
    passes: int = 1


@dataclass
class Config:
    host: str | None = None
    port: int = 4433
    credentials: Path = DEFAULT_CREDENTIALS.expanduser()
    timeout: int = 30
    timezone: str | None = None
    defaults: Defaults = field(default_factory=Defaults)
    #: keyed by robot room name or id, values like {"aliases": [...], "forbidden": True};
    #: flags: forbidden, carry_in, carry_out, dock (the base's room, if the map doesn't tell)
    rooms: dict[int | str, dict[str, Any]] = field(default_factory=dict)
    #: {"first": [rooms], "last": [rooms]}: the order of rooms within a run
    order: dict[str, list[int | str]] = field(default_factory=dict)
    presets: list[dict[str, Any]] = field(default_factory=list)
    #: for maps without the base, by the map's name: `rooms`, `order`, `presets` and `defaults`, as above (maps.py)
    maps: dict[str, dict[str, Any]] = field(default_factory=dict)
    listen: str = "127.0.0.1:8765"
    #: host names the web page is reached by, besides localhost and `listen` (a reverse proxy's name)
    allowed_hosts: list[str] = field(default_factory=list)
    daemon_url: str | None = None
    #: a YAML file with `user:` and `pass:` for the reverse proxy in front of a daemon elsewhere
    daemon_credentials: Path | None = None
    cache_dir: Path = Path("~/.cache/opentapovac").expanduser()
    state_dir: Path = Path("~/.local/state/opentapovac").expanduser()
    #: seconds between polls while a job runs
    poll_interval: float = 20
    #: 5/6 (charging/charged) must hold this long before the robot counts as idle
    settle: float = 60
    #: a run must show signs of life within this long after the send
    start_timeout: float = 120
    #: standby (status 0) this long during a run = the robot gave up
    gave_up_after: float = 300
    #: how long to wait for the robot to become idle before sending a run
    idle_timeout: float = 900
    #: after this long without an answer, a question to a human raises an alert (and keeps waiting)
    human_wait_timeout: float = 900
    #: after a carry-in, the robot must be cleaning, not relocating, this long before its position is checked
    verify_after: float = 60
    #: the daemon checks the robot this often when no job runs (runs from the app, the end of a job)
    watch_interval: float = 60
    #: a progress line (percent, pass, room, battery) this often while the robot works
    progress_interval: float = 60
    #: cleaning without progress this long: warn
    stall_after: float = 300
    #: pause the robot while a human is asked to carry it (and resume it once carried)
    pause_for_carry: bool = True
    #: seconds between polls in a carry run: the robot gives up at the doorstep fast
    carry_poll_interval: float = 5
    #: send a run again, once, when the robot left it unfinished, skipped its mop pass or missed a room
    redo_missed: bool = True
    #: "vacuum then mop" in several rooms as two runs: left to one, the robot has vacuumed only the first room
    split_passes: bool = True
    #: a pass that covered less than this share of a room missed it
    missed_below: float = 0.25
    #: something is in the way if it covered less than this much of what it usually does there,
    #: or, until that is known, less than `blocked_below_map` of the room on the map
    blocked_below: float = 0.7
    blocked_below_map: float = 0.5
    #: lost on its way home (dock not found): go to these rooms in turn, then home;
    #: `waypoints: {home_route: [...]}` in the file, `rooms: {X: {home_route: [...]}}` per room
    home_route: list[int | str] = field(default_factory=list)
    #: a waypoint of the home route not reached within this long: a human is asked
    waypoint_timeout: float = 180

    def __post_init__(self) -> None:
        if self.daemon_url is None:
            host, _, port = self.listen.rpartition(":")
            if host in ("", "0.0.0.0", "::", "[::]"):
                host = "127.0.0.1"
            self.daemon_url = f"http://{host}:{port}"

    @property
    def daemon_is_local(self) -> bool:
        """Whether `daemon_url` is on this host, where the lock file keeps a second engine from starting."""
        host = urlsplit(self.daemon_url or "").hostname
        listen = urlsplit(f"//{self.listen}").hostname
        return host is not None and host in ("localhost", "127.0.0.1", "::1", listen)

    @property
    def events_file(self) -> Path:
        return self.state_dir / "events.jsonl"

    @property
    def tracks_dir(self) -> Path:
        return self.state_dir / "tracks"

    @property
    def clean_records_file(self) -> Path:
        return self.state_dir / "clean-records.jsonl"

    @property
    def coverage_file(self) -> Path:
        return self.state_dir / "coverage.jsonl"

    @property
    def floor_file(self) -> Path:
        return self.state_dir / "floor.json"

    @property
    def rooms_cache(self) -> Path:
        return self.cache_dir / "rooms.json"

    @property
    def maps_cache(self) -> Path:
        return self.cache_dir / "maps.json"

    @property
    def lock_file(self) -> Path:
        return self.state_dir / "engine.lock"

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Config:
        d = dict(d or {})
        kw: dict[str, Any] = {}
        robot = d.pop("robot", None) or {}
        for key in ("host", "port", "timeout"):
            if key in robot:
                kw[key] = robot[key]
        if "credentials" in robot:
            kw["credentials"] = Path(robot["credentials"]).expanduser()
        if "defaults" in d:
            kw["defaults"] = Defaults(**d.pop("defaults"))
        for key in ("cache_dir", "state_dir"):
            if key in d:
                kw[key] = Path(d.pop(key)).expanduser()
        if creds := d.pop("daemon_credentials", None):
            kw["daemon_credentials"] = Path(creds).expanduser()
        monitor = d.pop("monitor", None) or {}
        kw.update(monitor)
        waypoints = d.pop("waypoints", None) or {}
        if not isinstance(waypoints, dict):
            raise ValueError("waypoints must be a mapping, like {home_route: [hall, kjøkken]}")
        if "home_route" in waypoints:
            kw["home_route"] = _route(waypoints["home_route"], "waypoints.home_route")
        for key, conf in (d.get("rooms") or {}).items():
            if isinstance(conf, dict) and conf.get("home_route") is not None:
                _route(conf["home_route"], f"rooms.{key}.home_route")
        # notify (milestone 6) is accepted and ignored for now
        kw.update({k: v for k, v in d.items() if k in cls.__dataclass_fields__})
        for key in DURATIONS:
            if key in kw:
                kw[key] = parse_duration(kw[key])
        return cls(**kw)


def _route(v: Any, where: str) -> list[int | str]:
    """A list of room names or ids; a single name would otherwise become its letters."""
    if not isinstance(v, list) or not all(isinstance(r, int | str) and not isinstance(r, bool) for r in v):
        raise ValueError(f"{where} must be a list of rooms (names or ids), got {v!r}")
    return list(v)


DURATIONS = ("poll_interval", "settle", "start_timeout", "gave_up_after", "idle_timeout")
DURATIONS += ("human_wait_timeout", "verify_after", "watch_interval", "progress_interval", "stall_after")
DURATIONS += ("waypoint_timeout", "carry_poll_interval")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600}


def parse_duration(v: float | str) -> float:
    """Seconds, from a number or a string like "90s", "15m", "1h"."""
    if isinstance(v, int | float):
        return v
    m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([smh]?)\s*", str(v))
    if not m:
        raise ValueError(f"bad duration {v!r} (expected e.g. 90, 90s, 15m, 1h)")
    return float(m[1]) * _UNITS[m[2]]


def load_config(path: str | Path | None = None) -> Config:
    """Read the config file; a missing file gives the defaults."""
    path = Path(path or os.environ.get("OPENTAPOVAC_CONFIG") or DEFAULT_CONFIG).expanduser()
    if not path.exists():
        return Config()
    return Config.from_dict(yaml.safe_load(path.read_text()) or {})


def load_credentials(config: Config) -> tuple[str, str]:
    """Tapo account (user, password): $KASA_USERNAME/$KASA_PASSWORD, else the credentials file."""
    user, password = os.environ.get("KASA_USERNAME"), os.environ.get("KASA_PASSWORD")
    if user and password:
        return user, password
    return _read_login(config.credentials)


def load_daemon_credentials(config: Config) -> tuple[str, str] | None:
    """The (user, password) the CLI logs in to the daemon's reverse proxy with; None: no login."""
    if config.daemon_credentials is None:
        return None
    return _read_login(config.daemon_credentials)


def _read_login(path: Path) -> tuple[str, str]:
    """`user:` and `pass:` of a YAML file, as written there: BaseLoader does not read 0123 as 83 or yes as True."""
    try:
        d = yaml.load(path.read_text(), Loader=yaml.BaseLoader)
    except yaml.YAMLError:  # its message quotes the line, with the password
        raise ValueError(f"{path} is not valid YAML; put quotes around the password") from None
    login = (d.get("user"), d.get("pass")) if isinstance(d, dict) else ()
    if len(login) != 2 or not all(isinstance(v, str) and v for v in login):
        raise ValueError(f"{path} must have `user:` and `pass:`")
    return login
