import contextlib
import io
import json
import os
import subprocess
import sys
import unittest
from unittest import mock
from pathlib import Path

try:
    from tests._fixtures import TempDirMixin, wp, write_tp
except ImportError:
    from _fixtures import TempDirMixin, wp, write_tp

from waypoint_pilot import cli
from waypoint_pilot.bgi_bridge import BgiLogState
from waypoint_pilot.hygiene import HygieneWatchdog, is_portrait_greyscale
from waypoint_pilot.lumine2_fallback import (
    Lumine2Runner,
    analyze_lumine2_jsonl,
    build_lumine2_command,
    check_relay_health,
)
from waypoint_pilot.models import HopResult, PilotState, RunnerConfig
from waypoint_pilot.supervisor import DryRunBgiRunner, WaypointSupervisor

SRC = str(Path(__file__).resolve().parents[1] / "src")


class HygieneWatchdogTest(unittest.TestCase):
    def setUp(self):
        self.cfg = RunnerConfig(max_stuck_warnings=3, hop_timeout_sec=95.0)
        self.w = HygieneWatchdog(self.cfg, clock=lambda: 123.0)

    def check(self, elapsed=10.0, **kw):
        state_kw = {k: kw.pop(k) for k in list(kw) if hasattr(BgiLogState, k)}
        return self.w.check_step(BgiLogState(**state_kw), elapsed, 7, **kw)

    def test_ok(self):
        ev = self.check()
        self.assertEqual((ev.kind, ev.action, ev.timestamp), ("ok", "continue", 123.0))
        self.assertFalse(ev.should_abort)

    def test_max_stuck_warnings_abort(self):
        self.assertEqual(self.check(stuck_warnings=2).kind, "ok")
        ev = self.check(stuck_warnings=3)
        self.assertEqual((ev.kind, ev.action), ("stuck_warning", "abort_hop"))
        self.assertEqual(self.check(stuck_warnings=3, arrived_target=True).kind, "ok")

    def test_stuck_timeout_immediate_abort(self):
        ev = self.check(elapsed=1.0, stuck_timeout=True)
        self.assertEqual((ev.kind, ev.action), ("stuck_timeout", "abort_hop"))

    def test_hop_timeout(self):
        self.assertEqual(self.check(elapsed=95.0).kind, "ok")
        ev = self.check(elapsed=95.1)
        self.assertEqual((ev.kind, ev.action), ("hop_timeout", "abort_hop"))

    def test_slot1_ko_revive(self):
        ev = self.check(is_slot1_ko=True, stuck_timeout=True)
        self.assertEqual((ev.kind, ev.action), ("slot1_ko", "abort_and_revive"))

    def test_mutual_exclusion_has_top_priority(self):
        ev = self.check(other_agent_running=True, is_slot1_ko=True, stuck_timeout=True)
        self.assertEqual((ev.kind, ev.action), ("mutual_exclusion", "abort_hop"))

    def test_focus_lost(self):
        self.assertEqual(self.check(is_game_focused=False).kind, "focus_lost")
        self.assertEqual(self.check(focus_loss_count=5).kind, "focus_lost")
        self.assertEqual(self.check(focus_loss_count=5, arrived_target=True).kind, "ok")
        self.assertEqual(self.check(is_game_focused=None).kind, "ok")

    def test_poll_uses_probes(self):
        w = HygieneWatchdog(self.cfg, ko_probe=lambda: True)
        self.assertEqual(w.poll(BgiLogState(), 1.0, 1).kind, "slot1_ko")
        w = HygieneWatchdog(self.cfg, mutex_probe=lambda: True)
        self.assertEqual(w.poll(BgiLogState(), 1.0, 1).kind, "mutual_exclusion")

    def test_portrait_helper_never_crashes(self):
        self.assertIn(is_portrait_greyscale("/nonexistent/portrait.png"), (None, False, True))


def _row(keys=(), latency=100, status="ok", thought="sprinting", executed=True, as_string=False):
    action = [[[5, 0, 0], list(keys)], [[0, 0, 0], []]]
    return {
        "step": 1,
        "inference_status": status,
        "inference_latency_ms": latency,
        "thought": thought,
        "executed": executed,
        "action_string": json.dumps(action) if as_string else action,
    }


class Lumine2Test(TempDirMixin, unittest.TestCase):
    def write_rows(self, rows, tail=""):
        path = Path(self.tmp) / "exec.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in rows) + tail, encoding="utf-8")
        return path

    def test_menu_drift_detected(self):
        rows = [_row(["f1"]), _row(["w", "g"]), _row(["shift"]), _row(["g"]), _row(["w"])]
        stats = analyze_lumine2_jsonl(self.write_rows(rows, tail='{"step": 9, "inference_'), drift_threshold=3)
        self.assertTrue(stats["menu_drift"])
        self.assertEqual(stats["menu_key_hits"], {"f1": 1, "g": 2})
        self.assertEqual(stats["menu_drift_keys"], ["f1", "g"])
        self.assertEqual(stats["corrupt_lines"], 1)
        self.assertEqual(stats["total_rows"], 5)

    def test_no_drift_below_threshold_and_thought_keywords(self):
        stats = analyze_lumine2_jsonl(self.write_rows([_row(["g"]), _row(["w"])]))
        self.assertFalse(stats["menu_drift"])
        stats = analyze_lumine2_jsonl(self.write_rows([_row(thought="I should open the map"), _row(["g", "j"])]))
        self.assertEqual(stats["menu_count"], 3)
        self.assertTrue(stats["menu_drift"])

    def test_latency_and_key_slices(self):
        rows = [
            _row(["w"], latency=100),
            _row(["w", "shift"], latency=200, as_string=True),
            _row([], latency=300, executed=False),
            _row(["e"], latency=400, status="error"),
            _row(["w"], latency=500),
        ]
        stats = analyze_lumine2_jsonl(self.write_rows(rows))
        self.assertEqual(stats["latency_ms"], {"min": 100.0, "median": 300.0, "p95": 500.0, "max": 500.0})
        self.assertEqual(stats["total_slices"], 10)
        self.assertEqual(stats["key_slices"], 4)
        self.assertEqual(stats["key_counts"], {"w": 3, "shift": 1, "e": 1})
        self.assertEqual(stats["executed"], 4)
        self.assertEqual(stats["errors"], 1)
        self.assertFalse(stats["menu_drift"])

    def test_missing_file(self):
        stats = analyze_lumine2_jsonl(Path(self.tmp) / "none.jsonl")
        self.assertEqual(stats["total_rows"], 0)
        self.assertIsNone(stats["latency_ms"]["p95"])

    def test_command_is_bounded(self):
        cfg = RunnerConfig(lumine2_script_path="start-lumine2.ps1")
        cmd = build_lumine2_command(cfg, wp(5, 1, 2, 3, name="目标"), "north-east", "x.jsonl")
        self.assertEqual(cmd[5], "start-lumine2.ps1")
        for flag, val in {"-Game": "genshin_impact_cn", "-ProcessName": "YuanShen.exe", "-FrameSize": "960x540",
                          "-UserMousePauseMs": "1500", "-StartDelay": "3", "-MaxSteps": "220",
                          "-ExecutionDataPath": "x.jsonl"}.items():
            self.assertEqual(cmd[cmd.index(flag) + 1], val)
        instr = cmd[cmd.index("-Instruction") + 1]
        for token in ("Yelan", "press 1", "E", "F1", "Tab", "north-east", "目标"):
            self.assertIn(token, instr)

    def test_relay_health_parsing(self):
        class Resp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        class Opener:
            def __init__(self, body):
                self.body = body

            def open(self, url, timeout):
                if isinstance(self.body, Exception):
                    raise self.body
                return Resp(json.dumps(self.body).encode())

        url = "http://relay.invalid/health"
        self.assertTrue(check_relay_health(url, opener=Opener({"status": "ok", "busy": False}))["ok"])
        self.assertFalse(check_relay_health(url, opener=Opener({"status": "ok", "busy": True}))["ok"])
        self.assertIn("not configured", check_relay_health("")["error"])
        bad = check_relay_health(url, opener=Opener(OSError("refused")))
        self.assertFalse(bad["ok"])
        self.assertIn("refused", bad["error"])

    def test_runner_timeout_and_unhealthy(self):
        self.assertIn("not configured", Lumine2Runner(RunnerConfig()).rescue(wp(5, 0, 0, 0)).details)
        cfg = RunnerConfig(lumine2_script_path="start-lumine2.ps1")
        seen = {}

        def ex(cmd, timeout):
            seen["timeout"] = timeout
            return None, True

        r = Lumine2Runner(cfg, executor=ex, health_fn=lambda: {"ok": True}, execution_dir=self.tmp)
        res = r.rescue(wp(5, 0, 0, 0))
        self.assertEqual((res.outcome, res.backend, seen["timeout"]), ("timeout", "lumine2", 60.0))
        r = Lumine2Runner(cfg, executor=ex, health_fn=lambda: {"ok": False, "error": "busy"})
        self.assertEqual(r.rescue(wp(5, 0, 0, 0)).outcome, "error")
        self.assertEqual(r.calls, 0)


# --- supervisor -----------------------------------------------------------
class ScriptedBgi:
    """Fake BGI runner: outcomes keyed by (start_id, target_id); default success."""

    def __init__(self, outcomes=None, running=False):
        self.outcomes = outcomes or {}
        self.calls = []
        self.running = running
        self.stops = 0

    def run_hop(self, start, target):
        self.calls.append((start.id, target.id))
        outcome = self.outcomes.get((start.id, target.id), "unlocked")
        return HopResult(outcome == "unlocked", outcome, "bettergi", start.id, target.id, 12.0,
                         stuck_count=3 if outcome == "stuck_abort" else 0)

    def is_running(self):
        return self.running

    def stop(self):
        self.stops += 1
        self.running = False


class FakeLumine:
    def __init__(self, outcome="unlocked", bgi=None):
        self.outcome = outcome
        self.bgi = bgi
        self.calls = []

    def rescue(self, target, direction_hint=""):
        self.calls.append((target.id, self.bgi.is_running() if self.bgi else None))
        return HopResult(self.outcome == "unlocked", self.outcome, "lumine2", None, target.id, 30.0,
                         menu_drift_keys=["g"] if self.outcome == "lumine2_menu_drift" else [])


def three_starts():
    # Target 100 at h=100; starts ranked by elevation-aware cost: 2 (flat, 120 m), 3 (flat, 200 m), 1 (cliff +80 m)
    wps = [wp(1, 50, 0, 20), wp(2, 120, 0, 100), wp(3, 0, 200, 100), wp(100, 0, 0, 100, name="悬崖锚点")]
    return {w.id: w for w in wps}


class SupervisorTest(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.state_path = os.path.join(self.tmp, "sub", "state.json")

    def sup(self, bgi, lumine=None, enable_lumine2=False, **kw):
        cfg = RunnerConfig(top_k=3, enable_lumine2=enable_lumine2)
        return WaypointSupervisor(cfg, three_starts(), state=PilotState(unlocked_ids=[1, 2, 3]),
                                  state_path=self.state_path, bgi_runner=bgi, lumine2_runner=lumine, **kw)

    def test_stuck_then_second_start_succeeds_and_persists(self):
        bgi = ScriptedBgi({(2, 100): "stuck_abort"})
        summary = self.sup(bgi).run()
        self.assertEqual(bgi.calls, [(2, 100), (3, 100)])
        self.assertEqual(summary, [{"target_id": 100, "name": "悬崖锚点", "unlocked": True, "status": "unlocked"}])
        saved = PilotState.load(self.state_path)
        self.assertIn(100, saved.unlocked_ids)
        self.assertEqual(saved.failed_hops, {"100": [2]})
        self.assertEqual([h["outcome"] for h in saved.history], ["stuck_abort", "unlocked"])

    def test_ko_triggers_revive(self):
        revived = []
        bgi = ScriptedBgi({(2, 100): "ko_abort"})
        self.sup(bgi, revive_handler=lambda: revived.append(1)).run()
        self.assertEqual(revived, [1])
        self.assertEqual(bgi.calls, [(2, 100), (3, 100)])

    def test_unlock_probe_overrides_runner(self):
        bgi = ScriptedBgi()
        sup = self.sup(bgi, unlock_probe=lambda t: False)
        sup.run()
        self.assertEqual(len(bgi.calls), 3)
        self.assertEqual(sup.state.quest_locked_ids, [100])

    def test_exhausted_top_k_lumine2_unlocks_with_mutual_exclusion(self):
        bgi = ScriptedBgi({(i, 100): "stuck_abort" for i in (1, 2, 3)}, running=True)
        lum = FakeLumine("unlocked", bgi=bgi)
        sup = self.sup(bgi, lum, enable_lumine2=True)
        sup.run()
        self.assertEqual(len(bgi.calls), 3)
        self.assertEqual(bgi.stops, 1)
        self.assertEqual(lum.calls, [(100, False)])  # BetterGI was stopped before Lumine 2 ran
        saved = PilotState.load(self.state_path)
        self.assertIn(100, saved.unlocked_ids)
        self.assertEqual(saved.quest_locked_ids, [])
        self.assertEqual(saved.history[-1]["backend"], "lumine2")

    def test_lumine2_menu_drift_trips_circuit_breaker(self):
        bgi = ScriptedBgi({(i, 100): "timeout" for i in (1, 2, 3)})
        lum = FakeLumine("lumine2_menu_drift")
        self.sup(bgi, lum, enable_lumine2=True).run()
        saved = PilotState.load(self.state_path)
        self.assertEqual(saved.quest_locked_ids, [100])
        self.assertEqual(sorted(saved.failed_hops["100"]), [1, 2, 3])
        self.assertIn("drift=g", saved.history[-1]["notes"])

    def test_lumine2_disabled_goes_straight_to_quest_locked(self):
        bgi = ScriptedBgi({(i, 100): "error" for i in (1, 2, 3)})
        lum = FakeLumine()
        self.sup(bgi, lum, enable_lumine2=False).run()
        self.assertEqual(lum.calls, [])
        self.assertEqual(PilotState.load(self.state_path).quest_locked_ids, [100])

    def test_lumine2_skipped_if_bgi_cannot_be_stopped(self):
        class Stubborn(ScriptedBgi):
            def stop(self):
                self.stops += 1

        bgi = Stubborn({(i, 100): "error" for i in (1, 2, 3)}, running=True)
        lum = FakeLumine()
        self.sup(bgi, lum, enable_lumine2=True).run()
        self.assertEqual(lum.calls, [])
        saved = PilotState.load(self.state_path)
        self.assertIn("mutual_exclusion", saved.history[-1]["reason"])
        self.assertEqual(saved.quest_locked_ids, [100])

    def test_resume_skips_unlocked_and_quest_locked(self):
        tp = write_tp(self.tmp)
        from waypoint_pilot.planner import load_waypoints

        wps = load_waypoints(tp, country="纳塔")
        PilotState(unlocked_ids=[1, 2, 10], quest_locked_ids=[11]).save(self.state_path)
        bgi = ScriptedBgi()
        sup = WaypointSupervisor(RunnerConfig(), wps, state_path=self.state_path, bgi_runner=bgi)
        summary = sup.run()
        self.assertEqual(sorted(s["target_id"] for s in summary), [12, 13])
        self.assertFalse({t for _, t in bgi.calls} & {1, 2, 10, 11})
        saved = PilotState.load(self.state_path)
        self.assertEqual(sorted(saved.unlocked_ids), [1, 2, 10, 12, 13])
        self.assertEqual(saved.quest_locked_ids, [11])
        self.assertEqual(WaypointSupervisor(RunnerConfig(), wps, state_path=self.state_path, bgi_runner=bgi).run(), [])

    def test_empty_state_seeds_statue_roots_and_max_targets(self):
        wps = three_starts()
        wps[1] = wp(1, 50, 0, 20, ptype="Goddess")
        bgi = DryRunBgiRunner()
        sup = WaypointSupervisor(RunnerConfig(), wps, state_path=self.state_path, bgi_runner=bgi)
        summary = sup.run(max_targets=1)
        self.assertEqual(len(summary), 1)
        self.assertIn(1, sup.state.unlocked_ids)

    def test_dry_run_runner_is_deterministic(self):
        r = DryRunBgiRunner(cliff_dh=60)
        self.assertEqual(r.run_hop(wp(1, 0, 0, 0), wp(2, 70, 0, 61)).outcome, "stuck_abort")
        self.assertEqual(r.run_hop(wp(1, 0, 0, 0), wp(2, 70, 0, 60)).outcome, "dry_run_ok")

    def test_state_roundtrip(self):
        s = PilotState(unlocked_ids=[3, 1, 3], quest_locked_ids=[9])
        s.record_failed_hop(9, 1)
        s.add_history(9, 1, "bettergi", "stuck_abort", "x", 1.23456, "n")
        s.save(self.state_path)
        raw = json.loads(Path(self.state_path).read_text(encoding="utf-8"))
        self.assertEqual(raw["unlocked_ids"], [3, 1])
        loaded = PilotState.load(self.state_path)
        self.assertEqual(loaded.failed_starts_for(9), {1})
        self.assertEqual(loaded.history[0]["elapsed_sec"], 1.235)
        self.assertEqual(loaded.status_of(9), "quest_locked")
        self.assertEqual(loaded.status_of(42), "pending")


class CliTest(TempDirMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        # Isolate from any local waypoint_pilot.json / WAYPOINT_PILOT_* settings on the dev box.
        self._cwd = os.getcwd()
        os.chdir(self.tmp)
        self._env = mock.patch.dict(os.environ, {k: v for k, v in os.environ.items()
                                                 if not k.startswith("WAYPOINT_PILOT_")}, clear=True)
        self._env.start()

    def tearDown(self):
        self._env.stop()
        os.chdir(self._cwd)
        super().tearDown()

    def call(self, *argv):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli.main(list(argv))
        return rc, buf.getvalue()

    def test_plan(self):
        tp = write_tp(self.tmp)
        rc, out = self.call("plan", "--tp-path", tp, "--country", "纳塔", "--top-k", "2")
        self.assertEqual(rc, 0)
        self.assertIn("statues=2 waypoints=4", out)
        self.assertIn("dH=", out)
        self.assertIn("cost=", out)

    def test_run_dry_run_then_status(self):
        tp = write_tp(self.tmp)
        state = os.path.join(self.tmp, "scratch_state.json")
        rc, out = self.call("run", "--tp-path", tp, "--country", "纳塔", "--dry-run", "--max-targets", "3",
                            "--state-path", state)
        self.assertEqual(rc, 0)
        self.assertIn("attempted=3", out)
        saved = PilotState.load(state)
        self.assertEqual(len(saved.unlocked_ids) + len(saved.quest_locked_ids), 2 + 3)
        rc, out = self.call("status", "--state-path", state, "--tp-path", tp)
        self.assertEqual(rc, 0)
        self.assertIn("pending=1", out)

    def test_run_dry_run_with_lumine2(self):
        tp = write_tp(self.tmp)
        state = os.path.join(self.tmp, "s.json")
        rc, _ = self.call("run", "--tp-path", tp, "--dry-run", "--enable-lumine2", "--state-path", state)
        self.assertEqual(rc, 0)

    def test_live_refuses_without_windows_paths(self):
        tp = write_tp(self.tmp)
        missing = os.path.join(self.tmp, "missing")
        self.assertIn("bgi_exe_path is not configured", cli._live_preflight(RunnerConfig(tp_path=tp)))
        problems = cli._live_preflight(RunnerConfig(tp_path=tp, bgi_exe_path=os.path.join(missing, "BetterGI.exe")))
        self.assertTrue(any("BetterGI not found" in p for p in problems))
        self.assertTrue(any("log dir not found" in p for p in problems))
        # Force the preflight to fail even on a real Windows+BetterGI box so tests never go live.
        with mock.patch.object(cli, "_live_preflight", return_value=["BetterGI not found: x"]):
            rc, out = self.call("run", "--tp-path", tp, "--live", "--state-path", os.path.join(self.tmp, "s.json"))
        self.assertEqual(rc, 2)
        self.assertIn("refusing to start --live", out)

    def test_missing_tp_path(self):
        rc, out = self.call("plan", "--tp-path", os.path.join(self.tmp, "nope.json"))
        self.assertEqual(rc, 2)
        rc, out = self.call("plan")
        self.assertEqual(rc, 2)
        self.assertIn("not configured", out)

    def test_config_file_and_env(self):
        tp = write_tp(self.tmp)
        Path("waypoint_pilot.json").write_text(json.dumps({"tp_path": tp, "top_k": 1}), encoding="utf-8")
        rc, out = self.call("plan", "--country", "纳塔")
        self.assertEqual(rc, 0)
        self.assertEqual(out.count("<-"), 4)  # top_k=1 from the auto-discovered config file
        with mock.patch.dict(os.environ, {"WAYPOINT_PILOT_TOP_K": "2"}):
            rc, out = self.call("plan", "--country", "纳塔")
        self.assertGreater(out.count("<-"), 4)
        rc, out = self.call("plan", "--config", "nope.json")
        self.assertEqual(rc, 2)
        self.assertIn("config file not found", out)

    def test_subprocess_module_entrypoint(self):
        tp = write_tp(self.tmp)
        env = dict(os.environ, PYTHONPATH=SRC + os.pathsep + os.environ.get("PYTHONPATH", ""), PYTHONIOENCODING="utf-8")
        for argv in (["plan", "--tp-path", tp, "--country", "纳塔"],
                     ["run", "--tp-path", tp, "--country", "纳塔", "--dry-run", "--max-targets", "3",
                      "--state-path", os.path.join(self.tmp, "st.json")]):
            cp = subprocess.run([sys.executable, "-m", "waypoint_pilot", *argv], env=env, capture_output=True,
                                text=True, encoding="utf-8", timeout=60)
            self.assertEqual(cp.returncode, 0, cp.stdout + cp.stderr)


if __name__ == "__main__":
    unittest.main()
