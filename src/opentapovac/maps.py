"""The robot's maps (floors), each with its own rooms; a room id means another room on another map.

The robot says which map is the current one, and which has the base on it
(`getMapInfo`).  The config's top-level `rooms`, `order` and `presets` are
for the map with the base; another map has a section of its own:

    maps:
      attic: {rooms: {1: {aliases: [junk room]}}, defaults: {mode: vac}}
"""

from __future__ import annotations

import base64
import binascii
import dataclasses
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config
from .rooms import RoomTable


def _name(b64: str | None) -> str | None:
    try:
        return base64.b64decode(b64 or "").decode() or None
    except (binascii.Error, UnicodeDecodeError):
        return None


@dataclass
class RobotMap:
    id: int
    name: str | None
    has_base: bool
    #: the config as it applies to this map
    config: Config
    locked: bool | None = None
    rooms: RoomTable = field(default_factory=lambda: RoomTable([], {}))

    @property
    def label(self) -> str:
        return self.name or f"map {self.id}"


class MapBook:
    """The maps known so far: from the cache, then as the robot lists them."""

    def __init__(self, config: Config):
        self.config = config
        self._maps: dict[int, RobotMap] = {}
        #: rooms not known to be of any map: the cache from before the robot could have several.  Stands in
        #: for the rooms of the map with the base until those are read; it may be the attic's (2026-12-15)
        self.unplaced: RoomTable | None = None
        #: `unplaced` is from that cache
        self.old_cache = False

    def __iter__(self) -> Iterator[RobotMap]:
        return iter(self._maps.values())

    def __len__(self) -> int:
        return len(self._maps)

    def get(self, map_id: int | None) -> RobotMap | None:
        return None if map_id is None else self._maps.get(map_id)

    def find(self, token: int | str) -> RobotMap | None:
        """A map by id or name (case-insensitive)."""
        t = str(token).strip().casefold()
        return next((m for m in self if t in (str(m.id), (m.name or "").casefold())), None)

    @property
    def home(self) -> RobotMap | None:
        """The map with the base on it; None if none has, or several."""
        with_base = [m for m in self if m.has_base]
        return with_base[0] if len(with_base) == 1 else None

    def _scoped(self, name: str | None, has_base: bool) -> Config:
        c = self.config
        if has_base:
            return c
        section = next((v for k, v in c.maps.items() if name and str(k).casefold() == name.casefold()), None) or {}
        defaults = {"mode": "vac_and_mop"}  # the mop can't be fitted between two passes
        return dataclasses.replace(
            c,
            rooms=section.get("rooms") or {},
            order=section.get("order") or {},
            presets=section.get("presets") or [],
            defaults=dataclasses.replace(c.defaults, **{**defaults, **(section.get("defaults") or {})}),
            home_route=[],
        )

    def problems(self) -> list[str]:
        """Sections of the config's `maps` that have no effect, once the robot has listed its maps."""
        out = []
        for key in self.config.maps if len(self) else ():
            m = self.find(key)
            if m is None:
                out.append(f"maps.{key}: the robot has no map of that name")
            elif m.has_base:
                out.append(f"maps.{key}: not used, {m.label} has the base: its settings are the top-level ones")
        return out

    def _put(self, map_id: int, name: str | None, has_base: bool, rooms: list[tuple[int, str | None]]) -> RobotMap:
        conf = self._scoped(name, has_base)
        m = self._maps[map_id] = RobotMap(map_id, name, has_base, conf, rooms=RoomTable(rooms, conf.rooms))
        return m

    def note(self, info: dict[str, Any]) -> None:
        """Take over the robot's list of maps (`getMapInfo`); known rooms are kept, deleted maps forgotten."""
        listed = info.get("map_list") or []
        for d in listed:
            old = self._maps.get(d["map_id"])
            name, has_base = _name(d.get("map_name")), d.get("is_base_exist") is not False
            if old is None or (old.name, old.has_base) != (name, has_base):
                old = self._put(d["map_id"], name, has_base, [(r.id, r.name) for r in old.rooms] if old else [])
            old.locked = bool(d.get("map_locked"))
        if listed:
            ids = {d["map_id"] for d in listed}
            self._maps = {i: m for i, m in self._maps.items() if i in ids}

    def set_rooms(self, map_id: int, map_data: dict[str, Any]) -> None:
        m = self._maps.get(map_id) or self._put(map_id, None, True, [])
        m.rooms = RoomTable.from_map(map_data, m.config.rooms)
        if m.has_base:
            self.unplaced, self.old_cache = None, False

    @classmethod
    def load(cls, path: Path, config: Config) -> MapBook:
        book = cls(config)
        try:
            data = json.loads(path.read_text())
        except FileNotFoundError:
            old = RoomTable.load(config.rooms_cache, config.rooms)
            book.unplaced, book.old_cache = (old, True) if len(old) else (None, False)
            return book
        for d in data:
            book._put(d["id"], d["name"], d["has_base"], [(r["id"], r["name"]) for r in d["rooms"]])
        return book

    def save(self, path: Path) -> None:
        data = [
            {
                "id": m.id,
                "name": m.name,
                "has_base": m.has_base,
                "rooms": [{"id": r.id, "name": r.name} for r in m.rooms],
            }
            for m in self
        ]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False))
