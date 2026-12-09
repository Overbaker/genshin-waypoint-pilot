"""Stateful orchestration: planner -> BetterGI Top-K -> optional Lumine 2 -> circuit breaker."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Callable, Iterable

from .bgi_bridge import HopRunner
from .hygiene import UnlockVerifyProbe, trust_unlock_probe
from .lumine2_fallback import Lumine2Runner
from .models import HopResult, PilotState, RunnerConfig, Waypoint
from .planner import root_ids, select_next_target

SUCCESS_OUTCOMES = {"unlocked", "dry_run_ok"}


class DryRunBgiRunner:
    """Deterministic simulation: no GUI, no game input.

    A hop "fails" with stuck_abort when it climbs more than `cliff_dh` metres,
    otherwise it succeeds after a simulated travel time of dist / speed.
    """

    def __init__(self, cliff_dh: float = 60.0, speed_mps: float = 7.0):
        self.cliff_dh = cliff_dh
        self.speed_mps = speed_mps
        self.calls: list[tuple[int, int]] = []

    def is_running(self) -> bool:
        return False

    def stop(self) -> None:
        pass

    def run_hop(self, start: Waypoint, target: Waypoint) -> HopResult:
        self.calls.append((start.id, target.id))
        dist = ((target.x - start.x) ** 2 + (target.y - start.y) ** 2) ** 0.5
        dh = target.h - start.h
        elapsed = round(dist / self.speed_mps, 2)
        if dh > self.cliff_dh:
            return HopResult(False, "stuck_abort", "dry_run", start.id, target.id, elapsed, stuck_count=3,
                             details=f"simulated cliff dH={dh:.0f}m")
        return HopResult(True, "dry_run_ok", "dry_run", start.id, target.id, elapsed,
                         details=f"simulated dist={dist:.0f}m dH={dh:.0f}m")


class WaypointSupervisor:
    def __init__(
        self,
        config: RunnerConfig,
        waypoints: dict[int, Waypoint],
        state: PilotState | None = None,
        state_path: str | os.PathLike | None = None,
        bgi_runner: HopRunner | None = None,
        lumine2_runner: Lumine2Runner | None = None,
        unlock_probe: UnlockVerifyProbe | None = None,
        revive_handler: Callable[[], None] | None = None,
        initial_unlocked_ids: Iterable[int] | None = None,
        log: Callable[[str], None] | None = None,
    ):
        self.config = config
        self.waypoints = waypoints
        self.state_path = Path(state_path) if state_path else None
        self.state = state if state is not None else (PilotState.load(self.state_path) if self.state_path else PilotState())
        self.bgi_runner = bgi_runner or DryRunBgiRunner()
        self.lumine2_runner = lumine2_runner
        self.unlock_probe = unlock_probe or trust_unlock_probe
        self.revive_handler = revive_handler
        self.initial_unlocked_ids = initial_unlocked_ids
        self.log = log or (lambda msg: None)

    # -- helpers -----------------------------------------------------------
    def save(self) -> None:
        if self.state_path:
            self.state.save(self.state_path)

    def seed_roots(self) -> list[int]:
        """With an empty state, treat Statues (or explicit seeds) as unlocked roots."""
        if self.state.unlocked_ids:
            return []
        roots = root_ids(self.waypoints, self.initial_unlocked_ids)
        for i in roots:
            self.state.mark_unlocked(i)
        if roots:
            self.log(f"seeded {len(roots)} root(s) as unlocked: {roots}")
            self.save()
        return roots

    def _verified(self, target: Waypoint, res: HopResult) -> bool:
        probe = self.unlock_probe(target)
        if probe is not None:
            return bool(probe)
        return res.success and res.outcome in SUCCESS_OUTCOMES

    def _record(self, res: HopResult, reason: str = "") -> None:
        self.state.add_history(
            res.target_id, res.start_id, res.backend, res.outcome, reason or res.details, res.elapsed_sec,
            notes=f"stuck={res.stuck_count} focus_loss={res.focus_loss_count}"
            + (f" drift={','.join(res.menu_drift_keys)}" if res.menu_drift_keys else ""),
        )

    # -- core --------------------------------------------------------------
    def attempt_target(self, target: Waypoint, candidates: list) -> bool:
        cfg = self.config
        for hop in candidates[: cfg.top_k]:
            start = hop.start
            self.log(f"[bgi] {start.id} -> {target.id} {target.name} dist={hop.dist_2d:.0f} dH={hop.dh:+.0f} cost={hop.cost:.0f}")
            try:
                res = self.bgi_runner.run_hop(start, target)
            except Exception as exc:  # never let one hop kill the run
                res = HopResult(False, "error", "bettergi", start.id, target.id, details=f"{type(exc).__name__}: {exc}")
            if res.outcome == "ko_abort" and self.revive_handler:
                self.log("[hygiene] slot 1 KO -> revive")
                self.revive_handler()
            if self._verified(target, res):
                self._record(res)
                self.state.mark_unlocked(target.id)
                self.save()
                self.log(f"  unlocked {target.id} ({res.outcome})")
                return True
            self._record(res, reason=res.details or res.outcome)
            self.state.record_failed_hop(target.id, start.id)
            self.save()
            self.log(f"  failed {res.outcome}: {res.details}")

        if cfg.enable_lumine2 and self.lumine2_runner is not None:
            if self.bgi_runner.is_running():
                self.bgi_runner.stop()
            if self.bgi_runner.is_running():
                self.state.add_history(target.id, None, "lumine2", "error", "mutual_exclusion: BetterGI still running")
                self.save()
                self.log("  [lumine2] skipped: BetterGI still running")
            else:
                self.log(f"[lumine2] bounded rescue for {target.id}")
                try:
                    res = self.lumine2_runner.rescue(target)
                except Exception as exc:
                    res = HopResult(False, "error", "lumine2", None, target.id, details=f"{type(exc).__name__}: {exc}")
                ok = res.outcome != "lumine2_menu_drift" and self._verified(target, res)
                self._record(res)
                if ok:
                    self.state.mark_unlocked(target.id)
                    self.save()
                    self.log(f"  unlocked {target.id} via lumine2")
                    return True
                self.log(f"  lumine2 failed {res.outcome}: {res.details}")

        self.state.mark_quest_locked(target.id)
        self.save()
        self.log(f"  circuit breaker: {target.id} -> quest_locked")
        return False

    def run(self, max_targets: int | None = None) -> list[dict]:
        cfg = self.config
        self.seed_roots()
        summary: list[dict] = []
        while max_targets is None or len(summary) < max_targets:
            nxt = select_next_target(self.waypoints, self.state, cfg.top_k, cfg.uphill_penalty, cfg.deep_drop_penalty)
            if nxt is None:
                break
            target, cands = nxt
            ok = self.attempt_target(target, cands)
            summary.append({"target_id": target.id, "name": target.name, "unlocked": ok, "status": self.state.status_of(target.id)})
        self.save()
        return summary
