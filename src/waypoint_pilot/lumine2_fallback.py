"""Bounded Lumine 2 3D rescue via a self-hosted inference relay (0 cloud tokens)."""

from __future__ import annotations

import json
import math
import os
import statistics
import subprocess
import time
import urllib.request
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Protocol

from .models import HopResult, RunnerConfig, Waypoint

MENU_KEYS = ("f1", "g", "j", "c", "b", "f2", "f3", "f4", "f5")
MENU_THOUGHT_KEYWORDS = (
    "open the map",
    "open map",
    "menu",
    "inventory",
    "adventurer handbook",
    "quest log",
    "地图",
    "菜单",
    "背包",
    "任务",
    "派蒙",
)


def check_relay_health(
    url: str,
    timeout_sec: float = 5.0,
    opener: Any | None = None,
) -> dict:
    """GET the relay health endpoint, always bypassing local proxies."""
    if not url:
        return {"ok": False, "status": None, "busy": None, "error": "relay_health_url is not configured"}
    opener = opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout_sec) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:  # network / JSON errors
        return {"ok": False, "status": None, "busy": None, "error": f"{type(exc).__name__}: {exc}"}
    status = body.get("status") if isinstance(body, dict) else None
    busy = body.get("busy") if isinstance(body, dict) else None
    ok = status == "ok" and busy is False
    return {"ok": ok, "status": status, "busy": busy, "error": None if ok else "relay not ok or busy", "raw": body}


def build_instruction(target: Waypoint, direction_hint: str = "") -> str:
    hint = f" Direction hint: {direction_hint}." if direction_hint else ""
    return (
        f"Navigate to the Teleport Waypoint '{target.name}' (map anchor x={target.x:.1f}, y={target.y:.1f}, "
        f"h={target.h:.1f}) and stand next to it to unlock it.{hint} "
        "Use Yelan in slot 1: press 1, then hold E to sprint toward the anchor; climb or glide only when needed. "
        "Never press F1, G, J, C, B or Tab and never open any menu or map. "
        "Ignore enemies, combat, chests and collectibles."
    )


def build_lumine2_command(
    config: RunnerConfig,
    target: Waypoint,
    direction_hint: str = "",
    execution_data_path: str = "execution_data/pilot_rescue.jsonl",
) -> list[str]:
    return [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        config.lumine2_script_path,
        "-Game",
        config.lumine2_game,
        "-ProcessName",
        config.lumine2_process_name,
        "-FrameSize",
        config.lumine2_frame_size,
        "-UserMousePauseMs",
        "1500",
        "-StartDelay",
        "3",
        "-MaxSteps",
        str(config.lumine2_max_steps),
        "-ExecutionDataPath",
        execution_data_path,
        "-Instruction",
        build_instruction(target, direction_hint),
    ]


def _parse_actions(action: Any) -> list:
    if isinstance(action, str):
        try:
            action = json.loads(action)
        except (ValueError, TypeError):
            return []
    return action if isinstance(action, list) else []


def _p95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def analyze_lumine2_jsonl(jsonl_path: str | os.PathLike, drift_threshold: int = 3) -> dict:
    rows: list[dict] = []
    corrupt = 0
    p = Path(jsonl_path)
    if p.exists():
        with p.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    corrupt += 1
                    continue
                if isinstance(row, dict):
                    rows.append(row)
                else:
                    corrupt += 1

    key_counts: Counter[str] = Counter()
    total_slices = key_slices = executed = errors = thought_hits = 0
    latencies: list[float] = []
    for row in rows:
        if row.get("inference_status") == "error" or row.get("error"):
            errors += 1
        actions = _parse_actions(row.get("action_string"))
        if row.get("executed", bool(actions)):
            executed += 1
        for sl in actions:
            total_slices += 1
            keys = sl[1] if isinstance(sl, (list, tuple)) and len(sl) > 1 and isinstance(sl[1], list) else []
            if keys:
                key_slices += 1
            for k in keys:
                key_counts[str(k).lower()] += 1
        lat = row.get("inference_latency_ms")
        if isinstance(lat, (int, float)) and not isinstance(lat, bool):
            latencies.append(float(lat))
        thought = str(row.get("thought") or "").lower()
        if thought and any(kw in thought for kw in MENU_THOUGHT_KEYWORDS):
            thought_hits += 1

    menu_key_hits = {k: key_counts[k] for k in MENU_KEYS if key_counts[k]}
    menu_count = sum(menu_key_hits.values()) + thought_hits
    latency = (
        {
            "min": min(latencies),
            "median": statistics.median(latencies),
            "p95": _p95(latencies),
            "max": max(latencies),
        }
        if latencies
        else {"min": None, "median": None, "p95": None, "max": None}
    )
    return {
        "total_rows": len(rows),
        "corrupt_lines": corrupt,
        "executed": executed,
        "errors": errors,
        "error_rate": (errors / len(rows)) if rows else 0.0,
        "total_slices": total_slices,
        "key_slices": key_slices,
        "key_counts": dict(key_counts),
        "latency_ms": latency,
        "menu_key_hits": menu_key_hits,
        "menu_thought_hits": thought_hits,
        "menu_count": menu_count,
        "menu_drift": menu_count >= drift_threshold,
        "menu_drift_keys": sorted(menu_key_hits),
    }


# --- runner ----------------------------------------------------------------
class Lumine2Executor(Protocol):
    def __call__(self, cmd: list[str], timeout_sec: float) -> tuple[int | None, bool]:
        """Run `cmd`; return (returncode, timed_out)."""
        ...


def subprocess_executor(cmd: list[str], timeout_sec: float) -> tuple[int | None, bool]:
    try:
        cp = subprocess.run(cmd, timeout=timeout_sec)
        return cp.returncode, False
    except subprocess.TimeoutExpired:
        return None, True


class Lumine2Runner:
    def __init__(
        self,
        config: RunnerConfig,
        executor: Lumine2Executor | None = None,
        health_fn: Callable[[], dict] | None = None,
        execution_dir: str | os.PathLike = "execution_data",
        drift_threshold: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.config = config
        self.executor = executor or subprocess_executor
        self.health_fn = health_fn or (lambda: check_relay_health(config.relay_health_url))
        self.execution_dir = Path(execution_dir)
        self.drift_threshold = drift_threshold
        self.clock = clock
        self.calls = 0

    def rescue(self, target: Waypoint, direction_hint: str = "") -> HopResult:
        def res(success: bool, outcome: str, details: str, elapsed: float = 0.0, keys=None) -> HopResult:
            return HopResult(
                success=success,
                outcome=outcome,
                backend="lumine2",
                start_id=None,
                target_id=target.id,
                elapsed_sec=elapsed,
                menu_drift_keys=list(keys or []),
                details=details,
            )

        if not self.config.lumine2_script_path:
            return res(False, "error", "lumine2_script_path is not configured")
        health = self.health_fn()
        if not health.get("ok"):
            return res(False, "error", f"relay unhealthy: {health.get('error') or health}")
        self.calls += 1
        jsonl = self.execution_dir / f"pilot_rescue_{target.id}_{int(time.time())}.jsonl"
        cmd = build_lumine2_command(self.config, target, direction_hint, str(jsonl))
        t0 = self.clock()
        rc, timed_out = self.executor(cmd, self.config.lumine2_timeout_sec)
        elapsed = self.clock() - t0
        stats = analyze_lumine2_jsonl(jsonl, self.drift_threshold)
        if stats["menu_drift"]:
            return res(False, "lumine2_menu_drift", f"menu drift count={stats['menu_count']}", elapsed, stats["menu_drift_keys"])
        if timed_out:
            return res(False, "timeout", f"wall cap {self.config.lumine2_timeout_sec:.0f}s hit", elapsed)
        if rc not in (0, None):
            return res(False, "error", f"start-lumine2.ps1 exit code {rc}", elapsed)
        return res(True, "unlocked", f"rows={stats['total_rows']} errors={stats['errors']}", elapsed)
