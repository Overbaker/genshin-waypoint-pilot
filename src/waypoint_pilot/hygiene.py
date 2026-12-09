"""Deterministic periodic hygiene watchdog (0 LLM tokens).

All Windows / OpenCV / psutil access is lazy and guarded so this module imports
cleanly on Linux without optional dependencies.
"""

from __future__ import annotations

import subprocess
import sys
import time
from typing import Any, Callable, Iterable, Protocol

from .models import HygieneEvent, RunnerConfig, Waypoint


# --- probe protocols -------------------------------------------------------
class FocusProbe(Protocol):
    def __call__(self) -> bool | None: ...


class PortraitKoProbe(Protocol):
    def __call__(self) -> bool | None: ...


class MutualExclusionProbe(Protocol):
    def __call__(self) -> bool: ...


class UnlockVerifyProbe(Protocol):
    def __call__(self, target: Waypoint) -> bool | None: ...


def null_focus_probe() -> bool | None:
    return None


def null_ko_probe() -> bool | None:
    return None


def null_mutex_probe() -> bool:
    return False


def trust_unlock_probe(target: Waypoint) -> bool | None:
    return None  # unknown -> supervisor trusts the runner's outcome


class WindowsForegroundFocusProbe:
    """True if the foreground window title contains one of `titles`. None off-Windows."""

    def __init__(self, titles: Iterable[str] = ("原神", "Genshin Impact")):
        self.titles = tuple(titles)

    def __call__(self) -> bool | None:
        if sys.platform != "win32":
            return None
        try:
            import ctypes  # noqa: PLC0415

            user32 = ctypes.windll.user32  # type: ignore[attr-defined]
            hwnd = user32.GetForegroundWindow()
            length = user32.GetWindowTextLengthW(hwnd)
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            return any(t in buf.value for t in self.titles)
        except Exception:
            return None


class ProcessRunningProbe:
    """True if any of `process_names` is running (psutil if present, else tasklist on Windows)."""

    def __init__(self, process_names: Iterable[str]):
        self.names = {n.lower() for n in process_names}

    def __call__(self) -> bool:
        try:
            import psutil  # type: ignore  # noqa: PLC0415

            return any((p.info.get("name") or "").lower() in self.names for p in psutil.process_iter(["name"]))
        except ImportError:
            pass
        except Exception:
            return False
        if sys.platform != "win32":
            return False
        try:
            out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=10).stdout
        except Exception:
            return False
        return any(line.split(",")[0].strip('"').lower() in self.names for line in out.splitlines() if line)


def is_portrait_greyscale(
    image: Any,
    roi: tuple[int, int, int, int] | None = None,
    saturation_threshold: int = 40,
    grey_ratio: float = 0.85,
) -> bool | None:
    """Slot-1 KO check: a KO'd party portrait renders greyscale (low HSV saturation).

    `image` is a BGR ndarray or an image path; `roi` is (x, y, w, h).
    Returns None when cv2/numpy are unavailable or the image cannot be read.
    """
    try:
        import cv2  # type: ignore  # noqa: PLC0415
        import numpy as np  # type: ignore  # noqa: PLC0415
    except ImportError:
        return None
    try:
        img = cv2.imread(str(image)) if isinstance(image, (str, bytes)) or hasattr(image, "__fspath__") else image
        if img is None:
            return None
        if roi is not None:
            x, y, w, h = roi
            img = img[y : y + h, x : x + w]
        if img.size == 0:
            return None
        hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
        low_sat = float(np.count_nonzero(hsv[:, :, 1] < saturation_threshold)) / float(hsv[:, :, 1].size)
        return low_sat >= grey_ratio
    except Exception:
        return None


# --- watchdog --------------------------------------------------------------
class HygieneWatchdog:
    def __init__(
        self,
        config: RunnerConfig,
        focus_probe: FocusProbe | None = None,
        ko_probe: PortraitKoProbe | None = None,
        mutex_probe: MutualExclusionProbe | None = None,
        unlock_probe: UnlockVerifyProbe | None = None,
        max_focus_losses: int = 5,
        clock: Callable[[], float] = time.time,
    ):
        self.config = config
        self.focus_probe = focus_probe or null_focus_probe
        self.ko_probe = ko_probe or null_ko_probe
        self.mutex_probe = mutex_probe or null_mutex_probe
        self.unlock_probe = unlock_probe or trust_unlock_probe
        self.max_focus_losses = max_focus_losses
        self.clock = clock

    def _ev(self, kind: str, action: str, message: str) -> HygieneEvent:
        return HygieneEvent(timestamp=self.clock(), kind=kind, action=action, message=message)

    def check_step(
        self,
        log_state: Any,
        elapsed_sec: float,
        target_id: int,
        other_agent_running: bool = False,
        is_slot1_ko: bool | None = None,
        is_game_focused: bool | None = None,
    ) -> HygieneEvent:
        cfg = self.config
        arrived = bool(getattr(log_state, "arrived_target", False))
        stuck_warnings = int(getattr(log_state, "stuck_warnings", 0))
        focus_losses = int(getattr(log_state, "focus_loss_count", 0))

        if other_agent_running:
            return self._ev("mutual_exclusion", "abort_hop", f"target {target_id}: another agent is driving the game")
        if is_slot1_ko is True:
            return self._ev("slot1_ko", "abort_and_revive", f"target {target_id}: slot 1 KO, revive at Statue")
        if getattr(log_state, "stuck_timeout", False):
            return self._ev("stuck_timeout", "abort_hop", f"target {target_id}: BetterGI stuck-escape timeout")
        if stuck_warnings >= cfg.max_stuck_warnings and not arrived:
            return self._ev(
                "stuck_warning", "abort_hop", f"target {target_id}: {stuck_warnings} stuck warnings >= {cfg.max_stuck_warnings}"
            )
        if elapsed_sec > cfg.hop_timeout_sec:
            return self._ev(
                "hop_timeout", "abort_hop", f"target {target_id}: {elapsed_sec:.1f}s > {cfg.hop_timeout_sec:.1f}s"
            )
        if is_game_focused is False or (focus_losses >= self.max_focus_losses and not arrived):
            return self._ev("focus_lost", "abort_hop", f"target {target_id}: game lost focus ({focus_losses} log hits)")
        if arrived:
            return self._ev("ok", "continue", f"target {target_id}: arrived")
        return self._ev("ok", "continue", f"target {target_id}: progressing ({elapsed_sec:.1f}s)")

    def poll(self, log_state: Any, elapsed_sec: float, target_id: int) -> HygieneEvent:
        """Run all probes and evaluate one step."""
        return self.check_step(
            log_state,
            elapsed_sec,
            target_id,
            other_agent_running=bool(self.mutex_probe()),
            is_slot1_ko=self.ko_probe(),
            is_game_focused=self.focus_probe(),
        )


EVENT_TO_OUTCOME = {
    "stuck_timeout": "stuck_abort",
    "stuck_warning": "stuck_abort",
    "hop_timeout": "timeout",
    "focus_lost": "focus_lost",
    "slot1_ko": "ko_abort",
    "mutual_exclusion": "error",
    "menu_drift": "lumine2_menu_drift",
}
