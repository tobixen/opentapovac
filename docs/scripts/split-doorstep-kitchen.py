"""Make the kitchen side of the hall/kitchen doorway a room of its own, or undo that.

    python docs/scripts/split-doorstep-kitchen.py [--row N] [--send] [--credentials FILE]
    python docs/scripts/split-doorstep-kitchen.py --undo STRIP_ID [--send] [--credentials FILE]

Splits the kitchen (room 1) along a straight line across the doorway, at the
bottom edge of map row N (default 98: y = 1316 mm), so that the kitchen's
pixels below it (the funnel into the door frame, rows 94–97) become a new room,
named "doorstep kitchen".  A bigger N gives a deeper strip.  `--undo` merges the
strip back into the kitchen (the merged room keeps the kitchen's id).

Runs where the robot is reachable: on the daemon's host, through
`docs/scripts/run-on-host.sh HOST docs/scripts/split-doorstep-kitchen.py ARG...`.
Dry run unless --send.  The robot must be idle (drying the mop counts).  Saves the map before any change
in the working directory (doorstep-backup-*.json).  If the kitchen does not
keep id 1 after the split (ids came out swapped on 2026-09-24, protocol.md,
"setAutoAreaData"), it merges the two parts back at once: room ids feed the
presets and the per-room figures.  Written for this house's map (2026-12-22).
"""

import argparse
import asyncio
import base64
import json
import time
from pathlib import Path

import yaml

from opentapovac import mapimg
from opentapovac.config import load_config, load_credentials
from opentapovac.robot import KasaRobot, RobotError

KITCHEN, HALL = 1, 5
NAME = "doorstep kitchen"
X0, X1 = 4250, 5450  # across the kitchen at rows 94–100, both ends in its walls (cols 110 and 134)
KITCHEN_PX = (118, 104)  # (col, row): surely kitchen, whatever the row
HALL_PX = (118, 88)  # surely hall
STRIP_PX = (118, 94)  # in the funnel, below any --row


def at(md, cr):
    return mapimg.pixels(md)[cr[1] * md["width"] + cr[0]]


def counts(md):
    raw = mapimg.pixels(md)
    return {v: raw.count(v) for v in sorted(set(raw)) if 0 < v < 127}


def room_entries(md):
    return [a for a in md["area_list"] if a.get("type") == "room"]


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--row", type=int, default=98, help="split at the bottom edge of this map row (95–104)")
    ap.add_argument(
        "--probe",
        type=int,
        metavar="LAST_ROW",
        help="try --row, then each row up to LAST_ROW, until the robot takes a split; then merge it back at once",
    )
    ap.add_argument("--undo", type=int, metavar="STRIP_ID", help="merge this room back into the kitchen")
    ap.add_argument("--send", action="store_true")
    ap.add_argument("--credentials", help="Tapo credentials YAML (user:, pass:), else the config's")
    args = ap.parse_args()
    last = args.probe if args.probe is not None else args.row
    # Not past 104: a deeper line puts KITCHEN_PX in the strip, and the split
    # would look as if it changed nothing.
    if not 95 <= args.row <= last <= 104:
        raise SystemExit("--row, --probe: 95–104 (the doorway funnel is rows 94–97, the kitchen widens from 98)")

    c = load_config()
    if args.credentials:
        d = yaml.safe_load(Path(args.credentials).read_text())
        user, password = d["user"], d["pass"]
    else:
        user, password = load_credentials(c)
    assert c.host, "no robot host in the config"
    robot = KasaRobot(c.host, user, password, c.port, c.timeout)
    try:
        vac = await robot.query("getVacStatus")
        if vac.get("status") not in (0, 5, 6, 16) or vac.get("err_status"):
            raise SystemExit(f"robot not idle: {vac}")
        info = await robot.query("getMapInfo")
        map_id = info["current_map_id"]
        locked = [m.get("map_locked") for m in info.get("map_list", []) if m.get("map_id") == map_id]
        print("map", map_id, "locked", locked)

        async def read():
            return await robot.query("getMapData", {"map_id": map_id, "type": 0})

        md = await read()
        backup = Path(f"doorstep-backup-{time.strftime('%Y%m%d-%H%M%S')}.json")
        backup.write_text(json.dumps(md))
        print("saved", backup)
        names = mapimg.room_names(md)
        print("rooms", names, counts(md))
        y = md["real_origin_coor"][1] + args.row * md["resolution"]
        if at(md, KITCHEN_PX) != KITCHEN or at(md, HALL_PX) != HALL:
            raise SystemExit(
                f"map not as expected: {at(md, KITCHEN_PX)} at {KITCHEN_PX}, {at(md, HALL_PX)} at {HALL_PX}"
            )

        if args.undo is not None:
            if args.undo in (KITCHEN, HALL) or args.undo not in counts(md):
                raise SystemExit(f"no strip room {args.undo}")
            print("plan: merge", KITCHEN, "+", args.undo, f"({names.get(args.undo)})")
            if not args.send:
                print("dry run")
                return
            print("merge ->", await merge(robot, map_id, KITCHEN, args.undo))
            md = await read()
            print("after", counts(md), "strip pixel now", at(md, STRIP_PX))
            return

        if at(md, STRIP_PX) != KITCHEN:
            raise SystemExit(f"the funnel is not kitchen ({at(md, STRIP_PX)} at {STRIP_PX}): undo the last split first")
        if args.probe is not None:
            await probe(robot, map_id, md, args.row, last, args.send)
            return
        print(f"plan: split {KITCHEN} along y = {y} from x {X0} to {X1} (bottom edge of row {args.row})")
        if not args.send:
            print("dry run")
            return
        before = set(counts(md))
        split = {"pixel": KITCHEN, "p1": [X0, y], "p2": [X1, y]}
        print(
            "split ->",
            await robot.query(
                "setAutoAreaData", {"map_id": map_id, "operation": "split", "extra": split, "auto_area_id": 1}
            ),
        )
        md = await read()
        Path(backup.stem + ".after-split.json").write_text(json.dumps(md))
        kitchen, strip = at(md, KITCHEN_PX), at(md, STRIP_PX)
        print("after split: kitchen side", kitchen, "strip side", strip, counts(md))
        if kitchen == strip:
            raise SystemExit("the split changed nothing")
        if kitchen != KITCHEN:
            print("ids came out swapped: merging back, kitchen first")
            print("merge ->", await merge(robot, map_id, strip, kitchen))
            md = await read()
            print("after merge", counts(md), "kitchen pixel", at(md, KITCHEN_PX))
            raise SystemExit("swapped ids; nothing kept")
        new = set(counts(md)) - before
        print("new room id(s)", new)
        old = {a["id"]: a for a in room_entries(json.loads(backup.read_text()))}
        rooms = []
        for a in room_entries(md):
            src = old.get(a["id"], {})
            entry = {**a, **{k: src[k] for k in ("name", "floor_material", "color", "label") if k in src}}
            if a["id"] == strip:
                entry["name"] = base64.b64encode(NAME.encode()).decode()
            rooms.append(entry)
        print(
            "setAreaInfo ->",
            await robot.query("setAreaInfo", {"map_id": map_id, "type_list": ["room"], "area_list": rooms}),
        )
        md = await read()
        print("names now", mapimg.room_names(md), counts(md))
    finally:
        await robot.close()


def strip_area(md, row):
    """Kitchen pixels below `row` between the line's ends (the doorway side), and their m²."""
    w, raw, ox, res = md["width"], mapimg.pixels(md), md["real_origin_coor"][0], md["resolution"]
    cols = range((X0 - ox) // res, (X1 - ox) // res + 1)
    n = sum(1 for i, v in enumerate(raw) if v == KITCHEN and i // w < row and i % w in cols)
    return n, n * md["resolution"] ** 2 / 1e6


async def split_at(robot, map_id, md, row):
    y = md["real_origin_coor"][1] + row * md["resolution"]
    split = {"pixel": KITCHEN, "p1": [X0, y], "p2": [X1, y]}
    return await robot.query(
        "setAutoAreaData", {"map_id": map_id, "operation": "split", "extra": split, "auto_area_id": 1}
    )


async def probe(robot, map_id, md, first, last, send):
    """Find the shallowest strip the robot takes; merge it back at once, so the map ends as it began."""
    before = counts(md)
    for row in range(first, last + 1):
        n, m2 = strip_area(md, row)
        print(f"row {row}: strip {n} px, {m2:.2f} m²", end=" ", flush=True)
        if not send:
            print("(dry run)")
            continue
        try:
            print("->", await split_at(robot, map_id, md, row))
        except RobotError as e:
            print("refused:", e)
            continue
        md2 = await robot.query("getMapData", {"map_id": map_id, "type": 0})
        kitchen, strip = at(md2, KITCHEN_PX), at(md2, STRIP_PX)
        if kitchen == strip:
            print("no change")
            continue
        print("taken: kitchen side", kitchen, "strip side", strip, counts(md2))
        keep, other = (KITCHEN, strip) if kitchen == KITCHEN else (strip, kitchen)
        print("merging back ->", await merge(robot, map_id, keep, other))
        md3 = await robot.query("getMapData", {"map_id": map_id, "type": 0})
        after = counts(md3)
        print("after merge", after, "OK" if after == before else f"NOT AS BEFORE ({before}): fix by hand")
        print(f"smallest strip taken: row {row}, {n} px, {m2:.2f} m²")
        return
    print("no split taken up to row", last)


async def merge(robot, map_id, keep, other):
    """The merged room keeps `pixel2`'s id: merge 2+5 gave room 5 (protocol.md)."""
    return await robot.query(
        "setAutoAreaData",
        {"map_id": map_id, "operation": "merge", "extra": {"pixel1": other, "pixel2": keep}, "auto_area_id": 1},
    )


asyncio.run(main())
