"""Command-line interface: plan / run / status.

Settings resolve as: built-in defaults < JSON config file (--config,
$WAYPOINT_PILOT_CONFIG or ./waypoint_pilot.json) < WAYPOINT_PILOT_* env vars < flags.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .config import ConfigError, load_config, missing_live_settings
from .models import PilotState, RunnerConfig
from .planner import generate_plan, load_waypoints


def _out(msg: str = "") -> None:
    # Survive non-UTF-8 consoles (e.g. cp936/cp1252 on Windows) when printing Chinese names.
    try:
        print(msg)
    except UnicodeEncodeError:
        enc = sys.stdout.encoding or "ascii"
        print(msg.encode(enc, errors="replace").decode(enc, errors="replace"))


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", default=None, help="JSON config file (see config.example.json)")
    p.add_argument("--tp-path", default=None, help="BetterGI tp.json (config: tp_path)")
    p.add_argument("--country", default=None, help='country filter, "" = all (config: country)')
    p.add_argument("--map-name", default=None)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="waypoint-pilot", description="Hybrid Genshin waypoint unlocking pilot")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="print elevation-aware Top-K itinerary")
    _add_common(p)
    p.add_argument("--top-k", type=int, default=None)
    p.add_argument("--uphill-penalty", type=float, default=None)
    p.add_argument("--deep-drop-penalty", type=float, default=None)
    p.add_argument("--state-path", default=None)
    p.add_argument("--limit", type=int, default=15)

    r = sub.add_parser("run", help="run the supervisor (dry-run by default)")
    _add_common(r)
    r.add_argument("--top-k", type=int, default=None)
    r.add_argument("--state-path", default="state.json")
    mode = r.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    mode.add_argument("--live", dest="dry_run", action="store_false")
    r.add_argument("--max-targets", type=int, default=None)
    r.add_argument("--enable-lumine2", action="store_true", default=None)
    r.add_argument("--hygiene-interval", type=float, default=None)
    r.add_argument("--hop-timeout", type=float, default=None)

    s = sub.add_parser("status", help="show persisted unlock / circuit-breaker state")
    _add_common(s)
    s.add_argument("--state-path", default="state.json")
    s.add_argument("--history", type=int, default=10)
    return ap


_FLAG_TO_FIELD = {
    "tp_path": "tp_path",
    "country": "country",
    "map_name": "map_name",
    "top_k": "top_k",
    "uphill_penalty": "uphill_penalty",
    "deep_drop_penalty": "deep_drop_penalty",
    "enable_lumine2": "enable_lumine2",
    "hygiene_interval": "hygiene_interval_sec",
    "hop_timeout": "hop_timeout_sec",
}


def _config(args) -> RunnerConfig:
    overrides = {field: getattr(args, flag) for flag, field in _FLAG_TO_FIELD.items() if hasattr(args, flag)}
    return load_config(args.config, overrides=overrides)


def _load(cfg: RunnerConfig) -> dict | None:
    if not cfg.tp_path:
        _out("error: tp.json path not configured (use --tp-path, tp_path in the config file, "
             "or WAYPOINT_PILOT_TP_PATH)")
        return None
    if not Path(cfg.tp_path).exists():
        _out(f"error: tp.json not found: {cfg.tp_path}")
        return None
    return load_waypoints(cfg.tp_path, country=cfg.country or None, map_name=cfg.map_name)


def cmd_plan(args, cfg: RunnerConfig) -> int:
    wps = _load(cfg)
    if wps is None:
        return 2
    state = PilotState.load(args.state_path) if args.state_path else PilotState()
    statues = sum(1 for w in wps.values() if w.is_statue)
    _out(f"country={cfg.country or '*'} map={cfg.map_name} statues={statues} waypoints={len(wps) - statues}")
    _out(f"unlocked={len(state.unlocked_ids)} quest_locked={len(state.quest_locked_ids)}"
         + (" (no state: Statues used as roots)" if not state.unlocked_ids else ""))
    plan = generate_plan(wps, state, cfg.top_k, cfg.uphill_penalty, cfg.deep_drop_penalty, limit=args.limit)
    for n, (target, cands) in enumerate(plan, 1):
        _out(f"{n:3d}. [{target.type}] {target.id} {target.name} ({target.x:.1f}, {target.y:.1f}, h={target.h:.1f})")
        for c in cands:
            _out(f"       <- {c.start.id} {c.start.name}: dist={c.dist_2d:.1f} dH={c.dh:+.1f} cost={c.cost:.1f}")
    if not plan:
        _out("nothing routable (all targets unlocked/quest_locked or no unlocked start)")
    return 0


def _live_preflight(cfg: RunnerConfig) -> list[str]:
    problems = [f"{name} is not configured" for name in missing_live_settings(cfg)]
    if os.name != "nt":
        problems.append(f"--live requires Windows (os.name={os.name!r})")
    if cfg.bgi_exe_path and not Path(cfg.bgi_exe_path).exists():
        problems.append(f"BetterGI not found: {cfg.bgi_exe_path}")
    log_dir = cfg.resolved_bgi_log_dir()
    if log_dir and not Path(log_dir).is_dir():
        problems.append(f"BetterGI log dir not found: {log_dir}")
    if cfg.enable_lumine2 and cfg.lumine2_script_path and not Path(cfg.lumine2_script_path).exists():
        problems.append(f"Lumine 2 script not found: {cfg.lumine2_script_path}")
    return problems


def cmd_run(args, cfg: RunnerConfig) -> int:
    from .supervisor import DryRunBgiRunner, WaypointSupervisor  # noqa: PLC0415

    lumine2_runner = None
    if args.dry_run:
        bgi_runner = DryRunBgiRunner()
        if cfg.enable_lumine2:
            from dataclasses import replace  # noqa: PLC0415

            from .lumine2_fallback import Lumine2Runner  # noqa: PLC0415

            sim_cfg = replace(cfg, lumine2_script_path=cfg.lumine2_script_path or "start-lumine2.ps1")
            lumine2_runner = Lumine2Runner(
                sim_cfg, executor=lambda cmd, t: (0, False), health_fn=lambda: {"ok": True}, execution_dir="scratch"
            )
    else:
        problems = _live_preflight(cfg)
        if problems:
            for p in problems:
                _out(f"error: {p}")
            _out("refusing to start --live; use --dry-run for an offline simulation")
            return 2
        from .bgi_bridge import BgiRunner  # noqa: PLC0415
        from .hygiene import HygieneWatchdog, ProcessRunningProbe, WindowsForegroundFocusProbe  # noqa: PLC0415
        from .lumine2_fallback import Lumine2Runner  # noqa: PLC0415

        watchdog = HygieneWatchdog(
            cfg,
            focus_probe=WindowsForegroundFocusProbe(),
            mutex_probe=ProcessRunningProbe(["lumine2.exe"]) if cfg.enable_lumine2 else None,
        )
        bgi_runner = BgiRunner(cfg, watchdog)
        if cfg.enable_lumine2:
            lumine2_runner = Lumine2Runner(cfg)

    wps = _load(cfg)
    if wps is None:
        return 2
    sup = WaypointSupervisor(
        cfg, wps, state_path=args.state_path, bgi_runner=bgi_runner, lumine2_runner=lumine2_runner, log=_out
    )
    _out(f"mode={'dry-run' if args.dry_run else 'LIVE'} targets<= {args.max_targets or 'all'} state={args.state_path}")
    summary = sup.run(max_targets=args.max_targets)
    ok = sum(1 for s in summary if s["unlocked"])
    _out(f"done: attempted={len(summary)} unlocked={ok} quest_locked={len(summary) - ok}")
    return 0


def cmd_status(args, cfg: RunnerConfig) -> int:
    state = PilotState.load(args.state_path)
    _out(f"state={args.state_path} exists={Path(args.state_path).exists()}")
    _out(f"unlocked={len(state.unlocked_ids)} quest_locked={len(state.quest_locked_ids)} "
         f"failed_hop_targets={len(state.failed_hops)} history={len(state.history)}")
    if cfg.tp_path:  # optional for status
        wps = _load(cfg)
        if wps is None:
            return 2
        done = set(state.unlocked_ids) | set(state.quest_locked_ids)
        _out(f"total={len(wps)} pending={sum(1 for i in wps if i not in done)}")
    if state.quest_locked_ids:
        _out(f"quest_locked_ids={state.quest_locked_ids}")
    for h in state.history[-args.history:]:
        _out(f"  {h.get('target_id')} <- {h.get('start_id')} [{h.get('backend')}] {h.get('outcome')} "
             f"{h.get('elapsed_sec')}s {h.get('reason', '')}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        cfg = _config(args)
    except (ConfigError, OSError, ValueError) as exc:
        _out(f"error: {exc}")
        return 2
    return {"plan": cmd_plan, "run": cmd_run, "status": cmd_status}[args.cmd](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
