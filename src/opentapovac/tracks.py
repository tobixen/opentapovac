"""Keeping what the robot forgets: its track and its clean records.

The robot keeps one track (`getPathData`) and clears it now and then, at
least when it is carried or relocates (2026-09-26: a 25-minute run left 14
points).  `Track.poll` fetches only the points added since the last poll
(`start_pos`), so polling it every time the status is polled is cheap.
A new `path_id`, or fewer points than already fetched, starts a new segment.
Each poll marks where its points start with the time and whether the robot
was vacuuming or mopping; the robot's own point types don't tell the two apart.

`getCleanRecords` lists the robot's runs (time, area, mop washes, error);
`CleanRecords` appends the new ones to a jsonl file.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable, Collection
from pathlib import Path
from typing import Any

from .codes import error_text
from .mapimg import TRACK_BREAK, drop_lost, joined, track_points
from .robot import Robot

#: what the map can show: cleaning by vacuum or mop, and all else (moving between areas, heading home, ...)
KINDS = frozenset({"vac", "mop", "move"})
#: point types of cleaning; mapimg.TRACK
CLEANING = {0, 5}


def point_type(x: int, y: int) -> int:
    return (x % 4 << 2) + y % 4


class Track:
    def __init__(self, path: Path | None, segments: list[dict[str, Any]] | None = None, map_id: int | None = None):
        self.path = path
        #: the map the points are on; None in tracks from before there were several
        self.map_id = map_id
        #: {"path_id", "n": robot-side entries fetched (header included), "points": [[x, y], ...],
        #:  "marks": [[index of the first point of a poll, Unix time, "vac" | "mop" | None], ...]}
        self.segments: list[dict[str, Any]] = segments or []
        #: the time of points without marks (tracks saved before them)
        self.mtime = 0.0
        #: (path_id, points) the robot still had from before this track
        self.old: tuple[int | None, list[tuple[int, int]]] | None = None

    @classmethod
    def load(cls, path: Path) -> Track:
        d = json.loads(path.read_text())
        t = cls(path, d["segments"], d.get("map_id"))
        t.mtime = path.stat().st_mtime
        return t

    def save(self) -> None:
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps({"map_id": self.map_id, "segments": self.segments}))

    def points(self) -> list[list[tuple[int, int]]]:
        return [[(x, y) for x, y in s["points"]] for s in self.segments if s["points"]]

    async def note_old(self, robot: Robot) -> None:
        """Before the first run of a track: the points the robot has by now are not this track's own."""
        d = await robot.path_data(0)
        self.old = (d.get("path_id"), track_points(d) if d.get("point_counts") else [])

    def lines(
        self,
        since: float = 0,
        show: Collection[str] = KINDS,
        own: bool = False,
        dock: tuple[int, int] | None = None,
    ) -> list[list[tuple[int, int, str | None]]]:
        """The points newer than `since` of the kinds in `show`, as polylines of (x, y, kind).

        A point's line comes from the point before it, which is included even
        when it is not shown.  Kind None: cleaning of unknown kind, shown with "vac" or "mop".
        The robot's sub-path marker and a jump end a line; the points before the
        robot found itself on the map are left out (`mapimg.drop_lost`).
        `own`: without the points from before this track (`note_old`).
        `dock`: where the base is on the track's map (`mapimg.dock_position`).
        """
        out: list[list[tuple[int, int, str | None]]] = []
        for n, s in enumerate(self.segments):
            skip = 0
            if own and n == 0 and self.old and self.old[0] == s.get("path_id"):
                old = self.old[1]  # cleared meanwhile, the track may keep its id: then they are not there
                skip = len(old) if [tuple(p) for p in s["points"][: len(old)]] == old else 0
            marks = s.get("marks") or [[0, self.mtime, None]]
            line: list[tuple[int, int, str | None]] = []
            prev = None
            m = 0
            for i, (x, y) in enumerate(drop_lost(s["points"], dock)):
                while m + 1 < len(marks) and marks[m + 1][0] <= i:
                    m += 1
                if i < skip:
                    continue
                if (x, y) == TRACK_BREAK:
                    if len(line) > 1:
                        out.append(line)
                    line, prev = [], None
                    continue
                if prev and not joined(prev, (x, y)):
                    if len(line) > 1:
                        out.append(line)
                    line, prev = [], None
                kind = marks[m][2] if point_type(x, y) in CLEANING else "move"
                pt = (x, y, kind)
                shown = marks[m][1] >= since and (kind in show if kind else bool({"vac", "mop"} & set(show)))
                if shown:
                    if not line and prev:
                        line.append(prev)
                    line.append(pt)
                elif line:
                    if len(line) > 1:
                        out.append(line)
                    line = []
                prev = pt
            if len(line) > 1:
                out.append(line)
        return out

    async def poll(
        self, robot: Robot, kind: Callable[[], Awaitable[str | None]] | None = None, now: float | None = None
    ) -> int:
        """Fetch the points added since the last poll; the number of new points.

        `kind`: asked for "vac" or "mop", what the robot is cleaning with, when there are new points;
        `now`: Unix time.
        """
        seg = self.segments[-1] if self.segments else None
        start = seg["n"] if seg else 0
        d = await robot.path_data(start)
        if seg is None or d.get("path_id") != seg["path_id"] or d.get("total_points", 0) < start:
            if start:
                d = await robot.path_data(0)
            seg = {"path_id": d.get("path_id"), "n": 0, "points": []}
            self.segments.append(seg)
        if not d.get("point_counts"):
            return 0
        new = [list(p) for p in track_points(d)]
        if new:
            mark = [len(seg["points"]), time.time() if now is None else now, await kind() if kind else None]
            seg.setdefault("marks", []).append(mark)
        seg["points"] += new
        seg["n"] = d["start_pos"] + d["point_counts"]
        self.save()
        return len(new)


class CleanRecords:
    def __init__(self, path: Path):
        self.path = path
        self._last: int | None = None

    def _last_timestamp(self) -> int:
        if self._last is None:
            self._last = 0
            if self.path.exists():
                for line in self.path.read_text().splitlines():
                    try:
                        self._last = max(self._last, json.loads(line)["timestamp"])
                    except (json.JSONDecodeError, KeyError, TypeError):
                        pass
        return self._last

    async def fetch(self, robot: Robot) -> list[dict[str, Any]]:
        """Records newer than any seen before, oldest first; they are appended to the file."""
        reply = await robot.clean_records()
        records = reply.get("record_list", []) if isinstance(reply, dict) else []
        last = self._last_timestamp()
        new = sorted((r for r in records if r.get("timestamp", 0) > last), key=lambda r: r["timestamp"])
        if new:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                for r in new:
                    f.write(json.dumps(r, ensure_ascii=False) + "\n")
            self._last = new[-1]["timestamp"]
        return new


def describe_record(r: dict[str, Any]) -> str:
    parts = [f"{r.get('clean_time')} min", f"{r.get('clean_area')} m²"]
    washes = r.get("wash_times")
    if washes:
        parts.append(f"{washes} mop wash" + ("es" if washes != 1 else ""))
    if r.get("error"):
        parts.append(f"error {r['error']} ({error_text(r['error'])})")
    return ", ".join(parts)
