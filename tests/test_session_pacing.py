import random
import tempfile
import unittest
from pathlib import Path

from xhs_research.batches import automatic_collect
from xhs_research.config import Config
from xhs_research.control import RequestGate, SessionManager, pacing_interval
from xhs_research.demo import DemoAdapter, FakeClock
from xhs_research.engine import Engine
from xhs_research.errors import StopRun
from xhs_research.monthly import fingerprint, summary
from xhs_research.store import Store

PACING = {
    "session_minutes": [20, 40],
    "requests_per_session": [25, 40],
    "break_minutes": [60, 150],
    "interval_seconds": {"search": [40, 120], "detail": [60, 150], "comments": [15, 45]},
    "long_pause_probability": 0.1,
    "long_pause_seconds": [180, 480],
}


class SessionPacingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.config = Config(root=Path(self.temp.name), notes_per_run=15, requests_per_run=90,
                             daily_requests_pilot=700, run_timeout_seconds=14400,
                             session_pacing=dict(PACING))
        self.config.validate()
        self.store = Store(self.config.state_dir)
        self.clock = FakeClock()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_validation(self):
        for bad in [{**PACING, "unknown": 1},
                    {**PACING, "interval_seconds": {**PACING["interval_seconds"], "comments": [5, 30]}},
                    {**PACING, "break_minutes": [10, 20]},
                    {**PACING, "requests_per_session": [0, 10]},
                    {**PACING, "long_pause_probability": 2}]:
            with self.assertRaises(ValueError):
                Config(root=Path(self.temp.name), session_pacing=bad).validate()
        with self.assertRaises(ValueError):
            Config(root=Path(self.temp.name), comment_pages_per_note=0).validate()
        with self.assertRaises(ValueError):
            Config(root=Path(self.temp.name), session_pacing=dict(PACING), continuous_daily=True).validate()

    def test_intervals_respect_bounds_and_kind(self):
        rng = random.Random(1)
        no_long = {**PACING, "long_pause_probability": 0}
        comments = [pacing_interval(no_long, "comments", rng) for _ in range(500)]
        details = [pacing_interval(no_long, "detail", rng) for _ in range(500)]
        self.assertTrue(all(15 <= d <= 45 for d in comments))
        self.assertTrue(all(60 <= d <= 150 for d in details))
        # Skewed towards the short end of the range.
        self.assertLess(sum(comments) / len(comments), 30)
        auth = [pacing_interval(no_long, "auth_check", rng) for _ in range(50)]
        self.assertTrue(all(60 <= d <= 150 for d in auth))
        with_long = [pacing_interval(PACING, "comments", rng) for _ in range(1000)]
        self.assertTrue(any(d >= 180 for d in with_long))

    async def test_gate_session_limits(self):
        gate = RequestGate(self.store, self.config, self.clock, lambda *_: None)
        self.assertTrue(25 <= gate.request_limit <= 40)
        self.assertLessEqual(gate.deadline - self.clock.now(), 40 * 60 + 1)

        async def ok():
            return True
        with self.assertRaisesRegex(StopRun, "per_run_request_limit|run_window_finished"):
            for _ in range(100):
                await gate.call("comments", ok)
        self.assertLessEqual(gate.run_requests, gate.request_limit)

    def test_comment_page_cap_marks_complete(self):
        self.config.comment_pages_per_note = 2
        self.store.db.execute("INSERT INTO notes(note_id,token,source,found_at) VALUES('n1','t','s',0)")
        page = lambda p: [{"id": "c%d-%d" % (p, i), "content": "x"} for i in range(10)]
        self.store.save_comments_page("n1", "", "cur1", page(1), True, 1, self.config)
        row = self.store.db.execute("SELECT state,reason FROM notes WHERE note_id='n1'").fetchone()
        self.assertEqual((row["state"], row["reason"]), ("comments", ""))
        self.store.save_comments_page("n1", "cur1", "cur2", page(2), True, 2, self.config)
        row = self.store.db.execute("SELECT state,reason FROM notes WHERE note_id='n1'").fetchone()
        self.assertEqual((row["state"], row["reason"]), ("complete", "comment_cap"))
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM comments").fetchone()[0], 20)

    def test_new_options_do_not_change_monthly_fingerprint(self):
        policy = {"start_month": "2021-11", "end_month": "2025-12", "notes_per_group_month": 10,
                  "max_search_pages_per_keyword": 12}
        plain = Config(root=Path(self.temp.name), monthly_sampling=dict(policy))
        tuned = Config(root=Path(self.temp.name), monthly_sampling=dict(policy),
                       comment_pages_per_note=10, session_pacing=dict(PACING))
        self.assertEqual(fingerprint(plain), fingerprint(tuned))
        self.assertEqual(plain.sampling_version, tuned.sampling_version)

    async def test_batch_supervisor_uses_session_break_minutes(self):
        cfg = Config(root=Path(self.temp.name), auto_restart_batches=True,
                     batch_rest_seconds=[9000, 10800], session_pacing=dict(PACING))
        starts = []

        async def fake_collect(*_args):
            starts.append(self.clock.now())
            return "per_run_request_limit" if len(starts) == 1 else "target_reached"

        await automatic_collect(cfg, self.store, "run", fake_collect, self.clock)
        self.assertGreaterEqual(starts[1] - starts[0], 60 * 60)
        self.assertLessEqual(starts[1] - starts[0], 150 * 60)

    async def test_monthly_session_pacing_finishes_one_note_before_opening_next(self):
        policy = {"start_month": "2023-11", "end_month": "2023-12", "notes_per_group_month": 2,
                  "max_search_pages_per_keyword": 1}
        cfg = Config(root=Path(self.temp.name), keywords=["母乳"], stage="pilot",
                     pilot_notes=10, notes_per_run=10, requests_per_run=90, daily_requests_pilot=500,
                     monthly_sampling=policy, comment_pages_per_note=2,
                     session_pacing={**PACING, "requests_per_session": [80, 90], "session_minutes": [120, 180]})

        class TwoMonthAdapter(DemoAdapter):
            async def search(self, keyword, page, search_id, sort):
                self.record("search")
                # 65500000... -> 2023-11, 65750000... -> 2023-12
                ids = ["655000000000000000000001", "657500000000000000000002"]
                return {"items": [{"id": i, "xsec_token": "tok", "xsec_source": "pc_search"} for i in ids],
                        "has_more": False}

            async def detail(self, note_id, token, source):
                self.record("detail", note_id)
                ts = (1700000000 if note_id.startswith("655") else 1702500000) * 1000
                return {"items": [{"id": note_id, "note_card": {
                    "note_id": note_id, "title": "t " + note_id, "desc": "body", "type": "normal",
                    "time": ts, "interact_info": {}, "user": {"user_id": "u1"}, "tag_list": []}}]}

        store = Store(cfg.root / "data_m")
        try:
            adapter = TwoMonthAdapter(self.clock)
            gate = RequestGate(store, cfg, self.clock, lambda *_: None)
            session = SessionManager(adapter, gate, store, cfg, self.clock, lambda *_: None)
            with self.assertRaisesRegex(StopRun, "monthly_sampling_complete"):
                await Engine(cfg, store, session, self.clock, lambda *_: None).run()
            note_calls = [(kind, nid) for _, kind, nid, _ in adapter.calls if kind in ("detail", "comments")]
            # Each note gets 1 detail followed immediately by 2 comment pages (capped at 2 pages, no interleaving).
            self.assertEqual(len(note_calls), 6)
            first_id = note_calls[0][1]
            second_id = note_calls[3][1]
            self.assertNotEqual(first_id, second_id)
            self.assertEqual(note_calls[:3], [("detail", first_id), ("comments", first_id), ("comments", first_id)])
            self.assertEqual(note_calls[3:], [("detail", second_id), ("comments", second_id), ("comments", second_id)])
            rep = summary(store)
            self.assertEqual(sum(r["comments_complete"] for r in rep["coverage"]), 2)
        finally:
            store.close()



if __name__ == "__main__":
    unittest.main()
