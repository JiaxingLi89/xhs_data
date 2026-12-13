import asyncio
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from xhs_research import cli
from xhs_research.batches import automatic_collect, wake_existing
from xhs_research.config import Config
from xhs_research.control import RequestGate
from xhs_research.demo import FakeClock
from xhs_research.errors import RiskBlocked, StopRun
from xhs_research.store import Store


class RiskHaltTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.config = Config(root=self.root, active_hours=[7, 23])
        self.store = Store(self.config.state_dir)
        self.clock = FakeClock()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    async def test_risk_blocked_sets_halt_and_requires_explicit_acknowledgement_after_cooldown(self):
        gate = RequestGate(self.store, self.config, self.clock)

        async def blocked():
            raise RiskBlocked("rate_limited", 3600)

        with self.assertRaises(RiskBlocked):
            await gate.call("search", blocked)

        halt = self.store.risk_halt_state()
        self.assertIsNotNone(halt)
        self.assertEqual(halt["reason"], "rate_limited")
        self.assertEqual(halt["count"], 1)
        self.assertEqual(self.store.status("2026-12-13")["risk_halt"]["reason"], "rate_limited")

        with self.assertRaisesRegex(StopRun, "risk_halt:rate_limited"):
            self.store.check_pause(self.clock.now())

        # Before cooldown expires, even acknowledged resume is rejected and halt remains intact.
        self.clock.timestamp += 100
        with self.assertRaisesRegex(StopRun, "cooldown_not_finished"):
            self.store.resume(self.clock.now(), acknowledge_risk=True)
        self.assertIsNotNone(self.store.risk_halt_state())

        # After cooldown expires, ordinary resume is still rejected.
        self.clock.timestamp += 3600
        with self.assertRaisesRegex(StopRun, "risk_halt_requires_acknowledgement"):
            self.store.resume(self.clock.now())
        self.assertIsNotNone(self.store.risk_halt_state())

        # Explicit acknowledgement clears both risk_halt and pause and records an audit event.
        self.store.resume(self.clock.now(), acknowledge_risk=True)
        self.assertIsNone(self.store.risk_halt_state())
        self.assertIsNone(self.store.get("pause"))
        events = [r[0] for r in self.store.db.execute("SELECT code FROM events ORDER BY id")]
        self.assertIn("risk_halt:rate_limited", events)
        self.assertIn("risk_halt_acknowledged", events)

    def test_legacy_risk_pause_counts_as_risk_halt_while_protocol_pause_does_not(self):
        self.store.set("pause", {"reason": "verification_or_access_restriction", "since": 100, "until": 200})
        with self.assertRaisesRegex(StopRun, "risk_halt:verification_or_access_restriction"):
            self.store.check_pause(300)
        with self.assertRaisesRegex(StopRun, "risk_halt_requires_acknowledgement"):
            self.store.resume(300)
        self.store.resume(300, acknowledge_risk=True)
        self.assertIsNone(self.store.risk_halt_state())

        # Ordinary protocol pause still clears with plain resume.
        self.store.pause(400, "protocol_error")
        self.assertIsNone(self.store.risk_halt_state())
        self.store.resume(401)
        self.assertIsNone(self.store.get("pause"))

    def test_cli_halt_and_interactive_acknowledge_phrase(self):
        cfg_path = self.root / "config.json"
        cfg_path.write_text(json.dumps({"active_hours": [7, 23], "auto_restart_batches": False}), encoding="utf-8")
        self.store.close()

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--config", str(cfg_path), "halt"])
        self.assertEqual(code, 0)
        self.assertIn("已登记账号违规预警", out.getvalue())

        # Plain resume is refused.
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["--config", str(cfg_path), "resume"])
        self.assertEqual(code, 0)
        self.assertIn("普通 resume 不能解除", out.getvalue())

        # Wrong confirmation phrase keeps risk_halt active.
        out = io.StringIO()
        with patch("builtins.input", return_value="随便输入"), contextlib.redirect_stdout(out):
            code = cli.main(["--config", str(cfg_path), "resume", "--acknowledge-risk"])
        self.assertEqual(code, 0)
        self.assertIn("确认短语不一致", out.getvalue())

        reopened = Store(self.config.state_dir)
        try:
            self.assertEqual(reopened.risk_halt_state()["reason"], "manual_account_warning")
        finally:
            reopened.close()

        # Exact confirmation phrase clears risk_halt.
        out = io.StringIO()
        with patch("builtins.input", return_value=cli.RISK_ACK_PHRASE), contextlib.redirect_stdout(out):
            code = cli.main(["--config", str(cfg_path), "resume", "--acknowledge-risk"])
        self.assertEqual(code, 0)
        self.assertIn("暂停已解除", out.getvalue())

        reopened = Store(self.config.state_dir)
        try:
            self.assertIsNone(reopened.risk_halt_state())
        finally:
            reopened.close()
        self.store = Store(self.config.state_dir)

    async def test_batch_supervisor_refuses_new_batches_and_stops_on_ipc_halt(self):
        cfg = Config(root=self.root, auto_restart_batches=True, active_hours=[7, 23])

        # Case 1: risk_halt occurs during batch 1 -> supervisor exits without starting batch 2.
        calls = 0

        async def collect_hits_risk(*_args):
            nonlocal calls
            calls += 1
            self.store.halt_for_risk(self.clock.now(), "platform_security_restriction")
            return "访问受限：platform_security_restriction"

        with contextlib.redirect_stdout(io.StringIO()):
            await automatic_collect(cfg, self.store, "run", collect_hits_risk, self.clock)
        self.assertEqual(calls, 1)
        self.assertEqual(self.store.get("automatic_batches")["state"], "stopped")

        # Case 2: supervisor already waiting between batches -> IPC 'halt' stops it immediately.
        self.store.resume(self.clock.now(), acknowledge_risk=True)
        starts = []
        original_sleep = self.clock.sleep
        sent_halt = False

        async def sleep_and_halt(seconds):
            nonlocal sent_halt
            if not sent_halt:
                sent_halt = True
                self.store.halt_for_risk(self.clock.now(), "manual_account_warning")
                self.assertTrue(await asyncio.to_thread(wake_existing, cfg.state_dir, "halt"))
            await original_sleep(seconds)

        self.clock.sleep = sleep_and_halt

        async def collect_ok(*_args):
            starts.append(self.clock.now())
            return "per_run_request_limit"

        with contextlib.redirect_stdout(io.StringIO()):
            await automatic_collect(cfg, self.store, "run", collect_ok, self.clock)
        self.assertEqual(len(starts), 1)
        self.assertEqual(self.store.get("automatic_batches")["state"], "stopped")

    def test_repo_default_config_is_safe(self):
        repo_cfg = Config.load(Path(__file__).resolve().parents[1] / "config.json")
        self.assertFalse(repo_cfg.auto_restart_batches)
        self.assertEqual(repo_cfg.active_hours, [7, 23])
