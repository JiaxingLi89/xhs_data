import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from xhs_research.batches import automatic_collect, wake_existing
from xhs_research.config import Config
from xhs_research.demo import FakeClock
from xhs_research.store import Store


class AutomaticTests(unittest.IsolatedAsyncioTestCase):
    async def test_rest_and_terminal_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(root=Path(tmp), auto_restart_batches=True)
            store = Store(config.state_dir)
            clock = FakeClock()
            starts = []
            async def collect(*args):
                starts.append(clock.now())
                return 'per_run_request_limit' if len(starts) == 1 else 'target_reached'
            try:
                with patch('xhs_research.batches.random.uniform', return_value=9000):
                    await automatic_collect(config, store, 'run', collect, clock)
                self.assertEqual(starts[1] - starts[0], 9000)
                self.assertEqual(store.get('automatic_batches')['state'], 'stopped')
                self.assertFalse((config.state_dir / 'batch-endpoint.json').exists())
            finally:
                store.close()

    async def test_running_wake_does_not_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(root=Path(tmp), auto_restart_batches=True)
            store = Store(config.state_dir)
            async def collect(*args):
                self.assertTrue(await asyncio.to_thread(wake_existing, config.state_dir))
                return 'target_reached'
            try:
                await automatic_collect(config, store, 'run', collect, FakeClock())
            finally:
                store.close()

    def test_configuration(self):
        Config(auto_restart_batches=True, active_hours=[7, 23]).validate()
        with self.assertRaises(ValueError):
            Config(auto_restart_batches=True).validate()
        for kwargs in ({'continuous_daily': True}, {'quota_mode': 'rolling'}, {'batch_rest_seconds': [0, 1]}):
            with self.assertRaises(ValueError):
                Config(auto_restart_batches=True, active_hours=[7, 23], **kwargs).validate()

    async def test_manual_wake_and_daily_quota(self):
        from xhs_research.runtime import next_midnight
        for exhausted in (False, True):
            with tempfile.TemporaryDirectory() as tmp:
                config = Config(root=Path(tmp), auto_restart_batches=True)
                store = Store(config.state_dir)
                clock = FakeClock()
                initial = clock.now()
                starts = []
                original_sleep = clock.sleep
                woke = False
                async def sleep(seconds):
                    nonlocal woke
                    if not woke:
                        woke = True
                        self.assertTrue(await asyncio.to_thread(wake_existing, config.state_dir))
                    await original_sleep(seconds)
                clock.sleep = sleep
                async def collect(*args):
                    starts.append(clock.now())
                    return 'daily_request_limit' if len(starts) == 1 and exhausted else ('per_run_request_limit' if len(starts) == 1 else 'target_reached')
                try:
                    with patch.object(store, 'count_requests', return_value=config.daily_requests if exhausted else 0):
                        await automatic_collect(config, store, 'run', collect, clock)
                    if exhausted:
                        self.assertGreaterEqual(starts[1], next_midnight(initial, config.timezone))
                    else:
                        self.assertLess(starts[1] - initial, 9000)
                finally:
                    store.close()

    async def test_active_hours_sleeps_until_next_morning_window(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        with tempfile.TemporaryDirectory() as tmp:
            config = Config(root=Path(tmp), auto_restart_batches=True, active_hours=[9, 22])
            store = Store(config.state_dir)
            clock = FakeClock()
            tz = ZoneInfo('Asia/Shanghai')
            # Start at 23:00 Beijing time (outside [9, 22]).
            clock.timestamp = datetime(2026, 12, 8, 23, 0, tzinfo=tz).timestamp()
            starts = []
            async def collect(*args):
                starts.append(clock.now())
                return 'outside_active_hours' if len(starts) == 1 else 'target_reached'
            try:
                with patch('xhs_research.batches.random.uniform', return_value=600):
                    await automatic_collect(config, store, 'run', collect, clock)
                expected = datetime(2026, 12, 9, 9, 10, tzinfo=tz).timestamp()
                self.assertEqual(starts[1], expected)
            finally:
                store.close()
