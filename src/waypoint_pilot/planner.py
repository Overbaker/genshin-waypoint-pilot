"""Elevation-aware 3D planner over BetterGI's tp.json."""

from __future__ import annotations

import json
import math
import os
from typing import Iterable

from .models import TYPE_GODDESS, TYPE_TELEPORT, CandidateHop, PilotState, Waypoint

WAYPOINT_TYPES = {TYPE_TELEPORT, TYPE_GODDESS}


def _parse_point(p: dict) -> Waypoint:
    pos = p["position"]  # [north_south_y, elevation_h, east_west_x]
    tpos = p.get("tranPosition") or pos
    return Waypoint(
        id=int(p["id"]),
        type=str(p.get("type", "")),
        name=str(p.get("name", "")),
        country=str(p.get("country", "")),
        areas=list(p.get("areas") or []),
        x=float(pos[2]),
        y=float(pos[0]),
        h=float(pos[1]),
        tp_x=float(tpos[2]),
        tp_y=float(tpos[0]),
        tp_h=float(tpos[1]),
    )


def parse_waypoints(tp: dict, country: str | None = None, map_name: str = "Teyvat") -> dict[int, Waypoint]:
    out: dict[int, Waypoint] = {}
    for entry in tp.get("data", []):
        if entry.get("mapName") != map_name:
            continue
        for p in entry.get("points", []):
            if p.get("type") not in WAYPOINT_TYPES:
                continue
            if country and p.get("country") != country:
                continue
            wp = _parse_point(p)
            out[wp.id] = wp
    return out


def load_waypoints(
    tp_path: str | os.PathLike, country: str | None = None, map_name: str = "Teyvat"
) -> dict[int, Waypoint]:
    with open(tp_path, "r", encoding="utf-8-sig") as fh:
        tp = json.load(fh)
    return parse_waypoints(tp, country=country, map_name=map_name)


def compute_hop_cost(
    start: Waypoint, target: Waypoint, uphill_penalty: float = 8.0, deep_drop_penalty: float = 1.5
) -> CandidateHop:
    dist_2d = math.hypot(target.x - start.x, target.y - start.y)
    dh = target.h - start.h
    cost = dist_2d + uphill_penalty * max(0.0, dh) + deep_drop_penalty * max(0.0, -dh - 50.0)
    return CandidateHop(start=start, target=target, dist_2d=dist_2d, dh=dh, cost=cost)


def rank_candidate_starts(
    target: Waypoint,
    unlocked_waypoints: Iterable[Waypoint],
    failed_start_ids: set[int] | None = None,
    top_k: int = 3,
    uphill_penalty: float = 8.0,
    deep_drop_penalty: float = 1.5,
) -> list[CandidateHop]:
    failed = failed_start_ids or set()
    hops = [
        compute_hop_cost(s, target, uphill_penalty, deep_drop_penalty)
        for s in unlocked_waypoints
        if s.id != target.id and s.id not in failed
    ]
    hops.sort(key=lambda c: (c.cost, c.start.id))
    return hops[: max(0, int(top_k))]


def root_ids(waypoints: dict[int, Waypoint], initial_unlocked_ids: Iterable[int] | None = None) -> list[int]:
    """Roots used when nothing is unlocked yet: explicit seed, else all Statues."""
    if initial_unlocked_ids is not None:
        return [int(i) for i in initial_unlocked_ids if int(i) in waypoints]
    return sorted(wp.id for wp in waypoints.values() if wp.is_statue)


def effective_unlocked_ids(
    waypoints: dict[int, Waypoint], state: PilotState, initial_unlocked_ids: Iterable[int] | None = None
) -> set[int]:
    known = {i for i in state.unlocked_ids if i in waypoints}
    if state.unlocked_ids:
        return known
    return set(root_ids(waypoints, initial_unlocked_ids))


def rank_targets(
    waypoints: dict[int, Waypoint],
    state: PilotState,
    top_k: int = 3,
    uphill_penalty: float = 8.0,
    deep_drop_penalty: float = 1.5,
    initial_unlocked_ids: Iterable[int] | None = None,
) -> list[tuple[Waypoint, list[CandidateHop]]]:
    unlocked = effective_unlocked_ids(waypoints, state, initial_unlocked_ids)
    unlocked_wps = [waypoints[i] for i in sorted(unlocked)]
    blocked = unlocked | set(state.quest_locked_ids)
    ranked: list[tuple[Waypoint, list[CandidateHop]]] = []
    for target in waypoints.values():
        if target.id in blocked:
            continue
        cands = rank_candidate_starts(
            target,
            unlocked_wps,
            failed_start_ids=state.failed_starts_for(target.id),
            top_k=top_k,
            uphill_penalty=uphill_penalty,
            deep_drop_penalty=deep_drop_penalty,
        )
        if cands:
            ranked.append((target, cands))
    # Statue-first, then cheapest best hop.
    ranked.sort(key=lambda tc: (0 if tc[0].is_statue else 1, tc[1][0].cost, tc[0].id))
    return ranked


def select_next_target(
    waypoints: dict[int, Waypoint],
    state: PilotState,
    top_k: int = 3,
    uphill_penalty: float = 8.0,
    deep_drop_penalty: float = 1.5,
    initial_unlocked_ids: Iterable[int] | None = None,
) -> tuple[Waypoint, list[CandidateHop]] | None:
    ranked = rank_targets(waypoints, state, top_k, uphill_penalty, deep_drop_penalty, initial_unlocked_ids)
    return ranked[0] if ranked else None


def generate_plan(
    waypoints: dict[int, Waypoint],
    state: PilotState,
    top_k: int = 3,
    uphill_penalty: float = 8.0,
    deep_drop_penalty: float = 1.5,
    initial_unlocked_ids: Iterable[int] | None = None,
    limit: int | None = None,
) -> list[tuple[Waypoint, list[CandidateHop]]]:
    work = state.copy()
    if not work.unlocked_ids:
        for i in root_ids(waypoints, initial_unlocked_ids):
            work.mark_unlocked(i)
    plan: list[tuple[Waypoint, list[CandidateHop]]] = []
    while limit is None or len(plan) < limit:
        nxt = select_next_target(waypoints, work, top_k, uphill_penalty, deep_drop_penalty)
        if nxt is None:
            break
        plan.append(nxt)
        work.mark_unlocked(nxt[0].id)
    return plan
