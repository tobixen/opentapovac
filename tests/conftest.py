import asyncio
import base64
import struct
from pathlib import Path

import lz4.block
import pytest

from opentapovac.config import Config
from opentapovac.events import EventLog
from opentapovac.robot import Robot, RobotError

FIXTURES = Path(__file__).parent / "fixtures"
PAYLOADS = Path(__file__).parent.parent / "docs" / "payloads"


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def make_map(width=20, height=10, rooms=None, **extra) -> dict:
    """A small synthetic getMapData reply: left half room 1, right half room 6."""
    raw = bytearray()
    for _y in range(height):
        raw += bytes([1] * (width // 2) + [6] * (width - width // 2))
    rooms = (
        rooms
        if rooms is not None
        else [
            {"id": 1, "type": "room", "name": b64("kjøkken")},
            {"id": 6, "type": "room"},
            {"id": 3, "type": "room", "name": b64("stairs")},
            {"id": 301, "type": "forbid", "vertexs": [[0, 0], [100, 0], [100, 100], [0, 100]]},
        ]
    )
    d = {
        "map_id": 42,
        "width": width,
        "height": height,
        "resolution": 50,
        "pix_len": len(raw),
        "map_data": base64.b64encode(lz4.block.compress(bytes(raw), store_size=False)).decode(),
        "area_list": rooms,
        "real_origin_coor": [0, 0, 0],
        "real_charge_coor": [100, 100, 0],
        "real_vac_coor": [0, 0, 0],
    }
    d.update(extra)
    return d


def path_reply(path_id, raw, start=0) -> dict:
    """A getPathData reply over the robot-side point list `raw` (header entry included), from `start`."""
    buf = b"".join(struct.pack(">hh", *p) for p in raw[start:])
    packed = lz4.block.compress(buf, store_size=False)
    return {
        "path_id": path_id,
        "start_pos": start,
        "point_counts": len(raw) - start,
        "total_points": len(raw),
        "pos_len": len(buf),
        "pos_lz4len": len(packed),
        "pos_array": base64.b64encode(packed).decode(),
    }


def record(ts, minutes=18, area=11, **kw) -> dict:
    return {"timestamp": ts, "clean_time": minutes, "clean_area": area, "error": 0, "wash_times": 1, **kw}


def vac(status, *errors):
    return {"status": status, "err_status": list(errors)}


class FakeRobot(Robot):
    """Scripted robot: getVacStatus replies are taken from `statuses` in turn."""

    def __init__(self, statuses=(16,), fail=None, map_info=None, map_data=None):
        super().__init__()
        self.statuses = [s if isinstance(s, dict) else vac(s) for s in statuses]
        self.sent = []
        #: how many scripted statuses were left at each runCleanTask: when it was sent
        self.left_at_sends = []
        self.fail = fail or {}
        self.map_info_reply = map_info or {
            "current_map_id": 42,
            "auto_change_map": False,
            "map_list": [{"map_id": 42, "map_locked": 1}],
        }
        self.map_data_reply = map_data or make_map()
        #: getMapData per map id, for a robot with several maps; `map_data_reply` for the rest
        self.map_data_replies = {}
        self.takes_map_switch = True
        #: (path_id, robot-side points incl. the header entry), or None: getPathData fails
        self.path = None
        self.path_calls = []
        self.records = []
        #: appended to `records` when a run is sent
        self.next_record = None
        self.clean_info_reply = {"clean_time": 5, "clean_area": 3, "clean_percent": 20}
        #: getMopState, None: no answer (a run's passes unknown); a callable is asked on each call
        self.mop = None
        #: getCleanStatus.is_relocating; a callable is asked on each call
        self.relocating = False
        self.battery_pct = 88
        self.clean_water = 0
        #: getDeviceTime and getDoNotDisturb: the right offset, quiet hours off
        self.device_time_reply = {"timestamp": 1790000000, "time_diff": 120, "region": "Europe/Oslo"}
        self.dnd_reply = {"do_not_disturb": False, "s_min": 1320, "e_min": 480}

    async def _raw(self, method, params):
        if method in self.fail:
            raise RobotError(self.fail[method])
        if method == "getVacStatus":
            return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        if method == "getCleanStatus":
            reloc = self.relocating() if callable(self.relocating) else self.relocating
            return {"is_relocating": reloc, "is_mapping": False}
        if method == "getBatteryInfo":
            return {"battery_percentage": self.battery_pct}
        if method == "getBaseStatus":
            return {"clean_water": self.clean_water}
        if method == "getDeviceTime":
            return dict(self.device_time_reply)
        if method == "getDoNotDisturb":
            return dict(self.dnd_reply)
        if method == "getMapInfo":
            return self.map_info_reply
        if method == "getMapData":
            return self.map_data_replies.get(params["map_id"], self.map_data_reply)
        if method == "getPathData":
            if self.path is None:
                raise RobotError("no path")
            self.path_calls.append(params["start_pos"])
            path = self.path() if callable(self.path) else self.path
            return path_reply(*path, params["start_pos"])
        if method == "getCleanInfo":
            return dict(self.clean_info_reply)
        if method == "getMopState":
            return {"mop_state": self.mop() if callable(self.mop) else self.mop}
        if method == "getCleanRecords":
            return {"record_list": list(self.records)}
        if method == "runCleanTask":
            self.left_at_sends.append(len(self.statuses))
        if method == "runCleanTask" and params.get("clean_on") and self.next_record:
            nxt = self.next_record
            self.records.append(nxt() if callable(nxt) else nxt)
        if method == "setMapInfo" and "current_map_id" in params and self.takes_map_switch:
            self.map_info_reply = {**self.map_info_reply, "current_map_id": params["current_map_id"]}
        self.sent.append((method, params))
        return None


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.t += s
        await asyncio.sleep(0)  # let other tasks run, like a real sleep


@pytest.fixture
def config(tmp_path):
    return Config.from_dict(
        {
            "rooms": {
                "kjøkken": {"aliases": ["kitchen"]},
                6: {"aliases": ["outer hall"]},
                "stairs": {"forbidden": True},
            },
            "presets": [{"label": "Kitchen + outer hall", "rooms": ["kjøkken", 6]}],
            "cache_dir": str(tmp_path / "cache"),
            "state_dir": str(tmp_path / "state"),
            "timezone": "Europe/Oslo",
        }
    )


@pytest.fixture
def events(config):
    return EventLog(config.events_file, config.timezone)
