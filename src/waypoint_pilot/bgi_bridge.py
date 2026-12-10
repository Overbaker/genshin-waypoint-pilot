"""BetterGI 0.67.0 bridge: AutoPathing / ScriptGroup JSON, log parsing, runner."""

from __future__ import annotations

import datetime as _dt
import json
import math
import os
import re
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Protocol

from .hygiene import EVENT_TO_OUTCOME, HygieneWatchdog
from .models import HopResult, RunnerConfig, Waypoint

F_SPAM = "keypress(f),wait(0.4),keypress(f),wait(0.4),keypress(f),wait(1.0)"


def _pt(pid: int, x: float, y: float, ptype: str, move_mode: str, action: str = "", params: str = "") -> dict:
    return {
        "id": pid,
        "x": round(x, 4),
        "y": round(y, 4),
        "type": ptype,
        "move_mode": move_mode,
        "action": action,
        "action_params": params,
    }


def route_name_for(start: Waypoint, target: Waypoint) -> str:
    return f"wp_{start.id}_to_{target.id}"


def build_autopathing_route(
    start: Waypoint, target: Waypoint, segment_length_m: float = 35.0, route_name: str | None = None
) -> dict:
    name = route_name or route_name_for(start, target)
    sx, sy = start.tp_x, start.tp_y
    ex, ey = target.tp_x, target.tp_y
    dist = math.hypot(ex - sx, ey - sy)
    num_segs = max(1, math.ceil(dist / segment_length_m))

    positions = [_pt(1, sx, sy, "teleport", "walk")]
    for i in range(1, num_segs):
        f = i / num_segs
        positions.append(_pt(len(positions) + 1, sx + (ex - sx) * f, sy + (ey - sy) * f, "path", "dash"))
    positions.append(_pt(len(positions) + 1, ex, ey, "path", "walk"))
    positions.append(_pt(len(positions) + 1, target.x, target.y, "target", "walk", "combat_script", F_SPAM))

    return {
        "info": {
            "name": name,
            "type": "collect",
            "version": "1.0",
            "bgi_version": "0.54.3",
            "description": f"Auto-unlock {target.country} {start.id} -> {target.id}",
            "map_name": "Teyvat",
            "map_match_method": "SIFT",
            "tags": [],
            "enable_monster_loot_split": False,
        },
        "positions": positions,
    }


def build_script_group(
    group_name: str, folder_name: str, route_filenames: list[str], main_avatar_index: str = "1"
) -> dict:
    return {
        "index": 99,
        "name": group_name,
        "config": {
            "pathingConfig": {
                "autoRunEnabled": True,
                "mainAvatarIndex": str(main_avatar_index),
                "autoFightEnabled": False,
                "soloTaskUseFightEnabled": False,
                "autoPickEnabled": True,
                "autoSkipEnabled": True,
                "onlyInTeleportRecover": False,
            }
        },
        "projects": [
            {
                "name": fn,
                "folderName": folder_name,
                "jsScriptSettingsObject": None,
                "index": i,
                "type": "Pathing",
                "status": "Enabled",
                "schedule": "Daily",
                "runNum": 1,
                "allowJsNotification": True,
                "allowJsHTTPHash": "",
            }
            for i, fn in enumerate(route_filenames, start=1)
        ],
    }


def write_hop_files(
    user_dir: str | os.PathLike, config: RunnerConfig, start: Waypoint, target: Waypoint
) -> tuple[Path, Path]:
    """Write route + single-project group under BetterGI's `User` dir; returns (route, group) paths."""
    root = Path(user_dir)
    name = route_name_for(start, target)
    route_path = root / "AutoPathing" / config.bgi_folder_name / f"{name}.json"
    group_path = root / "ScriptGroup" / f"{config.bgi_group_name}.json"
    route_path.parent.mkdir(parents=True, exist_ok=True)
    group_path.parent.mkdir(parents=True, exist_ok=True)
    route_path.write_text(
        json.dumps(build_autopathing_route(start, target, route_name=name), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    group_path.write_text(
        json.dumps(
            build_script_group(config.bgi_group_name, config.bgi_folder_name, [route_path.name]),
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return route_path, group_path


def bgi_log_path(log_dir: str | os.PathLike, day: _dt.date | None = None) -> Path:
    day = day or _dt.date.today()
    return Path(log_dir) / f"better-genshin-impact{day:%Y%m%d}.log"


# --- log parsing -----------------------------------------------------------
_GROUP_DONE = re.compile(r'配置组\s*"([^"]*)"\s*执行结束')
_FOCUS = re.compile(r"当前获取焦点的窗口为[:：]\s*(.*)$")


@dataclass
class BgiLogState:
    task_started: bool = False
    teleport_started: bool = False
    teleport_completed: bool = False
    arrived_target: bool = False
    stuck_warnings: int = 0
    stuck_timeout: bool = False
    script_finished: bool = False
    group_finished: bool = False
    focus_loss_count: int = 0
    focus_windows: list[str] = field(default_factory=list)
    lines_seen: int = 0


class BgiLogParser:
    """Incremental parser: `poll_file` only reads bytes appended since the last poll."""

    def __init__(self, group_name: str | None = None):
        self.group_name = group_name
        self.state = BgiLogState()
        self.offset = 0
        self._partial = ""

    def reset(self, keep_offset: bool = False) -> None:
        self.state = BgiLogState()
        self._partial = ""
        if not keep_offset:
            self.offset = 0

    def seek_to_end(self, log_path: str | os.PathLike) -> None:
        p = Path(log_path)
        self.offset = p.stat().st_size if p.exists() else 0
        self._partial = ""

    def feed_line(self, line: str) -> None:
        s = self.state
        s.lines_seen += 1
        if "开始执行地图追踪任务" in line:
            s.task_started = True
        if "开始传送" in line:
            s.teleport_started = True
        if "传送完成" in line:
            s.teleport_completed = True
        if "已到达路径点" in line:
            s.arrived_target = True
        if "疑似卡死，尝试脱离" in line:
            s.stuck_warnings += 1
        if "卡死脱困超时" in line:
            s.stuck_timeout = True
        if "脚本执行结束" in line:
            s.script_finished = True
        m = _GROUP_DONE.search(line)
        if m and (self.group_name is None or m.group(1) == self.group_name):
            s.group_finished = True
        m = _FOCUS.search(line)
        if m:
            s.focus_loss_count += 1
            s.focus_windows.append(m.group(1).strip())

    def feed_lines(self, lines: Iterable[str]) -> BgiLogState:
        for line in lines:
            self.feed_line(line.rstrip("\r\n"))
        return self.state

    def feed_text(self, chunk: str) -> BgiLogState:
        """Feed an arbitrary chunk; an unterminated trailing line is buffered."""
        data = self._partial + chunk
        *complete, self._partial = data.split("\n")
        return self.feed_lines(complete)

    def poll_file(self, log_path: str | os.PathLike) -> BgiLogState:
        p = Path(log_path)
        if not p.exists():
            return self.state
        size = p.stat().st_size
        if size < self.offset:  # rotated / truncated
            self.offset = 0
            self._partial = ""
        with p.open("rb") as fh:
            fh.seek(self.offset)
            raw = fh.read()
        cut = raw.rfind(b"\n")
        if cut < 0:
            return self.state  # wait for a complete line
        self.offset += cut + 1
        text = raw[: cut + 1].decode("utf-8", errors="replace")
        return self.feed_lines(text.split("\n")[:-1])


# --- runners ---------------------------------------------------------------
class BgiExecutor(Protocol):
    def start(self, group_name: str) -> None: ...
    def is_running(self) -> bool: ...
    def stop(self) -> None: ...


class SubprocessBgiExecutor:
    """Live: `BetterGI.exe --startGroups "<GroupName>"`."""

    def __init__(self, exe_path: str):
        self.exe_path = exe_path
        self.proc: subprocess.Popen | None = None

    def start(self, group_name: str) -> None:
        self.proc = subprocess.Popen([self.exe_path, "--startGroups", group_name])

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def stop(self) -> None:
        if self.is_running():
            assert self.proc is not None
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()


class HopRunner(Protocol):
    """Interface the supervisor drives; tests swap in fakes."""

    def run_hop(self, start: Waypoint, target: Waypoint) -> HopResult: ...
    def is_running(self) -> bool: ...
    def stop(self) -> None: ...


class BgiRunner:
    """Runs one hop through BetterGI, polling the log under the hygiene watchdog."""

    def __init__(
        self,
        config: RunnerConfig,
        watchdog: HygieneWatchdog,
        executor: BgiExecutor | None = None,
        user_dir: str | os.PathLike | None = None,
        log_path_fn: Callable[[], Path] | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.watchdog = watchdog
        self.executor = executor or SubprocessBgiExecutor(config.bgi_exe_path)
        self.user_dir = Path(user_dir) if user_dir else Path(config.bgi_exe_path).parent / "User"
        self.log_path_fn = log_path_fn or (lambda: bgi_log_path(config.resolved_bgi_log_dir()))
        self.sleep = sleep
        self.clock = clock
        self.parser = BgiLogParser(config.bgi_group_name)

    def is_running(self) -> bool:
        return self.executor.is_running()

    def stop(self) -> None:
        self.executor.stop()

    def run_hop(self, start: Waypoint, target: Waypoint) -> HopResult:
        write_hop_files(self.user_dir, self.config, start, target)
        log_path = self.log_path_fn()
        self.parser.reset()
        self.parser.seek_to_end(log_path)
        t0 = self.clock()
        self.executor.start(self.config.bgi_group_name)

        def result(success: bool, outcome: str, details: str) -> HopResult:
            st = self.parser.state
            return HopResult(
                success=success,
                outcome=outcome,
                backend="bettergi",
                start_id=start.id,
                target_id=target.id,
                elapsed_sec=self.clock() - t0,
                stuck_count=st.stuck_warnings,
                focus_loss_count=st.focus_loss_count,
                details=details,
            )

        while True:
            self.sleep(self.config.hygiene_interval_sec)
            st = self.parser.poll_file(log_path)
            ev = self.watchdog.poll(st, self.clock() - t0, target.id)
            if ev.should_abort:
                self.executor.stop()
                return result(False, EVENT_TO_OUTCOME.get(ev.kind, "error"), f"{ev.kind}: {ev.message}")
            if st.group_finished or st.script_finished or not self.executor.is_running():
                self.executor.stop()
                st = self.parser.poll_file(log_path)
                if st.arrived_target:
                    return result(True, "unlocked", "BetterGI reached target")
                return result(False, "error", "BetterGI finished without reaching target")
