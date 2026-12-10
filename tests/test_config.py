import json
import os
import re
import unittest
from dataclasses import fields
from pathlib import Path

try:
    from tests._fixtures import TempDirMixin
except ImportError:
    from _fixtures import TempDirMixin

from waypoint_pilot.config import ConfigError, load_config, missing_live_settings
from waypoint_pilot.models import RunnerConfig

REPO = Path(__file__).resolve().parents[1]


class LoadConfigTest(TempDirMixin, unittest.TestCase):
    def write(self, data, name="cfg.json"):
        p = Path(self.tmp) / name
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        return p

    def test_precedence_file_env_overrides(self):
        p = self.write({"tp_path": "file.json", "top_k": 5, "enable_lumine2": True, "_comment": "ignored"})
        env = {"WAYPOINT_PILOT_TOP_K": "4", "WAYPOINT_PILOT_HOP_TIMEOUT_SEC": "30.5"}
        cfg = load_config(p, env=env, overrides={"top_k": 2, "country": None})
        self.assertEqual(cfg.tp_path, "file.json")
        self.assertEqual(cfg.top_k, 2)  # override > env > file
        self.assertEqual(cfg.hop_timeout_sec, 30.5)
        self.assertIs(cfg.enable_lumine2, True)
        self.assertEqual(cfg.country, RunnerConfig().country)  # None override ignored
        self.assertEqual(load_config(p, env=env).top_k, 4)

    def test_config_path_from_env_and_cwd(self):
        p = self.write({"relay_health_url": "http://relay.invalid/health"})
        cfg = load_config(env={"WAYPOINT_PILOT_CONFIG": str(p)})
        self.assertEqual(cfg.relay_health_url, "http://relay.invalid/health")
        cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            self.assertEqual(load_config(env={}).tp_path, "")  # no ./waypoint_pilot.json yet
            self.write({"tp_path": "local.json"}, name="waypoint_pilot.json")
            self.assertEqual(load_config(env={}).tp_path, "local.json")
        finally:
            os.chdir(cwd)

    def test_errors(self):
        with self.assertRaises(ConfigError):
            load_config(Path(self.tmp) / "missing.json", env={})
        with self.assertRaises(ConfigError):
            load_config(self.write({"tp_pathh": "typo"}), env={})
        with self.assertRaises(ConfigError):
            load_config(env={"WAYPOINT_PILOT_TOP_K": "three"})
        with self.assertRaises(ConfigError):
            load_config(env={"WAYPOINT_PILOT_ENABLE_LUMINE2": "maybe"})
        with self.assertRaises(ConfigError):
            load_config(self.write([1, 2]), env={})

    def test_bool_env_values(self):
        self.assertTrue(load_config(env={"WAYPOINT_PILOT_ENABLE_LUMINE2": "yes"}).enable_lumine2)
        self.assertFalse(load_config(env={"WAYPOINT_PILOT_ENABLE_LUMINE2": "0"}).enable_lumine2)

    def test_missing_live_settings(self):
        self.assertEqual(missing_live_settings(RunnerConfig()), ["tp_path", "bgi_exe_path"])
        cfg = RunnerConfig(tp_path="a", bgi_exe_path="b", enable_lumine2=True)
        self.assertEqual(missing_live_settings(cfg), ["lumine2_script_path", "relay_health_url"])

    def test_log_dir_derived_from_exe(self):
        cfg = RunnerConfig(bgi_exe_path=os.path.join("opt", "BetterGI", "BetterGI.exe"))
        self.assertEqual(cfg.resolved_bgi_log_dir(), os.path.join("opt", "BetterGI", "log"))
        self.assertEqual(RunnerConfig().resolved_bgi_log_dir(), "")


class NoHardcodedConfigTest(unittest.TestCase):
    """Guard for the public repository: no machine-specific values in tracked sources."""

    PATTERNS = [
        re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b"),  # IPv4 literals
        re.compile(r"\b[A-Za-z]:[\\/]"),  # Windows drive paths
        re.compile(r"https?://(?!relay\.invalid|<relay-host>|github\.com|hapi\.run)[^\s\"'`)]+"),
    ]
    FILES = ["README.md", "SPEC.md", "config.example.json", "pyproject.toml"]

    def candidates(self):
        files = [REPO / f for f in self.FILES]
        files += sorted((REPO / "src").rglob("*.py"))
        files += sorted((REPO / "tests").rglob("*.py"))
        return [f for f in files if f.exists() and f.name != "test_config.py"]

    def test_no_hardcoded_hosts_or_paths(self):
        hits = []
        for f in self.candidates():
            for n, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                for pat in self.PATTERNS:
                    if pat.search(line):
                        hits.append(f"{f.relative_to(REPO)}:{n}: {line.strip()}")
        self.assertEqual(hits, [])

    def test_machine_specific_defaults_are_empty(self):
        cfg = RunnerConfig()
        for name in ("tp_path", "bgi_exe_path", "bgi_log_dir", "lumine2_script_path", "relay_health_url"):
            self.assertEqual(getattr(cfg, name), "", name)

    def test_example_config_covers_only_known_keys(self):
        data = json.loads((REPO / "config.example.json").read_text(encoding="utf-8"))
        known = {f.name for f in fields(RunnerConfig)}
        self.assertEqual({k for k in data if not k.startswith("_")} - known, set())


if __name__ == "__main__":
    unittest.main()
