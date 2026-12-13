import asyncio
import contextlib
import dataclasses
import io
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from xhs_research.config import Config
from xhs_research.control import RequestGate, SessionManager
from xhs_research.demo import DemoAdapter, FakeClock
from xhs_research.engine import Engine
from xhs_research.errors import SetupError, StopRun, Unavailable, NetworkFailure, StaleLink, ProtocolError, RiskBlocked
from xhs_research.export import NOTE_COLUMNS, COMMENT_COLUMNS, SOURCE_COLUMNS, write_xlsx, export_data
from xhs_research.monthly import (DEFAULT_POLICY, extract_objectid_timestamp, precheck_month,
                                  progress_description, publication_month, settled_count, summary)
from xhs_research.store import Store
from xhs_research.total import read_research


def timestamp(text):
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


def oid(iso_text, seq):
    ts = int(timestamp(iso_text))
    return f'{ts:08x}00000000{seq:08x}'


class MonthlyAdapter(DemoAdapter):
    def __init__(self, clock, hits, dates=None):
        super().__init__(clock)
        self.hits, self.dates = hits, dates or {}
        self.queries = []
        self.unavailable = set()

    async def search(self, keyword, page, search_id, sort):
        self.record('search')
        self.queries.append((keyword, page))
        ids = self.hits.get(keyword, [])[(page-1)*20:page*20]
        return dict(items=[dict(id=i, xsec_token='secret', xsec_source='pc_search') for i in ids],
                    has_more=page*20 < len(self.hits.get(keyword, [])))

    async def detail(self, note_id, token, source):
        result = await super().detail(note_id, token, source)
        result['items'][0]['note_card']['time'] = self.dates.get(note_id, timestamp('2023-11-15'))
        return result

    async def comments(self, note_id, token, cursor):
        if note_id in self.unavailable:
            self.record('comments', note_id, cursor)
            raise Unavailable('deleted')
        return await super().comments(note_id, token, cursor)


class MonthlyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.config = Config(root=self.root, keywords=['返岗 母乳', '吸奶 母乳', '背奶'],
                             monthly_sampling=dict(DEFAULT_POLICY), pilot_notes=1000,
                             notes_per_run=1000, requests_per_run=10000,
                             daily_notes_pilot=None, daily_requests_pilot=10000,
                             run_timeout_seconds=1000000, continuous_daily=True,
                             request_interval_seconds=[120, 120])
        self.store = Store(self.config.state_dir)
        self.clock = FakeClock()
        self.adapter = MonthlyAdapter(self.clock, {})
        self.reset()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reset(self):
        self.gate = RequestGate(self.store, self.config, self.clock, lambda *_: None)
        self.session = SessionManager(self.adapter, self.gate, self.store, self.config, self.clock, lambda *_: None)
        self.engine = Engine(self.config, self.store, self.session, self.clock, lambda *_: None)

    async def finish(self):
        with self.assertRaises(StopRun) as caught:
            await self.engine.run()
        return str(caught.exception)

    def total(self, ids, *, dates=None, complete=True, source=True):
        notes = []
        comments = []
        sources = []
        for i in ids:
            note = dict(note_id=i, title='旧帖 '+i, text='总表正文', published_at=(dates or {}).get(i, timestamp('2023-11-15')),
                        state='complete' if complete else 'comments', stop_reason='exhausted' if complete else '',
                        human_review_current='0')
            notes.append([note.get(k, '') for k in NOTE_COLUMNS])
            comment = dict(comment_id=i+'old', note_id=i, content='已采评论')
            comments.append([comment.get(k, '') for k in COMMENT_COLUMNS])
            if source:
                s = dict(note_id=i, keyword=self.config.keywords[0])
                sources.append([s.get(k, '') for k in SOURCE_COLUMNS])
        self.config.total_research_path = 'totalresearch.xlsx'
        write_xlsx(self.config.total_research_file, dict(notes=[NOTE_COLUMNS]+notes,
            comments=[COMMENT_COLUMNS]+comments, sources=[SOURCE_COLUMNS]+sources))

    def test_total_message_only_counts_notes_but_still_deduplicates_all_ids(self):
        self.total(['n0', 'n0'])
        tables = read_research(self.config.total_research_file)
        source = dict(note_id='source_only', keyword=self.config.keywords[0])
        tables['sources'].append([source.get(k, '') for k in SOURCE_COLUMNS])
        comment = dict(comment_id='orphan', note_id='comment_only', content='existing')
        tables['comments'].append([comment.get(k, '') for k in COMMENT_COLUMNS])
        write_xlsx(self.config.total_research_file, tables)
        messages = []
        self.engine.progress = messages.append
        def read_without_verbose_messages(path):
            self.assertEqual(messages, [])
            self.assertEqual(self.adapter.calls, [])
            return read_research(path)
        with patch('xhs_research.total.read_research', side_effect=read_without_verbose_messages):
            self.engine.prepare_monthly()
            self.engine.prepare_monthly()
        self.assertEqual(messages, ['笔记 2 条'])
        self.assertEqual(self.engine.monthly.external_ids, {'n0', 'source_only'})
        self.assertEqual(self.adapter.calls, [])

    def test_empty_total_reports_zero_instead_of_disabled(self):
        self.total([])
        messages = []
        self.engine.progress = messages.append
        self.engine.prepare_monthly()
        self.assertEqual(messages, ['笔记 0 条'])

    def test_unconfigured_total_reports_disabled(self):
        messages = []
        self.engine.progress = messages.append
        self.engine.prepare_monthly()
        self.assertEqual(messages, ['未启用总表去重（total_research_path 未配置）。'])
        self.assertEqual(self.adapter.calls, [])

    async def test_invalid_total_never_reports_a_count_or_connects(self):
        self.config.total_research_path = 'missing.xlsx'
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt):
                if corrupt:
                    self.config.total_research_file.write_bytes(b'not an xlsx')
                self.reset()
                messages = []
                self.engine.progress = messages.append
                with self.assertRaises(SetupError):
                    await self.engine.run()
                self.assertEqual(messages, [])
                self.assertEqual(self.adapter.calls, [])
                self.assertIsNone(self.store.get('monthly_task'))

    async def test_cli_batch_entry_prints_once_each_time_and_refreshes_counts(self):
        from xhs_research import cli
        self.total(['n0'])
        self.config.continuous_daily = False
        self.config.notes_per_run = 1
        self.adapter.hits = {self.config.keywords[0]: ['n0', 'new0', 'new1']}
        for expected in (1, 2):
            if expected == 2:
                self.total(['n0', 'n1'])
            output = io.StringIO()
            with patch.object(cli, 'Clock', return_value=self.clock), \
                    patch.object(cli, 'MediaCrawlerAdapter', return_value=self.adapter), \
                    contextlib.redirect_stdout(output):
                # automatic_collect calls this same entry for every subsequent batch.
                reason = await cli.collect(self.config, self.store, 'run')
            self.assertEqual(reason, 'per_run_note_limit')
            content = output.getvalue()
            self.assertEqual(content.splitlines().count('笔记 %d 条' % expected), 1)
            self.assertNotIn('正在读取总表', content)
            self.assertNotIn('来源记录', content)
            self.assertNotIn('去重帖子 ID', content)
            self.assertNotIn('含旧帖补采完成', content)
        self.assertFalse(any(c[2] in ('n0', 'n1') for c in self.adapter.calls if c[1] in ('detail', 'comments')))

    async def test_new_directory_formal_stage_blocks_until_pilot_and_human_review(self):
        from xhs_research import cli
        self.config.stage = 'formal'
        self.config.reviewed_notes = 10
        self.adapter.hits = {self.config.keywords[0]: ['n0']}
        output = io.StringIO()
        with patch.object(cli, 'Clock', return_value=self.clock), \
                patch.object(cli, 'MediaCrawlerAdapter', return_value=self.adapter), \
                contextlib.redirect_stdout(output):
            reason = await cli.collect(self.config, self.store, 'run')
        self.assertEqual(reason, 'pilot_review_required')
        self.assertEqual(self.adapter.calls, [])
        self.assertIn('新数据目录请先设置 stage 为 pilot', output.getvalue())
        seed = self.store.get('monthly_task')['seed']
        self.config.stage = 'pilot'
        self.config.reviewed_notes = 0
        self.config.pilot_notes = 1
        self.reset()
        self.assertEqual(await self.finish(), 'pilot_complete_review_required')
        self.assertEqual(self.store.get('monthly_task')['seed'], seed)
        self.assertEqual(self.store.complete_count(), 1)
        self.config.stage = 'formal'
        self.reset()
        self.assertEqual(await self.finish(), 'pilot_review_required')
        self.config.reviewed_notes = 10
        self.reset()
        self.assertEqual(await self.finish(), 'monthly_sampling_complete')

    async def test_three_reused_seven_new_and_group_deduplication(self):
        self.total(['n0', 'n1', 'n2'], complete=False)
        ids = ['n%d' % i for i in range(10)]
        self.adapter.hits = {k: ids for k in self.config.keywords}
        original = self.config.total_research_file.read_bytes()
        self.assertEqual(await self.finish(), 'monthly_sampling_complete')
        self.assertEqual(set(c[2] for c in self.adapter.calls if c[1] == 'detail'), set(ids[3:]))
        self.assertEqual(set(c[2] for c in self.adapter.calls if c[1] == 'comments'), set(ids[3:]))
        self.assertEqual(len([c for c in self.adapter.calls if c[1] == 'detail']), 7)
        self.assertEqual(self.adapter.queries, [(k, 1) for k in self.config.keywords])
        report = summary(self.store)
        november = next(r for r in report['coverage'] if r['month'] == '2023-11')
        self.assertEqual((november['selected'], november['reused'], november['new'], november['comments_complete']), (10, 3, 7, 7))
        self.assertEqual(len(report['coverage']), 50)
        directory = export_data(self.store, self.config, self.clock.now())
        exported = read_research(directory / 'research.xlsx')
        self.assertEqual(len(exported['notes']), 11)
        self.assertEqual(len(exported['comments']), 424)  # 7*60 + 3 reused + header
        filtered = read_research(directory / 'without_confirmed_promotion/research.xlsx')
        self.assertEqual(len(filtered['notes']), 11)
        self.assertEqual(self.config.total_research_file.read_bytes(), original)
        self.assertTrue((directory / 'monthly_coverage.csv').exists())
        self.assertEqual(settled_count(self.store), 10)
        for a, b in zip(self.adapter.calls, self.adapter.calls[1:]):
            self.assertGreaterEqual(b[0]-a[0], 120)

    async def test_dates_are_strict_and_no_comments_for_rejected_or_unselected(self):
        ids = ['early', 'start', 'last', 'late', 'missing'] + ['n%d' % i for i in range(15)]
        self.adapter.hits = {self.config.keywords[0]: ids}
        self.adapter.dates = dict(early=timestamp('2021-10-31T23:59:59'), start=timestamp('2021-11-01'),
                                 last=timestamp('2025-12-31T23:59:59')*1000, late=timestamp('2026-01-01'), missing='')
        await self.finish()
        selected = {r[0] for r in self.store.db.execute('SELECT note_id FROM monthly_candidates WHERE selected=1')}
        commented = {c[2] for c in self.adapter.calls if c[1] == 'comments'}
        self.assertEqual(selected, commented)
        self.assertEqual(len(selected), 12)
        self.assertTrue({'start', 'last'} <= selected)
        self.assertFalse({'early', 'late', 'missing'} & selected)

    async def test_restart_is_stable_and_preserves_legacy_jobs(self):
        self.store.db.execute("INSERT INTO notes(note_id,token,source,found_at,state,detail,cursor) VALUES('old','secret','pc_search',0,'comments',?,'20')",
                              (json.dumps(dict(title='旧任务', published_at=timestamp('2023-11-01'))),))
        self.adapter.hits = {self.config.keywords[0]: ['old'] + ['n%d' % i for i in range(30)]}
        self.config.continuous_daily = False
        self.config.notes_per_run = 5
        self.reset()
        reasons = []
        for _ in range(50):
            reasons.append(await self.finish())
            if reasons[-1] == 'monthly_sampling_complete':
                break
            self.clock.timestamp += 86400
            self.reset()
        self.assertEqual(reasons[-1], 'monthly_sampling_complete')
        self.assertIn('per_run_note_limit', reasons)
        selected = list(self.store.db.execute('SELECT note_id,priority FROM monthly_candidates WHERE selected=1 ORDER BY note_id'))
        seed = self.store.get('monthly_task')['seed']
        self.store.close()
        self.store = Store(self.config.state_dir)
        self.reset()
        await self.finish()
        self.assertEqual(seed, self.store.get('monthly_task')['seed'])
        self.assertEqual([tuple(r) for r in selected], [tuple(r) for r in self.store.db.execute(
            'SELECT note_id,priority FROM monthly_candidates WHERE selected=1 ORDER BY note_id')])
        self.assertEqual(tuple(self.store.db.execute("SELECT state,cursor FROM notes WHERE note_id='old'").fetchone()), ('comments', '20'))
        self.assertFalse(any(c[2] == 'old' for c in self.adapter.calls))
        self.assertEqual(len(list(self.config.state_dir.glob('research.pre-monthly-*.sqlite3'))), 1)
        self.assertIsNone(self.store.get('comment_backfill_prepared'))
        self.assertIsNone(self.store.get('identity_backfill_prepared'))

    async def test_reused_snapshot_is_stable_after_total_changes(self):
        self.total(['n0'])
        await self.finish()
        before = self.store.db.execute("SELECT snapshot FROM monthly_candidates WHERE note_id='n0'").fetchone()[0]
        self.total(['n0', 'new-total'], dates={'n0': timestamp('2024-02-01')})
        self.reset()
        calls = len(self.adapter.calls)
        await self.finish()
        after = self.store.db.execute("SELECT snapshot FROM monthly_candidates WHERE note_id='n0'").fetchone()[0]
        self.assertEqual(before, after)
        self.assertEqual(len(self.adapter.calls), calls)
        self.assertEqual(summary(self.store)['selected'], 1)

    async def test_export_reports_use_same_snapshot_as_workbook(self):
        from xhs_research import export
        self.total(['n0'])
        await self.finish()
        original_write = export.write_tables
        def write_while_collection_changes(directory, tables):
            self.store.db.execute('UPDATE monthly_candidates SET selected=0')
            return original_write(directory, tables)
        with patch.object(export, 'write_tables', side_effect=write_while_collection_changes):
            directory = export_data(self.store, self.config, self.clock.now())
        manifest = json.loads((directory / 'manifest.json').read_text())
        self.assertEqual(manifest['counts']['notes'], 1)
        self.assertEqual(manifest['monthly_sampling']['selected'], 1)

    async def test_missing_total_fields_use_local_cache_without_resuming_it(self):
        self.store.db.execute("INSERT INTO notes(note_id,token,source,found_at,state,detail,cursor) VALUES('n0','secret','pc_search',0,'comments',?,'20')",
                              (json.dumps(dict(title='缓存正文', published_at=timestamp('2023-11-01'))),))
        self.total(['n0'], dates={'n0': ''})
        await self.finish()
        self.assertEqual(summary(self.store)['selected'], 1)
        self.assertFalse(any(c[2] == 'n0' for c in self.adapter.calls))
        self.assertEqual(self.store.db.execute("SELECT cursor FROM notes WHERE note_id='n0'").fetchone()[0], '20')
        snapshot = json.loads(self.store.db.execute("SELECT snapshot FROM monthly_candidates WHERE note_id='n0'").fetchone()[0])
        self.assertEqual(snapshot['_provenance']['source'], 'local_cache')

    async def test_stale_comment_link_refresh_keeps_cursor_and_selection(self):
        self.adapter.hits = {self.config.keywords[0]: ['n0']}
        self.adapter.failures['comments'] = [None, StaleLink('expired')]
        await self.finish()
        self.assertEqual([c[3] for c in self.adapter.calls if c[1] == 'comments'], ['', '20', '20', '40'])
        self.assertEqual(self.store.db.execute("SELECT count(*) FROM comments WHERE note_id='n0'").fetchone()[0], 60)
        self.assertEqual(summary(self.store)['selected'], 1)

    async def test_protocol_error_pauses_without_replacement_and_can_resume(self):
        self.adapter.hits = {self.config.keywords[0]: ['n%d' % i for i in range(12)]}
        self.adapter.failures['comments'] = [ProtocolError('test_protocol_error')]
        with self.assertRaises(ProtocolError):
            await self.engine.run()
        self.assertEqual(self.store.get('pause')['reason'], 'protocol_error')
        selected = {r[0] for r in self.store.db.execute('SELECT note_id FROM monthly_candidates WHERE selected=1')}
        self.store.resume(self.clock.now())
        self.reset()
        await self.finish()
        self.assertEqual(selected, {r[0] for r in self.store.db.execute('SELECT note_id FROM monthly_candidates WHERE selected=1')})

    async def test_comment_anomaly_is_not_replaced(self):
        self.adapter.hits = {self.config.keywords[0]: ['n0']}
        async def invalid_cursor(*args):
            return dict(comments=[], cursor='', has_more=True)
        self.adapter.comments = invalid_cursor
        self.assertEqual(await self.finish(), 'monthly_comments_needs_review')
        self.assertEqual(summary(self.store)['selected'], 1)

    async def test_disabled_monthly_mode_does_not_resume_legacy(self):
        self.engine.prepare_monthly()
        self.config.monthly_sampling = None
        self.reset()
        with self.assertRaises(SetupError):
            await self.engine.run()
        self.assertEqual(self.adapter.calls, [])

    async def test_requests_still_obey_daily_and_per_run_limits(self):
        self.config.continuous_daily = False
        self.config.requests_per_run = 2
        self.config.daily_requests_pilot = 100
        self.adapter.hits = {self.config.keywords[0]: ['n0']}
        self.reset()
        self.assertEqual(await self.finish(), 'per_run_request_limit')
        self.assertEqual(self.gate.run_requests, 2)
        self.config.requests_per_run = 100
        self.config.daily_requests_pilot = 2
        self.reset()
        self.assertEqual(await self.finish(), 'daily_request_limit')
        self.assertEqual(self.gate.run_requests, 0)

    async def test_two_empty_pages_end_search_and_months_rotate(self):
        self.config.keywords = ['空结果']
        async def empty_search(*args):
            return dict(items=[], has_more=True)
        self.adapter.search = empty_search
        await self.finish()
        job = dict(self.store.db.execute('SELECT * FROM monthly_search').fetchone())
        self.assertEqual((job['page'], job['stop_reason']), (3, 'empty_pages'))

    async def test_comment_scheduling_rotates_months(self):
        self.adapter.hits = {self.config.keywords[0]: ['a', 'b', 'c', 'd']}
        self.adapter.dates = dict(a=timestamp('2022-01-03'), b=timestamp('2022-01-04'),
                                 c=timestamp('2022-02-03'), d=timestamp('2022-02-04'))
        await self.finish()
        calls = [c[2] for c in self.adapter.calls if c[1] == 'comments']
        for first, second in zip(calls[:6:2], calls[1:6:2]):
            self.assertNotEqual(first in ('a', 'b'), second in ('a', 'b'))

    async def test_total_update_turns_selected_unfinished_into_reuse(self):
        self.adapter.hits = {self.config.keywords[0]: ['n0']}
        self.adapter.failures['comments'] = [NetworkFailure('test')]
        with self.assertRaises(NetworkFailure):
            await self.engine.run()
        self.total(['n0'], complete=False)
        self.clock.timestamp += 901
        self.reset()
        start = len(self.adapter.calls)
        await self.finish()
        self.assertFalse(any(c[1] in ('comments', 'detail') for c in self.adapter.calls[start:]))
        row = self.store.db.execute("SELECT selected,origin FROM monthly_candidates WHERE note_id='n0'").fetchone()
        self.assertEqual(tuple(row), (1, 'total'))

    async def test_missing_total_date_never_triggers_network_for_that_note(self):
        self.total(['n0'], dates={'n0': ''})
        self.adapter.hits = {self.config.keywords[0]: ['n0']}
        await self.finish()
        self.assertFalse(any(c[2] == 'n0' for c in self.adapter.calls))
        self.assertEqual(summary(self.store)['selected'], 0)

    async def test_unrelated_total_does_not_enter_pool_unless_search_hits(self):
        self.total(['unrelated', 'hit'], source=False)
        self.adapter.hits = {self.config.keywords[0]: ['hit']}
        await self.finish()
        self.assertEqual([r[0] for r in self.store.db.execute('SELECT note_id FROM monthly_candidates')], ['hit'])
        self.assertEqual(summary(self.store)['selected'], 1)

    async def test_configuration_change_fails_before_requests(self):
        self.engine.prepare_monthly()
        self.config.keywords.append('另一个研究组')
        self.reset()
        with self.assertRaises(SetupError):
            await self.engine.run()
        self.assertEqual(self.adapter.calls, [])

    async def test_page_limit_and_unavailable_replacement(self):
        self.config.monthly_sampling['max_search_pages_per_keyword'] = 1
        self.adapter.hits = {self.config.keywords[0]: ['n%d' % i for i in range(40)]}
        self.engine.prepare_monthly()
        monthly = self.engine.monthly
        while await monthly.search():
            pass
        for row in self.store.db.execute("SELECT * FROM monthly_candidates WHERE status='pending'").fetchall():
            await monthly.verify(row)
        monthly.freeze()
        initial = {r[0] for r in self.store.db.execute('SELECT note_id FROM monthly_candidates WHERE selected=1')}
        deleted = sorted(initial)[0]
        self.adapter.unavailable.add(deleted)
        await self.finish()
        final = {r[0] for r in self.store.db.execute('SELECT note_id FROM monthly_candidates WHERE selected=1')}
        self.assertEqual(len(final), 10)
        self.assertNotIn(deleted, final)
        self.assertEqual(len(final - initial), 1)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM monthly_candidates').fetchone()[0], 20)
        self.assertTrue(all(p == 1 for _, p in self.adapter.queries))

    async def test_shortage_does_not_borrow_and_legacy_target_does_not_stop(self):
        self.config.target_notes = 1
        self.adapter.hits = {self.config.keywords[0]: ['a', 'b', 'c']}
        self.adapter.dates = dict(a=timestamp('2021-11-03'), b=timestamp('2021-12-03'), c=timestamp('2021-12-05'))
        await self.finish()
        coverage = summary(self.store)['coverage']
        self.assertEqual([(r['selected'], r['shortage']) for r in coverage[:2]], [(1, 9), (2, 8)])

    def test_policy_and_timestamp_validation(self):
        for value in [None, '', True, '2023-11-01', float('nan'), float('inf'), 'not-a-date']:
            self.assertEqual(publication_month(value, DEFAULT_POLICY)[1], 'invalid_publication_date')
        for value in [timestamp('2021-11-01'), timestamp('2021-11-01')*1000, str(timestamp('2021-11-01')*1000)]:
            self.assertEqual(publication_month(value, DEFAULT_POLICY), ('2021-11', ''))
        for bad in [dict(DEFAULT_POLICY, start_month='2021-13'), dict(DEFAULT_POLICY, notes_per_group_month=True),
                    dict(DEFAULT_POLICY, end_month='2020-12'), {}]:
            with self.assertRaises(ValueError):
                dataclasses.replace(self.config, monthly_sampling=bad).validate()

    async def test_objectid_precheck_and_sample_before_detail_skips_out_of_range_and_unselected(self):
        late_ids = [oid('2026-04-10T10:00:00', i) for i in range(15)]
        early_ids = [oid('2021-05-01T10:00:00', i) for i in range(5)]
        in_range = [oid('2025-08-15T10:00:00', i) for i in range(15)]
        self.adapter.hits = {self.config.keywords[0]: late_ids + early_ids + in_range}
        self.adapter.dates = {i: timestamp('2025-08-15T10:00:00') for i in in_range}
        self.assertEqual(await self.finish(), 'monthly_sampling_complete')
        detail_ids = [c[2] for c in self.adapter.calls if c[1] == 'detail']
        # Zero detail requests for all 20 out-of-range notes AND for the 5 unselected 2025-08 notes.
        self.assertEqual(len(detail_ids), 10)
        self.assertFalse(set(detail_ids) & set(late_ids + early_ids))
        # Every detail call in collecting is immediately followed by comments for that same note.
        non_search = [(c[1], c[2]) for c in self.adapter.calls if c[1] in ('detail', 'comments')]
        for idx, (kind, nid) in enumerate(non_search):
            if kind == 'detail':
                self.assertEqual(non_search[idx + 1], ('comments', nid))
        report = summary(self.store)
        self.assertEqual(report['precheck_excluded'], 20)
        self.assertEqual(report['selected'], 10)
        self.assertEqual(report['settled'], 10)

    async def test_draft_month_drift_rebuckets_and_backfills_original_month(self):
        july_ids = [oid('2025-07-30T10:00:00', i) for i in range(12)]
        dec_id = oid('2025-12-30T10:00:00', 99)
        self.adapter.hits = {self.config.keywords[0]: july_ids + [dec_id]}
        self.adapter.dates = {i: timestamp('2025-07-30T12:00:00') for i in july_ids}
        # Pick the first july note to drift into August, and dec_id to drift into 2026-01 (out of range).
        self.adapter.dates[july_ids[0]] = timestamp('2025-08-03T12:00:00')
        self.adapter.dates[dec_id] = timestamp('2026-01-02T12:00:00')
        self.assertEqual(await self.finish(), 'monthly_sampling_complete')
        report = summary(self.store)
        july = next(r for r in report['coverage'] if r['month'] == '2025-07')
        aug = next(r for r in report['coverage'] if r['month'] == '2025-08')
        self.assertEqual(july['selected'], 10)
        # If july_ids[0] was drawn into the initial 10, it drifted cleanly into August.
        row = self.store.db.execute('SELECT month,status,selected FROM monthly_candidates WHERE note_id=?', (july_ids[0],)).fetchone()
        if row['status'] == 'eligible':
            self.assertEqual((row['month'], row['selected'], aug['selected']), ('2025-08', 1, 1))
        dec_row = self.store.db.execute('SELECT status,reason,selected FROM monthly_candidates WHERE note_id=?', (dec_id,)).fetchone()
        self.assertEqual(tuple(dec_row), ('excluded', 'outside_date_range', 0))

    async def test_duplicate_pages_stop_search_early(self):
        self.config.keywords = ['重复页词']
        same_page = [oid('2025-06-01T10:00:00', i) for i in range(5)]
        async def repeated_search(keyword, page, search_id, sort):
            self.adapter.record('search')
            self.adapter.queries.append((keyword, page))
            return dict(items=[dict(id=i, xsec_token='secret', xsec_source='pc_search') for i in same_page], has_more=True)
        self.adapter.search = repeated_search
        self.adapter.dates = {i: timestamp('2025-06-01T10:00:00') for i in same_page}
        self.assertEqual(await self.finish(), 'monthly_sampling_complete')
        job = dict(self.store.db.execute('SELECT * FROM monthly_search').fetchone())
        self.assertEqual((job['page'], job['stop_reason']), (4, 'duplicate_pages'))

    async def test_empty_note_text_excludes_and_replaces_without_pause(self):
        ids = [oid('2025-05-10T10:00:00', i) for i in range(12)]
        self.adapter.hits = {self.config.keywords[0]: ids}
        self.adapter.dates = {i: timestamp('2025-05-10T10:00:00') for i in ids}
        empty_id = ids[0]
        original_detail = self.adapter.detail
        async def detail_with_empty(note_id, token, source):
            result = await original_detail(note_id, token, source)
            if note_id == empty_id:
                result['items'][0]['note_card']['title'] = ''
                result['items'][0]['note_card']['desc'] = ''
            return result
        self.adapter.detail = detail_with_empty
        self.assertEqual(await self.finish(), 'monthly_sampling_complete')
        self.assertIsNone(self.store.get('pause'))
        self.assertEqual(summary(self.store)['selected'], 10)
        row = self.store.db.execute('SELECT status,reason,selected FROM monthly_candidates WHERE note_id=?', (empty_id,)).fetchone()
        if row['status'] == 'excluded':
            self.assertEqual(tuple(row), ('excluded', 'empty_note_text', 0))

    async def test_v1_to_v2_lossless_migration_tightens_pages_and_preserves_verified(self):
        from xhs_research.monthly import SCHEMA, check_task, _policy_fingerprint
        old_policy = dict(start_month='2021-11', end_month='2025-12', notes_per_group_month=10, max_search_pages_per_keyword=50)
        seed = 'deadbeef' * 8
        with self.store.transaction():
            for stmt in SCHEMA.replace('stale_pages INTEGER NOT NULL DEFAULT 0,', '').split(';'):
                if stmt.strip():
                    self.store.db.execute(stmt)
            self.store.set('monthly_task', dict(
                version=1, fingerprint=_policy_fingerprint(self.config, old_policy),
                policy=old_policy, keywords=self.config.keywords, sort=self.config.sort,
                seed=seed, phase='discovering', sequence=4, started_at=100.0))
            for kw in self.config.keywords:
                self.store.db.execute("INSERT INTO monthly_search(keyword,page,search_id) VALUES(?,5,'sid')", (kw,))
            verified_id = oid('2025-04-10T10:00:00', 1)
            late_pending = oid('2026-09-21T16:54:30', 2)
            inrange_pending = oid('2025-09-10T10:00:00', 3)
            self.store.db.execute(
                "INSERT INTO notes(note_id,token,source,found_at,state,detail) VALUES(?,'t','pc_search',1,'monthly_candidate',?)",
                (verified_id, json.dumps(dict(title='已核验', published_at=timestamp('2025-04-10T10:00:00')))))
            self.store.db.execute(
                "INSERT INTO monthly_candidates(note_id,status,month,origin) VALUES(?,'eligible','2025-04','new')", (verified_id,))
            for pid in (late_pending, inrange_pending):
                self.store.db.execute(
                    "INSERT INTO notes(note_id,token,source,found_at,state) VALUES(?,'t','pc_search',1,'monthly_candidate')", (pid,))
                self.store.db.execute(
                    "INSERT INTO monthly_candidates(note_id,status,origin) VALUES(?,'pending','new')", (pid,))
        # Tighten max_search_pages_per_keyword 50 -> 12
        self.config.monthly_sampling['max_search_pages_per_keyword'] = 12
        self.reset()
        # Read-only check_task works before prepare (for `status`).
        self.assertEqual(check_task(self.store, self.config)['version'], 1)
        self.engine.prepare_monthly()
        task = self.store.get('monthly_task')
        self.assertEqual((task['version'], task['phase'], task['seed']), (2, 'searching', seed))
        self.assertEqual(task['policy']['max_search_pages_per_keyword'], 12)
        self.assertEqual(len(list(self.config.state_dir.glob('research.pre-monthly-v2-*.sqlite3'))), 1)
        self.assertEqual(
            self.store.db.execute('SELECT status,month FROM monthly_candidates WHERE note_id=?', (verified_id,)).fetchone()[:],
            ('eligible', '2025-04'))
        self.assertEqual(
            self.store.db.execute('SELECT status,reason FROM monthly_candidates WHERE note_id=?', (late_pending,)).fetchone()[:],
            ('excluded', 'outside_date_range_precheck'))
        self.assertEqual(
            self.store.db.execute('SELECT status,month FROM monthly_candidates WHERE note_id=?', (inrange_pending,)).fetchone()[:],
            ('unverified', '2025-09'))
        self.assertIn('轻量搜索建池', progress_description(self.store))
        # Once migrated to v2, changing max_search_pages_per_keyword again is rejected.
        self.config.monthly_sampling['max_search_pages_per_keyword'] = 8
        with self.assertRaises(SetupError):
            check_task(self.store, self.config)

    def test_extract_objectid_and_precheck_boundaries(self):
        self.assertIsNone(extract_objectid_timestamp('not-an-oid'))
        self.assertIsNone(precheck_month('n0', DEFAULT_POLICY))
        self.assertEqual(precheck_month(oid('2026-01-01T00:00:00', 1), DEFAULT_POLICY), ('2026-01', 'excluded', 'outside_date_range_precheck'))
        self.assertEqual(precheck_month(oid('2025-12-31T23:59:59', 2), DEFAULT_POLICY), ('2025-12', 'unverified', ''))
        # Inside 60-day pre-start draft buffer maps conservatively to start_month.
        self.assertEqual(precheck_month(oid('2021-10-01T00:00:00', 3), DEFAULT_POLICY), ('2021-11', 'unverified', ''))
        # Far earlier than start_month - 60 days is excluded with 0 requests.
        self.assertEqual(precheck_month(oid('2021-01-01T00:00:00', 4), DEFAULT_POLICY), ('2021-01', 'excluded', 'outside_date_range_precheck'))


if __name__ == '__main__':
    unittest.main()
