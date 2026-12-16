"""How much of each room a pass covered, from the recorded track and the map, and how much it usually does."""

from __future__ import annotations

import json
import math
import statistics
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import mapimg

#: floor within this of the track (mm) counts as covered: half the robot's width
REACH = 150
#: less than this of a room not asked for (m²) is not worth a word: the edge of the next room, a doorway
MIN_AREA = 0.5
#: a room's usual share: the median of its last `HISTORY` passes, once there are `ENOUGH`
HISTORY, ENOUGH = 10, 3


@dataclass(frozen=True)
class Area:
    """Of a room's floor on the map, outside the no-go zones, in m²."""

    covered: float
    total: float

    @property
    def share(self) -> float:
        return self.covered / self.total


def room_areas(map_data: dict[str, Any], lines: Iterable[Sequence[Sequence[Any]]], kind: str) -> dict[int, Area]:
    """Each room's floor, and what the track `lines` (mm) covered of it; `kind`: "vac" or "mop", for the zones."""
    d = map_data
    w, res = d["width"], d["resolution"]
    ox, oy = d["real_origin_coor"][:2]
    areas = d.get("area_list", [])
    ids = {a["id"] for a in areas if a.get("type") == "room"}
    shut = {"forbid", "forbid_mop"} if kind == "mop" else {"forbid"}
    zones = [[v[:2] for v in a["vertexs"]] for a in areas if a.get("type") in shut and len(a.get("vertexs", [])) >= 3]
    rooms: dict[int, set[tuple[int, int]]] = {}
    for i, v in enumerate(mapimg.pixels(d)):
        if v in ids:
            cell = (i % w, i // w)
            if not any(mapimg.inside((ox + cell[0] * res, oy + cell[1] * res), z) for z in zones):
                rooms.setdefault(v, set()).add(cell)
    track = set()
    for line in lines:
        for a, b in zip(line, line[1:], strict=False):
            n = max(1, math.ceil(math.dist(a[:2], b[:2]) / (res / 2)))
            for k in range(n + 1):
                x, y = a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n
                track.add((round((x - ox) / res), round((y - oy) / res)))
    r = int(REACH / res)
    disc = [(dx, dy) for dx in range(-r, r + 1) for dy in range(-r, r + 1) if dx * dx + dy * dy <= r * r]
    hit = {(x + dx, y + dy) for x, y in track for dx, dy in disc}
    m2 = res * res / 1e6
    return {rid: Area(len(cells & hit) * m2, len(cells) * m2) for rid, cells in rooms.items()}


class History:
    """What the passes covered, a line of JSON per room and pass; not those that missed the room."""

    def __init__(self, path: Path):
        self.path = path

    def add(self, map_id: int | None, room_id: int, kind: str, share: float) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        d = {"t": int(time.time()), "map": map_id, "room": room_id, "pass": kind, "share": round(share, 3)}
        with self.path.open("a") as f:
            f.write(json.dumps(d) + "\n")

    def usual(self, map_id: int | None, room_id: int, kind: str) -> float | None:
        """The share of the room a pass usually covers; None while too few are known."""
        try:
            lines = self.path.read_text().splitlines()
        except OSError:
            return None
        shares = []
        for line in lines:
            try:
                d = json.loads(line)
                if (d["map"], d["room"], d["pass"]) == (map_id, room_id, kind):
                    shares.append(float(d["share"]))
            except (ValueError, KeyError, TypeError):
                continue
        return statistics.median(shares[-HISTORY:]) if len(shares) >= ENOUGH else None
