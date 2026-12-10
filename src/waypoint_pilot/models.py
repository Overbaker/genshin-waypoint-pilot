"""Core dataclasses and JSON persistence helpers."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Literal

WaypointStatus = Literal["pending", "unlocked", "quest_locked"]
STATUS_PENDING: WaypointStatus = "pending"
STATUS_UNLOCKED: WaypointStatus = "unlocked"
STATUS_QUEST_LOCKED: WaypointStatus = "quest_locked"

TYPE_TELEPORT = "TeleportWaypoint"
TYPE_GODDESS = "Goddess"


@dataclass(frozen=True)
class Waypoint:
    id: int
    type: str
    name: str
    country: str
    areas: list[str]
    x: float  # BetterGI East/West = pos[2]
    y: float  # BetterGI North/South = pos[0]
    h: float  # Elevation = pos[1]
    tp_x: float
    tp_y: float
    tp_h: float

    @property
    def is_statue(self) -> bool:
        return self.type == TYPE_GODDESS

    def __hash__(self) -> int:  # areas is a list, so hash by id
        return hash(self.id)


@dataclass
class CandidateHop:
    start: Waypoint
    target: Waypoint
    dist_2d: float
    dh: float
    cost: float


@dataclass
class HopResult:
    success: bool
    outcome: str
    backend: str
    start_id: int | None
    target_id: int
    elapsed_sec: float = 0.0
    stuck_count: int = 0
    focus_loss_count: int = 0
    menu_drift_keys: list[str] = field(default_factory=list)
    details: str = ""


@dataclass
class HygieneEvent:
    timestamp: float
    kind: str
    action: str
    message: str

    @property
    def should_abort(self) -> bool:
        return self.action != "continue"


@dataclass
class RunnerConfig:
    """Runtime settings.

    Machine-specific values (paths, relay URL) intentionally default to "" and
    must come from a config file, WAYPOINT_PILOT_* env vars or CLI flags; see
    `waypoint_pilot.config` and `config.example.json`.
    """

    tp_path: str = ""
    country: str = "纳塔"
    map_name: str = "Teyvat"
    top_k: int = 3
    uphill_penalty: float = 8.0
    deep_drop_penalty: float = 1.5
    statue_priority_bonus: float = 0.0
    hygiene_interval_sec: float = 12.0
    hop_timeout_sec: float = 95.0
    max_stuck_warnings: int = 3
    enable_lumine2: bool = False
    lumine2_timeout_sec: float = 60.0
    lumine2_max_steps: int = 220
    lumine2_game: str = "genshin_impact_cn"
    lumine2_process_name: str = "YuanShen.exe"
    lumine2_frame_size: str = "960x540"
    bgi_exe_path: str = ""
    bgi_group_name: str = "WaypointPilot"
    bgi_folder_name: str = "WaypointPilot"
    bgi_log_dir: str = ""  # default: <dir of bgi_exe_path>/log
    lumine2_script_path: str = ""
    relay_health_url: str = ""
    revive_statue_first: bool = True

    def resolved_bgi_log_dir(self) -> str:
        if self.bgi_log_dir:
            return self.bgi_log_dir
        return os.path.join(os.path.dirname(self.bgi_exe_path), "log") if self.bgi_exe_path else ""


def _unique(ids: list[int]) -> list[int]:
    seen: set[int] = set()
    out: list[int] = []
    for i in ids:
        i = int(i)
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out


@dataclass
class PilotState:
    unlocked_ids: list[int] = field(default_factory=list)
    quest_locked_ids: list[int] = field(default_factory=list)
    failed_hops: dict[str, list[int]] = field(default_factory=dict)
    history: list[dict] = field(default_factory=list)

    # -- helpers -----------------------------------------------------------
    def is_unlocked(self, wp_id: int) -> bool:
        return int(wp_id) in self.unlocked_ids

    def is_quest_locked(self, wp_id: int) -> bool:
        return int(wp_id) in self.quest_locked_ids

    def status_of(self, wp_id: int) -> WaypointStatus:
        if self.is_unlocked(wp_id):
            return STATUS_UNLOCKED
        if self.is_quest_locked(wp_id):
            return STATUS_QUEST_LOCKED
        return STATUS_PENDING

    def mark_unlocked(self, wp_id: int) -> None:
        wp_id = int(wp_id)
        if wp_id not in self.unlocked_ids:
            self.unlocked_ids.append(wp_id)
        if wp_id in self.quest_locked_ids:
            self.quest_locked_ids.remove(wp_id)

    def mark_quest_locked(self, wp_id: int) -> None:
        wp_id = int(wp_id)
        if wp_id not in self.quest_locked_ids and wp_id not in self.unlocked_ids:
            self.quest_locked_ids.append(wp_id)

    def failed_starts_for(self, target_id: int) -> set[int]:
        return set(self.failed_hops.get(str(int(target_id)), []))

    def record_failed_hop(self, target_id: int, start_id: int) -> None:
        bucket = self.failed_hops.setdefault(str(int(target_id)), [])
        if int(start_id) not in bucket:
            bucket.append(int(start_id))

    def add_history(
        self,
        target_id: int,
        start_id: int | None,
        backend: str,
        outcome: str,
        reason: str = "",
        elapsed_sec: float = 0.0,
        notes: str = "",
    ) -> None:
        self.history.append(
            {
                "target_id": int(target_id),
                "start_id": None if start_id is None else int(start_id),
                "backend": backend,
                "outcome": outcome,
                "reason": reason,
                "elapsed_sec": round(float(elapsed_sec), 3),
                "notes": notes,
            }
        )

    def copy(self) -> "PilotState":
        return PilotState.from_dict(self.to_dict())

    # -- persistence -------------------------------------------------------
    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["unlocked_ids"] = _unique(d["unlocked_ids"])
        d["quest_locked_ids"] = _unique(d["quest_locked_ids"])
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "PilotState":
        return cls(
            unlocked_ids=_unique(list(data.get("unlocked_ids", []))),
            quest_locked_ids=_unique(list(data.get("quest_locked_ids", []))),
            failed_hops={
                str(k): _unique(list(v)) for k, v in dict(data.get("failed_hops", {})).items()
            },
            history=list(data.get("history", [])),
        )

    def save(self, path: str | os.PathLike) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(self.to_dict(), ensure_ascii=False, indent=2)
        # Atomic replace so an interrupted run never leaves a truncated state.json.
        fd, tmp = tempfile.mkstemp(prefix=".state-", suffix=".json", dir=str(p.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            os.replace(tmp, p)
        except BaseException:
            if os.path.exists(tmp):
                os.unlink(tmp)
            raise
        return p

    @classmethod
    def load(cls, path: str | os.PathLike) -> "PilotState":
        p = Path(path)
        if not p.exists():
            return cls()
        with p.open("r", encoding="utf-8") as fh:
            return cls.from_dict(json.load(fh))


def save_state(state: PilotState, path: str | os.PathLike) -> Path:
    return state.save(path)


def load_state(path: str | os.PathLike) -> PilotState:
    return PilotState.load(path)
