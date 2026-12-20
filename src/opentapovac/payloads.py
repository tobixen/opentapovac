"""THE table from clean settings to `runCleanTask` payloads.

Checked against the payloads sent to a real robot, `docs/payloads/`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: mode name -> `clean_type` (app `RobotParamValue.CleanType`); 4 is "AI", not offered
MODES = {"vac_and_mop": 0, "mop": 1, "vac": 2, "vac_then_mop": 3}

MODE_LABELS = {"vac": "vacuum", "mop": "mop", "vac_and_mop": "vacuum and mop", "vac_then_mop": "vacuum then mop"}

#: what the app sends to stop a run: `RobotRunCleanTaskParams` defaults with `clean_on` false
STOP = {
    "clean_on": False,
    "support_continue": True,
    "start_type": 1,
    "clean_mode": 0,
    "force_clean": False,
    "is_custom": False,
    "clean_order": True,
    "dust_collection": True,
}

#: `setRobotPause`, from the app's start/pause button (`RobotPause`)
PAUSE = {"pause": True}
RESUME = {"pause": False}

#: `setSwitchCharge`, from the app (`RobotGotoChargeStatus`); works (2026-09-28)
HOME = {"switch_charge": True}


def map_payload(map_id: int) -> dict[str, Any]:
    """`setMapInfo` making a map the current one, from the app."""
    return {"current_map_id": map_id}


def lock_payload(map_id: int) -> dict[str, Any]:
    """`setMapInfo` locking a map against being overwritten (docs/protocol.md)."""
    return {"map_list": [{"map_id": map_id, "map_locked": True}]}


def goto_payload(x: int, y: int) -> dict[str, Any]:
    """`gotoPoint`, from the app (`GotoPointParams`): a point in the mm frame of `getMapData`."""
    return {"switch": True, "point": [x, y]}


#: water levels 0 (off) to 3 (app `RobotParamValue.CisternLevel`)
WATER_MAX = 3
#: the second mop runs of a thorough cleaning: the floor and the mop are wet already
WATER_DAMP = 0


@dataclass(frozen=True)
class Settings:
    mode: str = "vac_then_mop"
    suction: int = 2
    water: int = 2
    passes: int = 1

    def __post_init__(self) -> None:
        if self.mode not in MODES:
            raise ValueError(f"unknown mode {self.mode!r}, expected one of {', '.join(MODES)}")


def area_item(room_id: int, s: Settings) -> dict[str, Any]:
    return {
        "id": room_id,
        "type": "room",
        "clean_number": s.passes,
        "suction": s.suction,
        "cistern": s.water,
        "clean_type": MODES[s.mode],
        "density": 1,
    }


def run_payload(rooms: list[tuple[int, Settings]]) -> dict[str, Any]:
    """One run over `rooms`, cleaned in list order, each with its own settings."""
    return {
        "clean_on": True,
        "support_continue": True,
        "start_type": 1,
        "clean_mode": 3,
        "force_clean": False,
        "is_custom": True,
        "clean_order": True,
        "dust_collection": True,
        "area_list": [area_item(rid, s) for rid, s in rooms],
    }
