# genshin-waypoint-pilot Engineering Specification

## 1. Objective & Design Principles
Build a **token-minimal**, testable Python package (`waypoint_pilot`, `src/` layout, Python >= 3.10, **zero mandatory third-party dependencies** so `python -m unittest discover -s tests -v` passes out of the box on both Linux and Windows) that orchestrates hybrid Genshin Impact waypoint unlocking:

1. **Elevation-Aware 3D Planner** (`planner.py`): picks Statues of the Seven first, then ranks Top-K unlocked start points using 3D elevation penalties.
2. **BetterGI 2D Bridge** (`bgi_bridge.py`): generates BetterGI `0.67.0` `AutoPathing` + `ScriptGroup` JSONs and incrementally parses BetterGI Chinese logs.
3. **Deterministic Hygiene Watchdog** (`hygiene.py`): runs every `10–15s` with **0 LLM tokens** via pluggable probes (log, focus, KO, timeout, unlock check), enforces mutual exclusion between BetterGI and Lumine 2, aborts stuck loops early, schedules Statue revives, and trips circuit breakers.
4. **Bounded Lumine 2 Fallback** (`lumine2_fallback.py`): optional tightly capped (`MaxSteps=220`, `60s` timeout) 3D rescue via `start-lumine2.ps1` on a self-hosted inference relay (URL from configuration) with JSONL menu-drift detection.
5. **Supervisor & CLI** (`supervisor.py`, `cli.py`): stateful orchestration with JSON `state.json` persistence, `--dry-run` simulation, and pluggable runners.

> **Important cross-platform rule:** Do NOT import Win32-only libraries (`pywin32`, `ctypes.windll`) or `cv2`/`psutil` at module import time. Keep Windows/OpenCV helpers optional or behind injected probe interfaces so everything imports and passes unit tests cleanly on Linux and Windows.

> **Public-repository rule:** never hardcode machine-specific configuration (install paths, hostnames, IPs, relay URLs, account names). Such fields default to `""` and are supplied by `config.py` (JSON file < `WAYPOINT_PILOT_*` env vars < CLI flags); `config.example.json` contains placeholders only.

---

## 2. Package Layout

```text
genshin-waypoint-pilot/
├── .gitignore
├── pyproject.toml
├── README.md
├── SPEC.md
├── config.example.json
├── src/
│   └── waypoint_pilot/
│       ├── __init__.py
│       ├── __main__.py
│       ├── models.py
│       ├── config.py
│       ├── planner.py
│       ├── bgi_bridge.py
│       ├── hygiene.py
│       ├── lumine2_fallback.py
│       ├── supervisor.py
│       └── cli.py
└── tests/
    ├── __init__.py
    ├── test_planner.py
    ├── test_bgi_bridge.py
    ├── test_config.py
    └── test_hygiene_and_supervisor.py
```

---

## 3. Module Contracts

### 3.1 `models.py`
Dataclasses + JSON persistence helpers:
- `Waypoint`:
  - `id: int`
  - `type: str` (`"TeleportWaypoint"` or `"Goddess"`)
  - `name: str`
  - `country: str`
  - `areas: list[str]`
  - `x: float` (BetterGI East/West = `pos[2]`)
  - `y: float` (BetterGI North/South = `pos[0]`)
  - `h: float` (Elevation = `pos[1]`)
  - `tp_x: float` (`tranPosition[2]` if present else `x`)
  - `tp_y: float` (`tranPosition[0]` if present else `y`)
  - `tp_h: float` (`tranPosition[1]` if present else `h`)
- `CandidateHop`:
  - `start: Waypoint`
  - `target: Waypoint`
  - `dist_2d: float`
  - `dh: float` (`target.h - start.h`)
  - `cost: float`
- `WaypointStatus` (or status literals): `"pending"`, `"unlocked"`, `"quest_locked"`
- `PilotState` (persisted as UTF-8 JSON `state.json`):
  - `unlocked_ids: list[int]` (stored sorted unique or ordered, exposed cleanly with helpers)
  - `quest_locked_ids: list[int]`
  - `failed_hops: dict[str, list[int]]` (maps `str(target_id)` -> list of failed `start_id`s)
  - `history: list[dict]` (append hop attempt records: `target_id`, `start_id`, `backend`, `outcome`, `reason`, `elapsed_sec`, `notes`)
  - `save(path)` & `load(path)` classmethod/functions (creating parent dirs automatically).
- `RunnerConfig`:
  - `tp_path: str = ""` (configured)
  - `country: str = "纳塔"`
  - `map_name: str = "Teyvat"`
  - `top_k: int = 3`
  - `uphill_penalty: float = 8.0`
  - `deep_drop_penalty: float = 1.5`
  - `statue_priority_bonus: float = 0.0` (Statues sorted first cleanly by phase/priority)
  - `hygiene_interval_sec: float = 12.0`
  - `hop_timeout_sec: float = 95.0`
  - `max_stuck_warnings: int = 3`
  - `enable_lumine2: bool = False`
  - `lumine2_timeout_sec: float = 60.0`
  - `lumine2_max_steps: int = 220`
  - `lumine2_game: str = "genshin_impact_cn"`, `lumine2_process_name: str = "YuanShen.exe"`, `lumine2_frame_size: str = "960x540"`
  - `bgi_exe_path: str = ""` (configured)
  - `bgi_group_name: str = "WaypointPilot"`
  - `bgi_folder_name: str = "WaypointPilot"`
  - `bgi_log_dir: str = ""` (configured; empty = `<dir of bgi_exe_path>/log`)
  - `lumine2_script_path: str = ""` (configured)
  - `relay_health_url: str = ""` (configured)
  - `revive_statue_first: bool = True`
- `HopResult`:
  - `success: bool`
  - `outcome: str` (`"unlocked"`, `"stuck_abort"`, `"timeout"`, `"focus_lost"`, `"ko_abort"`, `"error"`, `"lumine2_menu_drift"`, `"dry_run_ok"`)
  - `backend: str` (`"bettergi"` or `"lumine2"` or `"dry_run"`)
  - `start_id: int | None`
  - `target_id: int`
  - `elapsed_sec: float = 0.0`
  - `stuck_count: int = 0`
  - `focus_loss_count: int = 0`
  - `menu_drift_keys: list[str] = field(default_factory=list)`
  - `details: str = ""`
- `HygieneEvent`:
  - `timestamp: float`
  - `kind: str` (`"ok"`, `"stuck_warning"`, `"stuck_timeout"`, `"hop_timeout"`, `"focus_lost"`, `"slot1_ko"`, `"mutual_exclusion"`, `"menu_drift"`, `"unlocked_verified"`)
  - `action: str` (`"continue"`, `"abort_hop"`, `"abort_and_revive"`, `"circuit_break"`)
  - `message: str`

---

### 3.2 `planner.py`
Exact verified `tp.json` schema:
- Top-level JSON: `{"language": ..., "version": ..., "data": [ ... ]}`
- Find map object in `tp["data"]` where `entry.get("mapName") == map_name` (default `"Teyvat"`).
- Filter `entry["points"]` to:
  - `p.get("type") in {"TeleportWaypoint", "Goddess"}`
  - If `country` is non-empty, `p.get("country") == country`
- Coordinate conversion (CRITICAL — verified against BetterGI `0.67.0`):
  - `pos = p["position"]` where `pos = [north_south_y, elevation_h, east_west_x]`
  - BetterGI 2D `x = float(pos[2])`, `y = float(pos[0])`, elevation `h = float(pos[1])`
  - Teleport landing point `tpos = p.get("tranPosition") or pos`: `tp_x = float(tpos[2])`, `tp_y = float(tpos[0])`, `tp_h = float(tpos[1])`
- Cost formula between candidate unlocked `start` and pending `target`:
  - `dist_2d = math.hypot(target.x - start.x, target.y - start.y)`
  - `dh = target.h - start.h`
  - `cost = dist_2d + uphill_penalty * max(0.0, dh) + deep_drop_penalty * max(0.0, -dh - 50.0)`
- Core functions:
  - `load_waypoints(tp_path, country=None, map_name="Teyvat") -> dict[int, Waypoint]`
  - `compute_hop_cost(start: Waypoint, target: Waypoint, uphill_penalty=8.0, deep_drop_penalty=1.5) -> CandidateHop`
  - `rank_candidate_starts(target: Waypoint, unlocked_waypoints: Iterable[Waypoint], failed_start_ids: set[int] | None = None, top_k: int = 3, uphill_penalty: float = 8.0, deep_drop_penalty: float = 1.5) -> list[CandidateHop]`
  - `select_next_target(waypoints: dict[int, Waypoint], state: PilotState, top_k: int = 3, uphill_penalty: float = 8.0, deep_drop_penalty: float = 1.5) -> tuple[Waypoint, list[CandidateHop]] | None`:
    - Seed unlocked set: if `state.unlocked_ids` is empty and any `Goddess` waypoints exist, can take an explicit initial unlocked list/seed; if `unlocked_ids` already contains unlocked IDs, use those; ignore any `target.id` in `unlocked_ids` or `quest_locked_ids`.
    - Wait: handle both cases cleanly! If `state.unlocked_ids` is empty at planning time, treat `Goddess` statues as unlocked roots (so offline `plan` works immediately from Statues like in `tp.json`!) OR allow passing `initial_unlocked_ids` explicitly; exclude any target whose remaining non-failed `rank_candidate_starts` is empty (cannot route without any unlocked non-failed start).
    - **Statue-first ordering:** Any pending `Goddess` target with valid candidate starts is ranked ahead of pending `TeleportWaypoint` targets (both ordered by their best `CandidateHop.cost` ascending).
  - `generate_plan(waypoints, state, top_k=3, uphill_penalty=8.0, deep_drop_penalty=1.5) -> list[tuple[Waypoint, list[CandidateHop]]]`: simulates unlocking each planned target greedily in order (using a working copy of `state`) so CLI `plan` prints an ordered multi-hop itinerary with Top-K candidate starts per target!

---

### 3.3 `bgi_bridge.py`
Exact verified BetterGI `0.67.0` schemas & log markers:
- `build_autopathing_route(start: Waypoint, target: Waypoint, segment_length_m: float = 35.0, route_name: str | None = None) -> dict`:
  - Interpolates from `(start.tp_x, start.tp_y)` to `(target.tp_x, target.tp_y)`:
    - `id=1`: `{"id": 1, "x": round(sx, 4), "y": round(sy, 4), "type": "teleport", "move_mode": "walk", "action": "", "action_params": ""}`
    - Intermediate waypoints (`num_segs = max(1, math.ceil(dist / segment_length_m))`, for `i in 1..num_segs-1`): `type="path"`, `move_mode="dash"`, `action=""`, `action_params=""`
    - Approach point at `(target.tp_x, target.tp_y)`: `type="path"`, `move_mode="walk"`, `action=""`, `action_params=""`
    - Final interaction target at `(target.x, target.y)`: `type="target"`, `move_mode="walk"`, `action="combat_script"`, `action_params="keypress(f),wait(0.4),keypress(f),wait(0.4),keypress(f),wait(1.0)"`
  - `info`:
    ```json
    {
      "name": route_name,
      "type": "collect",
      "version": "1.0",
      "bgi_version": "0.54.3",
      "description": "Auto-unlock <country> <start.id> -> <target.id>",
      "map_name": "Teyvat",
      "map_match_method": "SIFT",
      "tags": [],
      "enable_monster_loot_split": false
    }
    ```
- `build_script_group(group_name: str, folder_name: str, route_filenames: list[str], main_avatar_index: str = "1") -> dict`:
  - Matches BetterGI `ScriptGroup` schema:
    - `index`: `99`, `name`: `group_name`
    - `config.pathingConfig`:
      - `autoRunEnabled: True`
      - `mainAvatarIndex: str(main_avatar_index)`
      - `autoFightEnabled: False`
      - `soloTaskUseFightEnabled: False`
      - `autoPickEnabled: True`
      - `autoSkipEnabled: True`
      - `onlyInTeleportRecover: False`
    - `projects`: list of dicts per filename:
      - `name`, `folderName`, `jsScriptSettingsObject: None`, `index` (1-based), `type: "Pathing"`, `status: "Enabled"`, `schedule: "Daily"`, `runNum: 1`, `allowJsNotification: True`, `allowJsHTTPHash: ""`
- `BgiLogParser` (incremental line/offset parser):
  - Tracks byte/line offset so periodic hygiene polls only read new lines.
  - Parses exact Chinese markers from `better-genshin-impactYYYYMMDD.log`:
    - `开始执行地图追踪任务` -> sets `task_started = True`
    - `开始传送` -> `teleport_started = True`
    - `传送完成` -> `teleport_completed = True`
    - `已到达路径点` -> `arrived_target = True`
    - `疑似卡死，尝试脱离...` -> increments `stuck_warnings += 1`
    - `卡死脱困超时！` -> sets `stuck_timeout = True`
    - `脚本执行结束` -> sets `script_finished = True`
    - `配置组 "{group_name}" 执行结束` (or generic `配置组 ".*" 执行结束`) -> sets `group_finished = True`
    - `当前获取焦点的窗口为:` -> increments `focus_loss_count += 1`, records window name
  - `reset()` / `feed_lines(lines: Iterable[str])` / `poll_file(log_path: Path)` methods.
- `BgiRunner` (supports live subprocess `BetterGI.exe --startGroups "<GroupName>"` cleanly separated behind a runner interface so tests can swap in fake executors without needing Windows GUI).

---

### 3.4 `hygiene.py`
Deterministic periodic watchdog (`0` LLM tokens):
- Defines pluggable probe callables/protocol (`FocusProbe`, `PortraitKoProbe`, `MutualExclusionProbe`, `UnlockVerifyProbe`) with safe defaults when not running live on Windows.
- `HygieneWatchdog(config: RunnerConfig, ...)`:
  - `check_step(log_state, elapsed_sec: float, target_id: int, other_agent_running: bool = False, is_slot1_ko: bool | None = None, is_game_focused: bool | None = None) -> HygieneEvent`:
    - Priority order:
      1. **Mutual exclusion**: if `other_agent_running` is True -> `HygieneEvent(kind="mutual_exclusion", action="abort_hop", ...)`
      2. **Slot 1 KO**: if `is_slot1_ko` is True -> `HygieneEvent(kind="slot1_ko", action="abort_and_revive", ...)`
      3. **Stuck timeout**: if `log_state.stuck_timeout` -> `HygieneEvent(kind="stuck_timeout", action="abort_hop", ...)`
      4. **Repeated stuck warnings**: if `log_state.stuck_warnings >= config.max_stuck_warnings` and not `log_state.arrived_target` -> `HygieneEvent(kind="stuck_warning", action="abort_hop", ...)`
      5. **Wall-clock hop timeout**: if `elapsed_sec > config.hop_timeout_sec` -> `HygieneEvent(kind="hop_timeout", action="abort_hop", ...)`
      6. **Focus loss threshold** (e.g. `is_game_focused is False` or `log_state.focus_loss_count >= 5` and not `arrived_target`) -> `HygieneEvent(kind="focus_lost", action="abort_hop", ...)`
      7. **Arrived / completed** -> `HygieneEvent(kind="ok", action="continue", ...)`
- Also include an optional, dependency-guarded OpenCV helper `is_portrait_greyscale(...)` (imports `cv2`/`numpy` only inside the function if needed, returning `None` if unavailable) OR HSV saturation ratio check for Slot 1 KO detection without ever crashing on systems without `cv2`.

---

### 3.5 `lumine2_fallback.py`
Bounded 3D rescue wrapper (only invoked when `config.enable_lumine2` is True and BGI Top-K starts fail):
- `check_relay_health(url: str, timeout_sec=5.0) -> dict` (`url` comes from `config.relay_health_url`; empty -> not ok):
  - Uses `urllib.request` with `urllib.request.ProxyHandler({})` (always bypasses local HTTP/HTTPS proxies!).
  - Verifies `status == "ok"` and `busy is False`.
- `build_lumine2_command(config: RunnerConfig, target: Waypoint, direction_hint: str = "", execution_data_path: str = "execution_data/pilot_rescue.jsonl") -> list[str]`:
  - Builds bounded PowerShell / Python CLI invocation to `start-lumine2.ps1`:
    - `-Game config.lumine2_game` (default `genshin_impact_cn`)
    - `-ProcessName config.lumine2_process_name` (default `YuanShen.exe`)
    - `-FrameSize config.lumine2_frame_size` (default `960x540`)
    - `-UserMousePauseMs 1500`
    - `-StartDelay 3`
    - `-MaxSteps str(config.lumine2_max_steps)` (default `220`)
    - `-ExecutionDataPath execution_data_path`
    - `-Instruction` focused prompt using Yelan (`1`) `E` sprint toward anchor + explicit ban on `F1`/`G`/`J`/`C`/`B`/`Tab` and ignoring combat/chests.
- `analyze_lumine2_jsonl(jsonl_path: Path, drift_threshold: int = 3) -> dict`:
  - Parses JSONL rows cleanly (handles partial/corrupted trailing line gracefully):
    - Counts `total_rows`, `executed`, `errors` (`inference_status == "error"` or `"error"` in row).
    - Extracts key slice counts from `action_string` (nested list `[[[dx, dy, wheel], [keys...]], ...]`).
    - Computes latency stats (`min`, `median`, `p95`, `max`) on `inference_latency_ms`.
    - Detects **menu drift**: counts menu keys (`f1`, `g`, `j`, `c`, `b`, `f2`, `f3`, `f4`, `f5`) or menu-opening keywords in `thought`; flags `menu_drift=True` if count `>= drift_threshold`.
- `Lumine2Runner` interface supporting wall timeout (`config.lumine2_timeout_sec = 60.0`) + pluggable fake runner for offline tests.

---

### 3.6 `supervisor.py` & `cli.py`
- `WaypointSupervisor`:
  - Coordinates `select_next_target()` -> up to `top_k` candidate starts via BGI under `HygieneWatchdog` -> verify unlock (`verify_unlocked(target)` probe; if `bgi_res.outcome == "unlocked"`, default verification checks probe or trusts mock result cleanly).
  - On KO (`abort_and_revive`), invokes optional `revive_handler()` before continuing.
  - On failed BGI hop, records `start.id` in `state.failed_hops[str(target.id)]` and immediately tries the next higher-ranked start!
  - If all `<= top_k` starts fail and `config.enable_lumine2` is True: checks mutual exclusion (`bgi_running == False`), checks relay health, runs bounded Lumine 2 rescue, checks menu-drift / unlock probe.
  - If target still not unlocked after all candidates + (if enabled) Lumine 2 fallback -> adds `target.id` to `state.quest_locked_ids` (circuit breaker) and persists `state.json`.
  - Saves `state.json` after every target attempt so interrupted runs resume cleanly.
- `cli.py`:
  - Subcommands via `argparse`:
    - `plan`: `--tp-path`, `--country`, `--map-name`, `--top-k`, `--uphill-penalty`, `--deep-drop-penalty`, `--state-path` (optional), `--limit` (default `15`). Prints Statues/waypoints count and ordered itinerary with Top-K candidate starts (`dist`, `dH`, `cost`).
    - `run`: `--tp-path`, `--country`, `--map-name`, `--top-k`, `--state-path`, `--dry-run` / `--live`, `--max-targets`, `--enable-lumine2`, `--hygiene-interval`, `--hop-timeout`. Note: `--dry-run` uses deterministic simulated BGI/hygiene runners that log a simulated progression without touching Windows GUI or sending any game input! `--live` refuses to start if `--dry-run` is not set AND OS/paths are missing (clear error message).
    - `status`: `--state-path`, `--tp-path` (optional). Prints counts of unlocked, quest_locked, remaining pending, and recent hop history.

---

## 4. Required Unit & Integration Tests (`tests/`)
All tests MUST use standard library `unittest` (no `pytest`-only fixtures) so `python -m unittest discover -s tests -v` passes with zero external packages:
1. `tests/test_planner.py`:
   - Parses sample `tp.json` verifying coordinate transpose (`x = pos[2], y = pos[0], h = pos[1]`).
   - Verifies Statues (`Goddess`) are ordered before regular `TeleportWaypoint`s.
   - Verifies elevation penalty picks a slightly farther higher/flat `start` over a closer cliff-bottom `start` (`dH = +80m`).
   - Verifies failed starts in `state.failed_hops` are excluded from `rank_candidate_starts`.
2. `tests/test_bgi_bridge.py`:
   - Verifies `build_autopathing_route` exact `info` (`type="collect"`, `map_name="Teyvat"`, `map_match_method="SIFT"`) and `positions` (`teleport` -> `dash` segments `<= 35m` -> `walk` -> `target` `combat_script`).
   - Verifies `build_script_group` structure (`pathingConfig.autoFightEnabled=False`, `mainAvatarIndex="1"`, `projects` list).
   - Verifies `BgiLogParser` incrementally handles chunked Chinese log lines (`疑似卡死，尝试脱离...`, `卡死脱困超时！`, `当前获取焦点的窗口为:`, `脚本执行结束`, `配置组 "WaypointPilot" 执行结束`).
3. `tests/test_hygiene_and_supervisor.py`:
   - Hygiene watchdog tests: `max_stuck_warnings` abort, `stuck_timeout` immediate abort, `hop_timeout` abort, `slot1_ko` triggers `abort_and_revive`, `mutual_exclusion` aborts if both run.
   - Lumine 2 JSONL analyzer tests: detects `menu_drift=True` when `f1`/`g` appear `>= 3` times, computes latency quantiles and counts key slices accurately.
   - Full supervisor tests:
     - First start hits stuck abort -> retries 2nd elevation-ranked start -> succeeds -> marks unlocked and persists `state.json`.
     - Exhausts Top-K starts -> invokes bounded Lumine 2 fallback (`enable_lumine2=True`) -> verifies mutual exclusion & either unlocks or trips `quest_locked` circuit breaker cleanly.
     - State resume test: reloading `state.json` skips already-unlocked and `quest_locked` waypoints.
     - CLI smoke tests via `subprocess` / `cli.main`: `plan` and `run --dry-run --max-targets 3` on a temp synthetic `tp.json` exit `0`.
