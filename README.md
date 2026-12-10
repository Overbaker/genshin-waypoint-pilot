# genshin-waypoint-pilot

Token-minimal hybrid Genshin Impact teleport-waypoint unlocking orchestrator built around four layers:

1. **Elevation-Aware 3D Graph Planner (`planner.py`)**  
   Reads BetterGI's `tp.json` (`x = pos[2]`, `y = pos[0]`, `h = pos[1]`), prioritizes Statues of the Seven (`Goddess`) to clear map fog, and ranks Top-K (`K=3`) unlocked candidate starts using an uphill-penalized cost metric so cliff climbs are replaced by downhill/flat approaches when an alternate start exists.
2. **BetterGI 2D Pathing Bridge (`bgi_bridge.py`)**  
   Generates BetterGI `0.67.0` `AutoPathing` (`info.type = "collect"`) and `ScriptGroup` JSONs, runs `BetterGI.exe --startGroups "<GroupName>"`, and incrementally tails `better-genshin-impactYYYYMMDD.log` for verified Chinese execution markers.
3. **Deterministic Periodic Hygiene Watchdog (`hygiene.py`)**  
   Polls every 10–15 seconds using **0 LLM tokens** (log markers, foreground focus check, wall-clock timeout, optional OpenCV Slot-1 KO check, menu check, and mutual exclusion enforcement) to abort stalled hops early, trigger Statue revival recovery, and circuit-break unopenable targets into `quest_locked`.
4. **Bounded Lumine 2 3D Rescue (`lumine2_fallback.py`)**  
   Optional fallback wrapper for Lumine 2's `start-lumine2.ps1` (`960x540`, `MaxSteps=220`, 60s wall cap) routed to a self-hosted inference relay (`0` cloud tokens), with JSONL telemetry checks for menu drift (`f1`, `g`, `j`, `c`) and error spikes.

## Configuration

No machine-specific paths, hosts or URLs are hardcoded. Settings resolve in this order (later wins):

1. built-in defaults (`RunnerConfig`; paths and relay URL default to empty)
2. a JSON config file: `--config <file>`, else `$WAYPOINT_PILOT_CONFIG`, else `./waypoint_pilot.json`
3. environment variables `WAYPOINT_PILOT_<KEY>` (e.g. `WAYPOINT_PILOT_TP_PATH`, `WAYPOINT_PILOT_RELAY_HEALTH_URL`)
4. CLI flags

```bash
cp config.example.json waypoint_pilot.json   # git-ignored; fill in the <...> placeholders
```

`--live` refuses to start until `tp_path` and `bgi_exe_path` (plus `lumine2_script_path` and `relay_health_url` when Lumine 2 is enabled) are configured and exist.

## CLI Usage

```bash
# Inspect elevation-aware Top-K unlock plan on real tp.json (tp_path from waypoint_pilot.json)
PYTHONPATH=src python -m waypoint_pilot plan --country 纳塔 --top-k 3

# Run deterministic offline simulation (or pass --tp-path <path/to/tp.json>)
PYTHONPATH=src python -m waypoint_pilot run --country 纳塔 --dry-run --max-targets 5 --state-path scratch_state.json

# Check persisted unlock/circuit-breaker status
PYTHONPATH=src python -m waypoint_pilot status --state-path scratch_state.json
```

## Running Tests

```bash
PYTHONPATH=src python -m unittest discover -s tests -v
```

