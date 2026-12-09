"""Command-line interface: plan / run / status."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from .models import PilotState, RunnerConfig
from .planner import generate_plan, load_waypoints

DEFAULTS = RunnerConfig()


def _out(msg: str = "") -> None:
    # Survive non-UTF-8 consoles (e.g. cp936/cp1252 on Windows) when printing Chinese names.
    try:
        print(msg)
    except UnicodeEncodeError:
        enc = sys.stdout.encoding or "ascii"
        print(msg.encode(enc, errors="replace").decode(enc, errors="replace"))


def _add_common(p: argparse.ArgumentParser) -> None:
    p.add_argument("--tp-path", default=DEFAULTS.tp_path)
    p.add_argument("--country", default=DEFAULTS.country, help="empty string = all countries")
    p.add_argument("--map-name", default=DEFAULTS.map_name)
    p.add_argument("--top-k", type=int, default=DEFAULTS.top_k)


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="waypoint-pilot", description="Hybrid Genshin waypoint unlocking pilot")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="print elevation-aware Top-K itinerary")
    _add_common(p)
    p.add_argument("--uphill-penalty", type=float, default=DEFAULTS.uphill_penalty)
    p.add_argument("--deep-drop-penalty", type=float, default=DEFAULTS.deep_drop_penalty)
    p.add_argument("--state-path", default=None)
    p.add_argument("--limit", type=int, default=15)

    r = sub.add_parser("run", help="run the supervisor (dry-run by default)")
    _add_common(r)
    r.add_argument("--state-path", default="state.json")
    mode = r.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", dest="dry_run", action="store_true", default=True)
    mode.add_argument("--live", dest="dry_run", action="store_false")
    r.add_argument("--max-targets", type=int, default=None)
    r.add_argument("--enable-lumine2", action="store_true")
    r.add_argument("--hygiene-interval", type=float, default=DEFAULTS.hygiene_interval_sec)
    r.add_argument("--hop-timeout", type=float, default=DEFAULTS.hop_timeout_sec)

    s = sub.add_parser("status", help="show persisted unlock / circuit-breaker state")
    s.add_argument("--state-path", default="state.json")
    s.add_argument("--tp-path", default=None)
    s.add_argument("--country", default=DEFAULTS.country)
    s.add_argument("--map-name", default=DEFAULTS.map_name)
    s.add_argument("--history", type=int, default=10)
    return ap


def _load(args) -> dict | None:
    if not Path(args.tp_path).exists():
        _out(f"error: tp.json not found: {args.tp_path}")
        return None
    return load_waypoints(args.tp_path, country=args.country or None, map_name=args.map_name)


def cmd_plan(args) -> int:
    wps = _load(args)
    if wps is None:
        return 2
    state = PilotState.load(args.state_path) if args.state_path else PilotState()
    statues = sum(1 for w in wps.values() if w.is_statue)
    _out(f"country={args.country or '*'} map={args.map_name} statues={statues} waypoints={len(wps) - statues}")
    _out(f"unlocked={len(state.unlocked_ids)} quest_locked={len(state.quest_locked_ids)}"
         + (" (no state: Statues used as roots)" if not state.unlocked_ids else ""))
    plan = generate_plan(wps, state, args.top_k, args.uphill_penalty, args.deep_drop_penalty, limit=args.limit)
    for n, (target, cands) in enumerate(plan, 1):
        _out(f"{n:3d}. [{target.type}] {target.id} {target.name} ({target.x:.1f}, {target.y:.1f}, h={target.h:.1f})")
        for c in cands:
            _out(f"       <- {c.start.id} {c.start.name}: dist={c.dist_2d:.1f} dH={c.dh:+.1f} cost={c.cost:.1f}")
    if not plan:
        _out("nothing routable (all targets unlocked/quest_locked or no unlocked start)")
    return 0


def _live_preflight(cfg: RunnerConfig) -> list[str]:
    problems = []
    if os.name != "nt":
        problems.append(f"--live requires Windows (os.name={os.name!r})")
    if not Path(cfg.bgi_exe_path).exists():
        problems.append(f"BetterGI not found: {cfg.bgi_exe_path}")
    if not Path(cfg.bgi_log_dir).is_dir():
        problems.append(f"BetterGI log dir not found: {cfg.bgi_log_dir}")
    if cfg.enable_lumine2 and not Path(cfg.lumine2_script_path).exists():
        problems.append(f"Lumine 2 script not found: {cfg.lumine2_script_path}")
    return problems


def cmd_run(args) -> int:
    from .supervisor import DryRunBgiRunner, WaypointSupervisor  # noqa: PLC0415

    cfg = RunnerConfig(
        tp_path=args.tp_path,
        country=args.country,
        map_name=args.map_name,
        top_k=args.top_k,
        enable_lumine2=args.enable_lumine2,
        hygiene_interval_sec=args.hygiene_interval,
        hop_timeout_sec=args.hop_timeout,
    )
    lumine2_runner = None
    if args.dry_run:
        bgi_runner = DryRunBgiRunner()
        if cfg.enable_lumine2:
            from .lumine2_fallback import Lumine2Runner  # noqa: PLC0415

            lumine2_runner = Lumine2Runner(
                cfg, executor=lambda cmd, t: (0, False), health_fn=lambda: {"ok": True}, execution_dir="scratch"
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

    wps = _load(args)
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


def cmd_status(args) -> int:
    state = PilotState.load(args.state_path)
    _out(f"state={args.state_path} exists={Path(args.state_path).exists()}")
    _out(f"unlocked={len(state.unlocked_ids)} quest_locked={len(state.quest_locked_ids)} "
         f"failed_hop_targets={len(state.failed_hops)} history={len(state.history)}")
    if args.tp_path:
        if not Path(args.tp_path).exists():
            _out(f"error: tp.json not found: {args.tp_path}")
            return 2
        wps = load_waypoints(args.tp_path, country=args.country or None, map_name=args.map_name)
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
    return {"plan": cmd_plan, "run": cmd_run, "status": cmd_status}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
