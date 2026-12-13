"""Cross-platform compatibility tests covering macOS, Windows, and Linux branches."""
from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from xhs_research.browser_selection import switch_browser
from xhs_research.cli import notify
from xhs_research.config import Config
from xhs_research.control import RequestGate
from xhs_research.demo import FakeClock
from xhs_research.errors import SetupError, StopRun
from xhs_research.platform_env import browser_path, environment_issues, venv_python
from xhs_research.runtime import is_within_active_hours, keep_awake, next_active_window_start, process_lock
from xhs_research.schedule import create_schedule
from xhs_research.store import Store


class CrossPlatformTests(unittest.TestCase):
    def test_browser_path_and_env_issues_across_macos_windows_linux(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Windows Chrome + Edge detection
            chrome_exe = root / "Google" / "Chrome" / "Application" / "chrome.exe"
            chrome_exe.parent.mkdir(parents=True)
            chrome_exe.write_bytes(b"exe")
            env_win = {"PROGRAMFILES": str(root)}
            self.assertEqual(browser_path("chrome", platform="win32", env=env_win), chrome_exe)
            self.assertIsNone(browser_path("msedge", platform="win32", env=env_win))
            self.assertEqual(environment_issues("chrome", "Asia/Shanghai", platform="win32", env=env_win), [])
            self.assertTrue(environment_issues("msedge", "Asia/Shanghai", platform="win32", env=env_win))

            # Linux browser detection & DISPLAY warning
            which_map = {"google-chrome": "/usr/bin/google-chrome"}
            self.assertEqual(
                browser_path("chrome", platform="linux", which=which_map.get),
                Path("/usr/bin/google-chrome"),
            )
            self.assertEqual(
                environment_issues("chrome", "Asia/Shanghai", platform="linux", env={"DISPLAY": ":0"}, which=which_map.get),
                [],
            )
            linux_headless = environment_issues("chrome", "Asia/Shanghai", platform="linux", env={}, which=which_map.get)
            self.assertTrue(any("DISPLAY" in msg for msg in linux_headless))

            # venv_python path per OS
            self.assertEqual(venv_python(root, platform="win32"), root / ".venv" / "Scripts" / "python.exe")
            self.assertEqual(venv_python(root, platform="linux"), root / ".venv" / "bin" / "python")
            self.assertEqual(venv_python(root, platform="darwin"), root / ".venv" / "bin" / "python")

    def test_browser_profile_isolation_and_switch_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg_path = root / "config.json"
            cfg_path.write_text(json.dumps({"browser_channel": "chrome"}), encoding="utf-8")
            cfg = Config.load(cfg_path)
            self.assertEqual(cfg.browser_profile, cfg.state_dir / "browser-profile")
            with patch("xhs_research.browser_selection.browser_path", return_value=Path("/fake/msedge")):
                switch_browser(cfg_path, "msedge")
            updated = Config.load(cfg_path)
            self.assertEqual(updated.browser_channel, "msedge")
            self.assertEqual(updated.browser_profile, updated.state_dir / "browser-profile-msedge")
            switch_browser(cfg_path, "chromium")
            updated = Config.load(cfg_path)
            self.assertEqual(updated.browser_channel, "chromium")
            self.assertEqual(updated.browser_profile, updated.state_dir / "browser-profile-chromium")

    def test_active_hours_helpers_and_gate_preflight(self):
        tz = ZoneInfo("Asia/Shanghai")
        day_ts = datetime(2026, 12, 8, 15, 30, tzinfo=tz).timestamp()
        late_ts = datetime(2026, 12, 8, 22, 5, tzinfo=tz).timestamp()
        early_ts = datetime(2026, 12, 8, 3, 15, tzinfo=tz).timestamp()
        self.assertTrue(is_within_active_hours(day_ts, [9, 22], "Asia/Shanghai"))
        self.assertFalse(is_within_active_hours(late_ts, [9, 22], "Asia/Shanghai"))
        self.assertFalse(is_within_active_hours(early_ts, [9, 22], "Asia/Shanghai"))
        self.assertEqual(next_active_window_start(early_ts, [9, 22], "Asia/Shanghai"),
                         datetime(2026, 12, 8, 9, 0, tzinfo=tz).timestamp())
        self.assertEqual(next_active_window_start(late_ts, [9, 22], "Asia/Shanghai"),
                         datetime(2026, 12, 9, 9, 0, tzinfo=tz).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(root=Path(tmp), active_hours=[9, 22])
            store = Store(config.state_dir)
            clock = FakeClock()
            clock.timestamp = late_ts
            try:
                gate = RequestGate(store, config, clock, lambda *_: None)
                with self.assertRaisesRegex(StopRun, "outside_active_hours"):
                    gate.preflight()
            finally:
                store.close()

    def test_schedule_non_darwin_install_reports_cross_platform_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(root=Path(tmp))
            with patch("xhs_research.schedule.sys.platform", "win32"):
                # Generating plist without install succeeds without POSIX-only getuid.
                path = create_schedule(Path(tmp) / "config.json", config, install=False)
                self.assertTrue(path.is_file())
                with self.assertRaisesRegex(SetupError, "Windows/Linux"):
                    create_schedule(Path(tmp) / "config.json", config, install=True)

    def test_run_lifecycle_detects_unclean_exit_and_keep_awake_is_safe(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(root=Path(tmp))
            store = Store(config.state_dir)
            try:
                store.start_run(100.0, "run")
                store.touch_run(140.0)
                self.assertEqual(store.get("last_run")["last_activity_at"], 140.0)
                # Second start without finish marks previous run as interrupted.
                store.start_run(200.0, "run")
                self.assertEqual(store.get("previous_run")["reason"], "unclean_exit")
                store.finish_run(250.0, "target_reached")
                self.assertEqual(store.get("last_run")["state"], "stopped")
            finally:
                store.close()
            with process_lock(config.state_dir):
                with self.assertRaisesRegex(StopRun, "another_process_is_running"):
                    with process_lock(config.state_dir):
                        pass
            with keep_awake(lambda *_: None) as active:
                self.assertIsInstance(active, bool)

    def test_notify_branches_never_raise(self):
        with patch("xhs_research.cli.subprocess.run") as run_mock:
            with patch("xhs_research.cli.sys.platform", "win32"):
                notify("win test")
            run_mock.assert_not_called()
            with patch("xhs_research.cli.sys.platform", "linux"), \
                 patch.dict("os.environ", {"DISPLAY": ":0"}, clear=False), \
                 patch("xhs_research.cli.shutil.which", return_value="/usr/bin/notify-send"):
                notify("linux test")
            run_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
