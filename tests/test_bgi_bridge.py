import json
import math
import os
import unittest
from pathlib import Path

try:
    from tests._fixtures import TempDirMixin, wp
except ImportError:
    from _fixtures import TempDirMixin, wp

from waypoint_pilot.bgi_bridge import (
    F_SPAM,
    BgiLogParser,
    BgiRunner,
    bgi_log_path,
    build_autopathing_route,
    build_script_group,
    write_hop_files,
)
from waypoint_pilot.hygiene import HygieneWatchdog
from waypoint_pilot.models import RunnerConfig


class AutoPathingTest(unittest.TestCase):
    def setUp(self):
        self.start = wp(1, 0, 0, 100, tp_x=2, tp_y=1)
        self.target = wp(2, 102, 1, 100, tp_x=100, tp_y=1, name="目标")

    def test_info_block(self):
        r = build_autopathing_route(self.start, self.target, route_name="hop")
        self.assertEqual(
            r["info"],
            {
                "name": "hop",
                "type": "collect",
                "version": "1.0",
                "bgi_version": "0.54.3",
                "description": "Auto-unlock 纳塔 1 -> 2",
                "map_name": "Teyvat",
                "map_match_method": "SIFT",
                "tags": [],
                "enable_monster_loot_split": False,
            },
        )
        self.assertEqual(build_autopathing_route(self.start, self.target)["info"]["name"], "wp_1_to_2")

    def test_positions_sequence(self):
        pos = build_autopathing_route(self.start, self.target)["positions"]
        # dist = 98 m -> ceil(98/35) = 3 segments -> 2 dash intermediates
        self.assertEqual([p["type"] for p in pos], ["teleport", "path", "path", "path", "target"])
        self.assertEqual([p["move_mode"] for p in pos], ["walk", "dash", "dash", "walk", "walk"])
        self.assertEqual([p["id"] for p in pos], [1, 2, 3, 4, 5])
        self.assertEqual(pos[0], {"id": 1, "x": 2.0, "y": 1.0, "type": "teleport", "move_mode": "walk",
                                  "action": "", "action_params": ""})
        self.assertEqual((pos[3]["x"], pos[3]["y"]), (100.0, 1.0))  # approach = target tranPosition
        self.assertEqual((pos[4]["x"], pos[4]["y"]), (102.0, 1.0))  # interaction = target position
        self.assertEqual(pos[4]["action"], "combat_script")
        self.assertEqual(pos[4]["action_params"], F_SPAM)
        for a, b in zip(pos[:3], pos[1:4]):
            self.assertLessEqual(math.hypot(b["x"] - a["x"], b["y"] - a["y"]), 35.0 + 1e-6)
        for p in pos[:4]:
            self.assertEqual((p["action"], p["action_params"]), ("", ""))

    def test_short_hop_has_no_dash(self):
        pos = build_autopathing_route(wp(1, 0, 0, 0), wp(2, 10, 0, 0))["positions"]
        self.assertEqual([p["type"] for p in pos], ["teleport", "path", "target"])

    def test_rounding(self):
        pos = build_autopathing_route(wp(1, 0.123456, 0, 0), wp(2, 1, 0, 0))["positions"]
        self.assertEqual(pos[0]["x"], 0.1235)


class ScriptGroupTest(unittest.TestCase):
    def test_structure(self):
        g = build_script_group("WaypointPilot", "WaypointPilot", ["a.json", "b.json"])
        self.assertEqual(g["index"], 99)
        self.assertEqual(g["name"], "WaypointPilot")
        pc = g["config"]["pathingConfig"]
        self.assertEqual(pc, {
            "autoRunEnabled": True,
            "mainAvatarIndex": "1",
            "autoFightEnabled": False,
            "soloTaskUseFightEnabled": False,
            "autoPickEnabled": True,
            "autoSkipEnabled": True,
            "onlyInTeleportRecover": False,
        })
        self.assertEqual([p["index"] for p in g["projects"]], [1, 2])
        self.assertEqual(g["projects"][1], {
            "name": "b.json",
            "folderName": "WaypointPilot",
            "jsScriptSettingsObject": None,
            "index": 2,
            "type": "Pathing",
            "status": "Enabled",
            "schedule": "Daily",
            "runNum": 1,
            "allowJsNotification": True,
            "allowJsHTTPHash": "",
        })
        self.assertEqual(build_script_group("g", "f", [], main_avatar_index=2)["config"]["pathingConfig"]["mainAvatarIndex"], "2")


LOG_LINES = [
    "[10:00:00.001] [INF] 开始执行地图追踪任务: wp_1_to_2",
    "[10:00:00.100] [INF] 开始传送",
    "[10:00:02.000] [INF] 传送完成",
    "[10:00:10.000] [WRN] 疑似卡死，尝试脱离...",
    "[10:00:20.000] [WRN] 当前获取焦点的窗口为: 微信",
    "[10:00:30.000] [WRN] 疑似卡死，尝试脱离...",
    "[10:00:40.000] [ERR] 卡死脱困超时！",
    "[10:00:41.000] [INF] 已到达路径点",
    "[10:00:42.000] [INF] 脚本执行结束: wp_1_to_2",
    '[10:00:43.000] [INF] 配置组 "WaypointPilot" 执行结束',
]


class BgiLogParserTest(TempDirMixin, unittest.TestCase):
    def test_feed_lines(self):
        p = BgiLogParser("WaypointPilot")
        s = p.feed_lines(LOG_LINES)
        self.assertTrue(s.task_started and s.teleport_started and s.teleport_completed)
        self.assertEqual(s.stuck_warnings, 2)
        self.assertTrue(s.stuck_timeout and s.arrived_target and s.script_finished and s.group_finished)
        self.assertEqual(s.focus_loss_count, 1)
        self.assertEqual(s.focus_windows, ["微信"])
        p.reset()
        self.assertEqual(p.state.stuck_warnings, 0)
        self.assertFalse(p.state.group_finished)

    def test_other_group_ignored_when_named(self):
        p = BgiLogParser("WaypointPilot")
        p.feed_lines(['配置组 "Other" 执行结束'])
        self.assertFalse(p.state.group_finished)
        g = BgiLogParser()
        g.feed_lines(['配置组 "Other" 执行结束'])
        self.assertTrue(g.state.group_finished)

    def test_feed_text_buffers_partial_lines(self):
        p = BgiLogParser()
        p.feed_text("x 疑似卡死，尝试")
        self.assertEqual(p.state.stuck_warnings, 0)
        p.feed_text("脱离...\n当前获取焦点的窗口为：资源管理器\n")
        self.assertEqual(p.state.stuck_warnings, 1)
        self.assertEqual(p.state.focus_windows, ["资源管理器"])

    def test_poll_file_incremental_with_chunked_utf8(self):
        log = Path(self.tmp) / "better-genshin-impact20261209.log"
        p = BgiLogParser("WaypointPilot")
        self.assertEqual(p.poll_file(log).lines_seen, 0)  # missing file is fine
        data = ("\r\n".join(LOG_LINES[:4]) + "\r\n").encode("utf-8")
        half = data.index("疑似".encode("utf-8")) + 2  # split inside a multibyte character
        log.write_bytes(data[:half])
        s = p.poll_file(log)
        self.assertTrue(s.teleport_completed)
        self.assertEqual(s.stuck_warnings, 0)
        with log.open("ab") as fh:
            fh.write(data[half:])
        self.assertEqual(p.poll_file(log).stuck_warnings, 1)
        self.assertEqual(p.poll_file(log).stuck_warnings, 1)  # no re-reading
        seen = p.state.lines_seen
        with log.open("ab") as fh:
            fh.write(("\n".join(LOG_LINES[4:]) + "\n").encode("utf-8"))
        s = p.poll_file(log)
        self.assertEqual(s.lines_seen, seen + len(LOG_LINES) - 4)
        self.assertEqual(s.stuck_warnings, 2)
        self.assertTrue(s.stuck_timeout and s.script_finished and s.group_finished)
        self.assertEqual(s.focus_loss_count, 1)

    def test_poll_file_handles_truncation(self):
        log = Path(self.tmp) / "b.log"
        log.write_text("\n".join(LOG_LINES) + "\n", encoding="utf-8")
        p = BgiLogParser()
        p.poll_file(log)
        p.reset(keep_offset=True)
        log.write_text("疑似卡死，尝试脱离...\n", encoding="utf-8")
        self.assertEqual(p.poll_file(log).stuck_warnings, 1)

    def test_log_path(self):
        import datetime as dt

        self.assertEqual(bgi_log_path("L", dt.date(2026, 12, 9)).name, "better-genshin-impact20261209.log")


class FakeExecutor:
    """Appends scripted log lines on every poll tick instead of launching BetterGI."""

    def __init__(self, log_path: Path, script: list[list[str]]):
        self.log_path = log_path
        self.script = list(script)
        self.running = False
        self.started = []
        self.stops = 0

    def start(self, group_name):
        self.started.append(group_name)
        self.running = True

    def tick(self, _sec):
        if self.script:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write("".join(l + "\n" for l in self.script.pop(0)))
        elif self.running:
            self.running = False

    def is_running(self):
        return self.running

    def stop(self):
        self.stops += 1
        self.running = False


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class BgiRunnerTest(TempDirMixin, unittest.TestCase):
    def _runner(self, script, **cfg):
        log = Path(self.tmp) / "bgi.log"
        log.write_text("old 疑似卡死，尝试脱离...\n", encoding="utf-8")  # pre-existing content must be skipped
        ex = FakeExecutor(log, script)
        clock = FakeClock()
        config = RunnerConfig(hygiene_interval_sec=12.0, **cfg)

        def sleep(sec):
            clock.t += sec
            ex.tick(sec)

        r = BgiRunner(config, HygieneWatchdog(config), executor=ex, user_dir=Path(self.tmp) / "User",
                      log_path_fn=lambda: log, sleep=sleep, clock=clock)
        return r, ex

    def test_success_path_writes_files(self):
        r, ex = self._runner([["开始执行地图追踪任务"], ["传送完成", "已到达路径点"], ["脚本执行结束", '配置组 "WaypointPilot" 执行结束']])
        res = r.run_hop(wp(1, 0, 0, 0), wp(2, 50, 0, 0))
        self.assertTrue(res.success)
        self.assertEqual((res.outcome, res.backend, res.start_id, res.target_id), ("unlocked", "bettergi", 1, 2))
        self.assertEqual(ex.started, ["WaypointPilot"])
        self.assertEqual(res.stuck_count, 0)
        route = Path(self.tmp) / "User" / "AutoPathing" / "WaypointPilot" / "wp_1_to_2.json"
        group = json.loads((Path(self.tmp) / "User" / "ScriptGroup" / "WaypointPilot.json").read_text(encoding="utf-8"))
        self.assertTrue(route.exists())
        self.assertEqual(group["projects"][0]["name"], "wp_1_to_2.json")

    def test_stuck_abort_stops_bgi(self):
        r, ex = self._runner([["疑似卡死，尝试脱离..."] * 3, ["已到达路径点"]])
        res = r.run_hop(wp(1, 0, 0, 0), wp(2, 50, 0, 0))
        self.assertFalse(res.success)
        self.assertEqual(res.outcome, "stuck_abort")
        self.assertEqual(res.stuck_count, 3)
        self.assertGreaterEqual(ex.stops, 1)

    def test_wall_clock_timeout(self):
        r, ex = self._runner([["开始传送"]] * 20, hop_timeout_sec=30.0)
        res = r.run_hop(wp(1, 0, 0, 0), wp(2, 50, 0, 0))
        self.assertEqual(res.outcome, "timeout")
        self.assertAlmostEqual(res.elapsed_sec, 36.0)

    def test_finished_without_arrival_is_error(self):
        r, _ = self._runner([["脚本执行结束"]])
        res = r.run_hop(wp(1, 0, 0, 0), wp(2, 50, 0, 0))
        self.assertEqual((res.success, res.outcome), (False, "error"))

    def test_write_hop_files(self):
        route, group = write_hop_files(os.path.join(self.tmp, "U"), RunnerConfig(), wp(1, 0, 0, 0), wp(2, 5, 0, 0))
        self.assertEqual(json.loads(route.read_text(encoding="utf-8"))["info"]["type"], "collect")
        self.assertEqual(group.name, "WaypointPilot.json")


if __name__ == "__main__":
    unittest.main()
