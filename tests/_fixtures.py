"""Shared synthetic tp.json fixtures."""

import json
import os
import tempfile

from waypoint_pilot.models import Waypoint

NATLAN = "纳塔"


def pt(pid, ptype, y, h, x, name=None, country=NATLAN, tran=None):
    p = {
        "id": pid,
        "type": ptype,
        "name": name or f"{ptype}-{pid}",
        "country": country,
        "areas": ["测试区"],
        "position": [y, h, x],  # BetterGI: [north_south_y, elevation_h, east_west_x]
    }
    if tran is not None:
        p["tranPosition"] = tran
    return p


def sample_tp() -> dict:
    return {
        "language": "zh-Hans",
        "version": "0.67.0",
        "data": [
            {
                "mapName": "Teyvat",
                "points": [
                    pt(1, "Goddess", 0, 100, 0, name="七天神像-甲"),
                    pt(2, "Goddess", 2000, 40, 2000, name="七天神像-乙"),
                    pt(10, "TeleportWaypoint", 0, 100, 100, tran=[5.0, 101.0, 98.0]),
                    pt(11, "TeleportWaypoint", 100, 120, 100),
                    pt(12, "TeleportWaypoint", -150, 60, 0),
                    pt(13, "TeleportWaypoint", 2050, 45, 2050),
                    pt(50, "Domain", 10, 10, 10),
                    pt(99, "TeleportWaypoint", 0, 0, 0, country="蒙德"),
                ],
            },
            {"mapName": "Enkanomiya", "points": [pt(500, "TeleportWaypoint", 1, 2, 3)]},
        ],
    }


def write_tp(dirpath: str, tp: dict | None = None) -> str:
    path = os.path.join(dirpath, "tp.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(tp or sample_tp(), fh, ensure_ascii=False)
    return path


def wp(pid, x, y, h, ptype="TeleportWaypoint", name=None, tp_x=None, tp_y=None, tp_h=None, country=NATLAN):
    return Waypoint(
        id=pid,
        type=ptype,
        name=name or f"wp{pid}",
        country=country,
        areas=[],
        x=float(x),
        y=float(y),
        h=float(h),
        tp_x=float(x if tp_x is None else tp_x),
        tp_y=float(y if tp_y is None else tp_y),
        tp_h=float(h if tp_h is None else tp_h),
    )


class TempDirMixin:
    def setUp(self):  # noqa: D401
        self._td = tempfile.TemporaryDirectory()
        self.tmp = self._td.name

    def tearDown(self):
        self._td.cleanup()
