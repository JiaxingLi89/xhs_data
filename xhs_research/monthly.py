"""One research group per config; persisted random sampling of dated candidates.

Only MonthlyCollector drives these queues. Legacy notes/backfills are untouched.
No platform date-search parameter is assumed or invented.
Standard 24-hex ObjectId timestamps are used strictly for zero-request pre-filtering
and approximate monthly bucketing; every newly selected sample is still strictly
verified against its true detail published_at before completion.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import secrets
import sqlite3
from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from .errors import SetupError, StaleLink, StopRun, Unavailable
from .mediacrawler_protocol import new_search_id
from .runtime import restrict_permissions
from .validation import comments_page, note_detail, search_page


DEFAULT_POLICY = dict(start_month="2021-11", end_month="2025-12",
                      notes_per_group_month=10, max_search_pages_per_keyword=12)
MIN_OBJECTID_TS = 1356998400   # 2013-01-01 00:00:00 UTC
MAX_OBJECTID_TS = 2051222400   # 2035-01-01 00:00:00 UTC
START_BUFFER_DAYS = 60
DUPLICATE_PAGE_STOP = 2

SCHEMA = """
CREATE TABLE monthly_candidates (
 note_id TEXT PRIMARY KEY, status TEXT NOT NULL DEFAULT 'pending', reason TEXT NOT NULL DEFAULT '',
 month TEXT, origin TEXT NOT NULL DEFAULT 'new', snapshot TEXT,
 selected INTEGER NOT NULL DEFAULT 0, priority TEXT, last_used INTEGER NOT NULL DEFAULT 0,
 refresh_attempts INTEGER NOT NULL DEFAULT 0);
CREATE TABLE monthly_search (
 keyword TEXT PRIMARY KEY, page INTEGER NOT NULL DEFAULT 1, search_id TEXT NOT NULL,
 empty_pages INTEGER NOT NULL DEFAULT 0, stale_pages INTEGER NOT NULL DEFAULT 0,
 exhausted INTEGER NOT NULL DEFAULT 0,
 last_used INTEGER NOT NULL DEFAULT 0, stop_reason TEXT NOT NULL DEFAULT '');
CREATE TABLE monthly_sources (
 note_id TEXT, keyword TEXT, page INTEGER, rank INTEGER, search_id TEXT, discovered_at REAL,
 PRIMARY KEY(note_id,keyword,page));
CREATE TABLE monthly_legacy (note_id TEXT PRIMARY KEY);
CREATE INDEX monthly_by_month ON monthly_candidates(month,selected,status);
"""


def months(policy):
    start, end = policy['start_month'], policy['end_month']
    y, m = map(int, start.split('-'))
    result = []
    while f'{y:04d}-{m:02d}' <= end:
        result.append(f'{y:04d}-{m:02d}')
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return result


def validate_policy(policy):
    if not isinstance(policy, dict) or set(policy) != set(DEFAULT_POLICY):
        raise ValueError('monthly_sampling fields')
    for key in ('start_month', 'end_month'):
        value = policy[key]
        if not isinstance(value, str) or not re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', value):
            raise ValueError(key)
        if not 1970 <= int(value[:4]) <= 9998:
            raise ValueError(key)
    if policy['start_month'] > policy['end_month']:
        raise ValueError('monthly date range')
    for key in ('notes_per_group_month', 'max_search_pages_per_keyword'):
        if type(policy[key]) is not int or policy[key] < 1:
            raise ValueError(key)


def extract_objectid_timestamp(note_id):
    """Extract creation Unix seconds from a 24-hex ObjectId, or None for other formats."""
    if not isinstance(note_id, str) or not re.fullmatch(r'[0-9a-fA-F]{24}', note_id):
        return None
    ts = int(note_id[:8], 16)
    return ts if MIN_OBJECTID_TS <= ts <= MAX_OBJECTID_TS else None


def precheck_month(note_id, policy, start_buffer_days=START_BUFFER_DAYS):
    """Zero-request conservative bucketing from ObjectId creation timestamp.

    Because published_at >= oid_ts empirically holds across platform notes (drafts may
    publish slightly after ID creation, never before), notes created at/after the next
    month past end_month cannot be published inside [start_month, end_month].
    Returns (month, status, reason) or None when note_id is not a standard ObjectId.
    """
    ts = extract_objectid_timestamp(note_id)
    if ts is None:
        return None
    tz = ZoneInfo('Asia/Shanghai')
    oid_month = datetime.fromtimestamp(ts, tz).strftime('%Y-%m')
    sy, sm = map(int, policy['start_month'].split('-'))
    ey, em = map(int, policy['end_month'].split('-'))
    ny, nm = (ey + 1, 1) if em == 12 else (ey, em + 1)
    start_ts = datetime(sy, sm, 1, tzinfo=tz).timestamp()
    end_exclusive_ts = datetime(ny, nm, 1, tzinfo=tz).timestamp()
    if ts >= end_exclusive_ts or ts < start_ts - start_buffer_days * 86400:
        return oid_month, 'excluded', 'outside_date_range_precheck'
    approx_month = policy['start_month'] if ts < start_ts else oid_month
    return approx_month, 'unverified', ''


def publication_month(value, policy):
    """Accept only numeric Unix seconds/milliseconds, never a guessed text date."""
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None, 'invalid_publication_date'
    try:
        if isinstance(value, str) and not re.fullmatch(r'[0-9]+(?:\.[0-9]+)?', value.strip()):
            return None, 'invalid_publication_date'
        timestamp = float(value)
        if not math.isfinite(timestamp) or timestamp <= 0:
            return None, 'invalid_publication_date'
        if timestamp >= 100_000_000_000:
            timestamp /= 1000
        month = datetime.fromtimestamp(timestamp, ZoneInfo('Asia/Shanghai')).strftime('%Y-%m')
    except (ValueError, OverflowError, OSError):
        return None, 'invalid_publication_date'
    if not policy['start_month'] <= month <= policy['end_month']:
        return month, 'outside_date_range'
    return month, ''


def _policy_fingerprint(config, policy):
    return hashlib.sha256(json.dumps(
        [sorted(config.keywords), config.sort, policy,
         config.comments_per_note, config.max_comment_pages], sort_keys=True,
        ensure_ascii=False).encode()).hexdigest()


def fingerprint(config):
    return _policy_fingerprint(config, config.monthly_sampling)


def can_migrate_v1(task, config):
    """Allow lossless v1->v2 upgrade of an active discovering task, including tightening page cap."""
    if not isinstance(task, dict) or task.get('version') != 1 or task.get('phase') != 'discovering':
        return False
    old_policy = task.get('policy')
    if not isinstance(old_policy, dict) or 'max_search_pages_per_keyword' not in old_policy:
        return False
    new_pages = config.monthly_sampling['max_search_pages_per_keyword']
    old_pages = old_policy['max_search_pages_per_keyword']
    if new_pages > old_pages:
        return False
    compat_policy = {**config.monthly_sampling, 'max_search_pages_per_keyword': old_pages}
    return _policy_fingerprint(config, compat_policy) == task.get('fingerprint')


def check_task(store, config):
    task = store.get('monthly_task')
    if task and task['fingerprint'] != fingerprint(config) and not can_migrate_v1(task, config):
        raise SetupError('月度任务配置已变化；请恢复原关键词、排序和采样设置。独立研究请使用新的 data_dir。')
    return task


def summary(store):
    task = store.get('monthly_task')
    if not task:
        return None
    coverage = []
    for month in months(task['policy']):
        rows = store.db.execute(
            'SELECT c.*,n.state AS note_state,n.reason AS note_reason FROM monthly_candidates c LEFT JOIN notes n USING(note_id) '
            'WHERE c.month=?', (month,)).fetchall()
        selected = [r for r in rows if r['selected']]
        reused = [r for r in selected if r['origin'] == 'total']
        complete = sum(_complete(r) for r in selected)
        coverage.append(dict(month=month, candidates=sum(r['status'] in ('eligible', 'unverified') for r in rows),
                             target=task['policy']['notes_per_group_month'], selected=len(selected),
                             reused=len(reused), new=len(selected)-len(reused), comments_complete=complete,
                             shortage=task['policy']['notes_per_group_month']-len(selected)))
    return dict(phase=task['phase'], version=task.get('version', 1), keywords=task['keywords'], policy=task['policy'],
                seed=task['seed'], started_at=task['started_at'],
                search=[dict(r) for r in store.db.execute(
                    'SELECT keyword,page-1 AS pages,exhausted,stop_reason FROM monthly_search ORDER BY keyword')],
                candidates=store.db.execute('SELECT count(*) FROM monthly_candidates').fetchone()[0],
                pending_dates=store.db.execute("SELECT count(*) FROM monthly_candidates WHERE status='pending'").fetchone()[0],
                unverified_candidates=store.db.execute("SELECT count(*) FROM monthly_candidates WHERE status='unverified'").fetchone()[0],
                verified_eligible=store.db.execute("SELECT count(*) FROM monthly_candidates WHERE status='eligible'").fetchone()[0],
                precheck_excluded=store.db.execute("SELECT count(*) FROM monthly_candidates WHERE reason='outside_date_range_precheck'").fetchone()[0],
                reused_selected=sum(r['reused'] for r in coverage),
                selected=sum(r['selected'] for r in coverage),
                settled=settled_count(store),
                coverage=coverage)


def progress_description(store):
    report = summary(store)
    if not report:
        return None
    phase = report['phase']
    pages = sum(item['pages'] for item in report['search'])
    in_range = report['verified_eligible'] + report['unverified_candidates']
    reused_pool = store.db.execute(
        "SELECT count(*) FROM monthly_candidates WHERE origin='total' AND status='eligible'").fetchone()[0]
    if phase in ('searching', 'discovering'):
        return ('月度阶段：轻量搜索建池；已搜 %d 页，区间内候选 %d 篇（其中总表复用 %d 篇），'
                '预筛排除超期 %d 篇，待核验 %d 篇。' % (
                    pages, in_range, reused_pool, report['precheck_excluded'], report['pending_dates']))
    if phase == 'collecting':
        new_complete = max(0, report['settled'] - report['reused_selected'])
        return ('月度阶段：抽样采集中；已入选 %d 篇，本组已完成 %d 篇（总表复用 %d 篇，新采完成 %d 篇）。' % (
            report['selected'], report['settled'], report['reused_selected'], new_complete))
    return ('月度阶段：任务已结束；本组入选 %d 篇，已完成 %d 篇（含总表复用 %d 篇）。' % (
        report['selected'], report['settled'], report['reused_selected']))


def _complete(row):
    if row['origin'] == 'total':
        snapshot = json.loads(row['snapshot']) if row['snapshot'] else {}
        note = (snapshot.get('notes') or [{}])[0]
        return note.get('state') == 'complete' and note.get('stop_reason') in ('exhausted', 'comment_cap')
    return row['note_state'] == 'complete' and row['note_reason'] in ('exhausted', 'comment_cap')


def settled_count(store):
    if not store.get('monthly_task'):
        return 0
    return store.db.execute(
        "SELECT count(*) FROM monthly_candidates c LEFT JOIN notes n USING(note_id) "
        "WHERE c.selected=1 AND (c.origin='total' OR n.state='complete')").fetchone()[0]


class MonthlyCollector:
    def __init__(self, engine):
        self.engine = engine
        self.config, self.store = engine.config, engine.store
        self.db, self.clock = engine.store.db, engine.clock
        self.policy = self.config.monthly_sampling
        self.external = {}
        self.external_ids = set()
        self.local_tables = None

    def save_task(self):
        self.store.set('monthly_task', self.task)

    def _backup_database(self, prefix):
        path = self.store.path.with_name(prefix + uuid4().hex + '.sqlite3')
        backup = sqlite3.connect(str(path))
        try:
            self.db.backup(backup)
        finally:
            backup.close()
        restrict_permissions(path, 0o600)
        return path

    def _migrate_v1_to_v2(self):
        self._backup_database('research.pre-monthly-v2-')
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(monthly_search)')}
        max_pages = self.policy['max_search_pages_per_keyword']
        with self.store.transaction():
            if 'stale_pages' not in columns:
                self.db.execute('ALTER TABLE monthly_search ADD COLUMN stale_pages INTEGER NOT NULL DEFAULT 0')
            self.db.execute(
                "UPDATE monthly_search SET exhausted=1, stop_reason='page_limit' "
                "WHERE exhausted=0 AND (page - 1) >= ?", (max_pages,))
            for row in self.db.execute("SELECT note_id FROM monthly_candidates WHERE status='pending'").fetchall():
                precheck = precheck_month(row['note_id'], self.policy)
                if precheck is None:
                    continue
                approx_month, status, reason = precheck
                self.db.execute(
                    'UPDATE monthly_candidates SET status=?,reason=?,month=? WHERE note_id=?',
                    (status, reason, approx_month, row['note_id']))
                if status == 'excluded':
                    self.db.execute(
                        "UPDATE notes SET state='monthly_excluded',reason=? WHERE note_id=? AND detail IS NULL",
                        (reason, row['note_id']))
            self.task['version'] = 2
            self.task['phase'] = 'searching'
            self.task['policy'] = dict(self.policy)
            self.task['fingerprint'] = fingerprint(self.config)
            self.save_task()
            self.store.event(self.clock.now(), 'monthly_migrated_v2')

    def prepare(self):
        from .total import read_research
        self.task = check_task(self.store, self.config)
        # Read/validate the entire workbook before creating any collection state.
        total_path = self.config.total_research_file
        if total_path is not None:
            tables = read_research(total_path)
        else:
            self.engine.progress('未启用总表去重（total_research_path 未配置）。')
            tables = None
        self.total_digest = (hashlib.sha256(total_path.read_bytes()).hexdigest()
                             if tables else None)
        if tables:
            for name, rows in tables.items():
                for row in rows[1:]:
                    record = dict(zip(rows[0], row))
                    note_id = record.get('note_id')
                    if note_id:
                        self.external.setdefault(note_id, {}).setdefault(name, []).append(record)
                        if name in ('notes', 'sources'):
                            self.external_ids.add(note_id)
        self.store.load_external_note_ids(self.external_ids)
        if tables is not None:
            self.engine.progress('笔记 %d 条' % (len(tables['notes']) - 1))
        if not self.task:
            self._backup_database('research.pre-monthly-')
            self.task = dict(version=2, fingerprint=fingerprint(self.config), policy=dict(self.policy),
                             keywords=self.config.keywords, sort=self.config.sort,
                             seed=secrets.token_hex(32), phase='searching', sequence=0,
                             started_at=self.clock.now())
            with self.store.transaction():
                for statement in SCHEMA.split(';'):
                    if statement.strip():
                        self.db.execute(statement)
                self.db.execute('INSERT INTO monthly_legacy SELECT note_id FROM notes WHERE detail IS NOT NULL')
                for keyword in self.config.keywords:
                    self.db.execute('INSERT INTO monthly_search(keyword,search_id) VALUES(?,?)', (keyword, new_search_id()))
                self.save_task()
                # Reuse unprocessed local search hits without resetting old queues.
                for row in self.db.execute(
                    'SELECT s.* FROM sources s JOIN notes n USING(note_id) WHERE n.detail IS NULL').fetchall():
                    if row['keyword'] in self.config.keywords:
                        self.admit(row['note_id'], row['keyword'], row['page'], row['rank'],
                                   row['search_id'], row['discovered_at'])
        elif can_migrate_v1(self.task, self.config):
            self._migrate_v1_to_v2()
        with self.store.transaction():
            if self.task['phase'] in ('searching', 'discovering'):
                for note_id in sorted(self.external_ids):
                    for source in self.external.get(note_id, {}).get('sources', []):
                        if source.get('keyword') in self.config.keywords:
                            self.admit(note_id, source['keyword'], 0, 0, '', self.clock.now())
            # A newly distributed total takes precedence over unfinished requests.
            for row in self.db.execute(
                'SELECT c.*,n.state AS note_state FROM monthly_candidates c LEFT JOIN notes n USING(note_id)').fetchall():
                if row['note_id'] not in self.external_ids:
                    continue
                if row['origin'] == 'new' and row['selected'] and row['note_state'] == 'complete':
                    continue
                self.reuse(row['note_id'], frozen=self.task['phase'] not in ('searching', 'discovering'))
            if self.task['phase'] not in ('searching', 'discovering'):
                self.fill_slots()

    def local_snapshot(self, note_id):
        from .export import sheets
        if self.local_tables is None:
            self.local_tables = sheets(self.store)
        result = {}
        for name, rows in self.local_tables.items():
            i = rows[0].index('note_id')
            result[name] = [dict(zip(rows[0], row)) for row in rows[1:] if row[i] == note_id]
        return result

    def reuse(self, note_id, frozen=False):
        previous = self.db.execute('SELECT * FROM monthly_candidates WHERE note_id=?', (note_id,)).fetchone()
        # Already reused snapshots are immutable after the candidate pool freezes.
        if frozen and previous['origin'] == 'total' and previous['snapshot']:
            return
        snapshot = self.external.get(note_id, {})
        snapshot_source = 'totalresearch'
        rows = snapshot.get('notes', [])
        note = rows[0] if rows else {}
        month, reason = publication_month(note.get('published_at'), self.policy)
        if not reason and not (note.get('title') or note.get('text')):
            reason = 'missing_reusable_text'
        if reason and reason != 'outside_date_range':
            local = self.local_snapshot(note_id)
            if local['notes']:
                candidate = local['notes'][0]
                local_month, local_reason = publication_month(candidate.get('published_at'), self.policy)
                if not local_reason and (candidate.get('title') or candidate.get('text')):
                    snapshot, month, reason = local, local_month, ''
                    snapshot_source = 'local_cache'
        if frozen and not reason and previous['month'] and month != previous['month']:
            reason = 'publication_month_changed'
        snapshot = {**snapshot, '_provenance': dict(source=snapshot_source, total_sha256=self.total_digest,
                                                   observed_at=self.clock.now())}
        self.db.execute(
            'UPDATE monthly_candidates SET origin=\'total\',snapshot=?,status=?,reason=?,month=?, '
            'selected=CASE WHEN ? THEN 0 ELSE selected END WHERE note_id=?',
            (json.dumps(snapshot, ensure_ascii=False), 'excluded' if reason else 'eligible', reason,
             month, bool(reason), note_id))

    def admit(self, note_id, keyword, page, rank, search_id, now, item=None):
        exists = self.db.execute('SELECT 1 FROM monthly_candidates WHERE note_id=?', (note_id,)).fetchone()
        is_new_candidate = not exists
        if not exists:
            legacy = self.db.execute('SELECT 1 FROM monthly_legacy WHERE note_id=?', (note_id,)).fetchone()
            if legacy:
                self.db.execute("INSERT INTO monthly_candidates(note_id,status,reason) VALUES(?,'excluded','legacy_note')",
                                (note_id,))
            elif note_id not in self.external_ids:
                precheck = precheck_month(note_id, self.policy)
                if precheck is not None:
                    approx_month, status, reason = precheck
                    self.db.execute(
                        'INSERT INTO monthly_candidates(note_id,status,reason,month) VALUES(?,?,?,?)',
                        (note_id, status, reason, approx_month))
                else:
                    self.db.execute("INSERT INTO monthly_candidates(note_id,status,reason) VALUES(?,'pending','')",
                                    (note_id,))
            else:
                self.db.execute("INSERT INTO monthly_candidates(note_id,status,reason) VALUES(?,'pending','')",
                                (note_id,))
        self.db.execute('INSERT OR IGNORE INTO monthly_sources VALUES(?,?,?,?,?,?)',
                        (note_id, keyword, page, rank, search_id, now))
        if note_id in self.external_ids:
            self.reuse(note_id)
            return is_new_candidate
        candidate = self.db.execute('SELECT * FROM monthly_candidates WHERE note_id=?', (note_id,)).fetchone()
        if item and candidate['reason'] != 'legacy_note':
            note_state = 'monthly_excluded' if candidate['status'] == 'excluded' else 'monthly_candidate'
            self.db.execute(
                'INSERT OR IGNORE INTO notes(note_id,token,source,found_at,state,reason) VALUES(?,?,?,?,?,?)',
                (note_id, item['token'], item['source'], now, note_state, candidate['reason']))
            self.db.execute('UPDATE notes SET token=?,source=? WHERE note_id=?', (item['token'], item['source'], note_id))
            self.db.execute('INSERT OR IGNORE INTO sources VALUES(?,?,?,?,?,?,?,?)',
                            (note_id, keyword, self.config.sort, page, rank, now, search_id, self.config.sampling_version))
        return is_new_candidate

    def preflight(self):
        if self.task['phase'] == 'complete':
            raise StopRun('monthly_sampling_complete')
        self.engine.session.gate.preflight()
        count = settled_count(self.store)
        if self.config.stage == 'formal' and (self.config.reviewed_notes < 10 or
                max(self.store.collection_count(), count) < self.config.pilot_notes):
            raise StopRun('pilot_review_required')
        if self.config.stage == 'pilot' and count >= self.config.pilot_notes:
            raise StopRun('pilot_complete_review_required')

    async def search(self):
        job = self.db.execute('SELECT * FROM monthly_search WHERE exhausted=0 ORDER BY last_used,rowid LIMIT 1').fetchone()
        if job is None:
            return False
        raw = await self.engine.session.call('search', lambda: self.engine.session.adapter.search(
            job['keyword'], job['page'], job['search_id'], self.config.sort),
            key='monthly:' + job['keyword'] + ':' + str(job['page']))
        items, more = self.engine.validate('search', search_page, raw)
        empty = 0 if items else job['empty_pages'] + 1
        stale_before = job['stale_pages'] if 'stale_pages' in job.keys() else 0
        with self.store.transaction():
            new_unique = 0
            for rank, item in enumerate(items, 1):
                if self.admit(item['id'], job['keyword'], job['page'], rank, job['search_id'], self.clock.now(), item):
                    new_unique += 1
            stale = 0 if (not items or new_unique > 0) else stale_before + 1
            reason = ('interface_exhausted' if not more else
                      'empty_pages' if empty >= 2 else
                      'duplicate_pages' if stale >= DUPLICATE_PAGE_STOP else
                      'page_limit' if job['page'] >= self.policy['max_search_pages_per_keyword'] else '')
            self.task['sequence'] += 1
            self.db.execute(
                'UPDATE monthly_search SET page=page+1,empty_pages=?,stale_pages=?,exhausted=?,last_used=?,stop_reason=? WHERE keyword=?',
                (empty, stale, bool(reason), self.task['sequence'], reason, job['keyword']))
            self.save_task()
        self.engine.progress('月度轻量搜索：%s 第%d页（新增去重候选 %d 篇）；%s' % (
            job['keyword'], job['page'], new_unique, progress_description(self.store)))
        return True

    async def verify(self, row):
        """Verify date for legacy/non-ObjectId pending candidates before freeze."""
        note_id = row['note_id']
        note = self.db.execute('SELECT * FROM notes WHERE note_id=?', (note_id,)).fetchone()
        raw = await self.engine.session.call('detail', lambda: self.engine.session.adapter.detail(
            note_id, note['token'], note['source']), note_id)
        detail = self.engine.validate('detail', note_detail, raw, note_id)
        month, reason = publication_month(detail.get('published_at'), self.policy)
        with self.store.transaction():
            self.store.save_detail(note_id, detail, self.clock.now())
            self.db.execute('UPDATE notes SET state=?,reason=? WHERE note_id=?',
                            ('monthly_excluded' if reason else 'monthly_candidate', reason, note_id))
            self.db.execute('UPDATE monthly_candidates SET status=?,reason=?,month=? WHERE note_id=?',
                            ('excluded' if reason else 'eligible', reason, month, note_id))

    async def verify_selected(self, row):
        """Sample-before-detail verification for a selected unverified candidate.

        On exact month match (~99.55%), promotes to comments immediately so the very next
        request fetches comments for this same note. On draft month-drift (~0.45%) or
        out-of-range date, re-buckets/excludes and backfills the original month slot.
        """
        note_id = row['note_id']
        expected_month = row['month']
        note = self.db.execute('SELECT * FROM notes WHERE note_id=?', (note_id,)).fetchone()
        raw = await self.engine.session.call('detail', lambda: self.engine.session.adapter.detail(
            note_id, note['token'], note['source']), note_id)
        detail = self.engine.validate('detail', note_detail, raw, note_id)
        month, reason = publication_month(detail.get('published_at'), self.policy)
        with self.store.transaction():
            self.store.save_detail(note_id, detail, self.clock.now())
            if reason:
                self.db.execute("UPDATE notes SET state='monthly_excluded',reason=? WHERE note_id=?",
                                (reason, note_id))
                self.db.execute(
                    "UPDATE monthly_candidates SET status='excluded',reason=?,month=?,selected=0 WHERE note_id=?",
                    (reason, month, note_id))
                self.fill_slots()
                self.engine.progress('入选帖日期终审超期已排除并顺位递补（%s）；%s' % (
                    reason, progress_description(self.store)))
            elif month != expected_month:
                new_priority = hashlib.sha256((self.task['seed'] + ':' + month + ':' + note_id).encode()).hexdigest()
                self.db.execute("UPDATE notes SET state='monthly_candidate',reason='' WHERE note_id=?", (note_id,))
                self.db.execute(
                    "UPDATE monthly_candidates SET status='eligible',reason='',month=?,selected=0,priority=? WHERE note_id=?",
                    (month, new_priority, note_id))
                self.fill_slots()
                self.engine.progress('入选帖实发月份由 %s 归入 %s，已顺位递补原月；%s' % (
                    expected_month, month, progress_description(self.store)))
            else:
                self.db.execute("UPDATE notes SET state='comments',reason='' WHERE note_id=?", (note_id,))
                self.db.execute(
                    "UPDATE monthly_candidates SET status='eligible',reason='',month=? WHERE note_id=?",
                    (month, note_id))
                self.engine.progress('已核验入选帖正文（%s），紧接采集一级评论；%s' % (
                    month, progress_description(self.store)))

    def fill_slots(self):
        for month in months(self.policy):
            count = self.db.execute('SELECT count(*) FROM monthly_candidates WHERE month=? AND selected=1', (month,)).fetchone()[0]
            remaining = self.policy['notes_per_group_month'] - count
            if remaining <= 0:
                continue
            rows = self.db.execute(
                "SELECT * FROM monthly_candidates WHERE month=? AND status IN ('eligible','unverified') AND selected=0 "
                'AND priority IS NOT NULL ORDER BY priority,note_id LIMIT ?', (month, remaining)).fetchall()
            for row in rows:
                self.db.execute('UPDATE monthly_candidates SET selected=1 WHERE note_id=?', (row['note_id'],))
                if row['origin'] == 'new':
                    has_detail = self.db.execute('SELECT detail IS NOT NULL FROM notes WHERE note_id=?', (row['note_id'],)).fetchone()
                    target_state = 'comments' if (has_detail and has_detail[0]) else 'monthly_selected'
                    self.db.execute('UPDATE notes SET state=? WHERE note_id=?', (target_state, row['note_id']))

    def freeze(self):
        with self.store.transaction():
            for row in self.db.execute(
                "SELECT note_id,month FROM monthly_candidates WHERE status IN ('eligible','unverified') AND month IS NOT NULL"
            ).fetchall():
                priority = hashlib.sha256((self.task['seed'] + ':' + row['month'] + ':' + row['note_id']).encode()).hexdigest()
                self.db.execute('UPDATE monthly_candidates SET priority=? WHERE note_id=?', (priority, row['note_id']))
            self.task['phase'] = 'collecting'
            self.task['month_order'] = sorted(months(self.policy), key=lambda m: hashlib.sha256(
                (self.task['seed'] + ':month:' + m).encode()).hexdigest())
            self.fill_slots()
            self.save_task()

    async def refresh(self, row):
        note_id = row['note_id']
        if row['refresh_attempts'] >= 1:
            self.db.execute("UPDATE monthly_candidates SET reason='link_refresh_exhausted' WHERE note_id=?", (note_id,))
            raise StopRun('monthly_link_refresh_needs_review')
        source = self.db.execute('SELECT * FROM monthly_sources WHERE note_id=? AND page>0 ORDER BY discovered_at DESC LIMIT 1',
                                 (note_id,)).fetchone()
        if not source:
            raise StopRun('monthly_link_refresh_needs_review')
        raw = await self.engine.session.call('search', lambda: self.engine.session.adapter.search(
            source['keyword'], source['page'], source['search_id'], self.config.sort),
            key='monthly-refresh:' + note_id)
        items, _ = self.engine.validate('search', search_page, raw)
        found = next((i for i in items if i['id'] == note_id), None)
        with self.store.transaction():
            self.db.execute('UPDATE monthly_candidates SET refresh_attempts=refresh_attempts+1 WHERE note_id=?', (note_id,))
            if found:
                self.db.execute('UPDATE notes SET token=?,source=? WHERE note_id=?', (found['token'], found['source'], note_id))
                self.db.execute("UPDATE monthly_candidates SET reason='' WHERE note_id=?", (note_id,))
            else:
                self.db.execute("UPDATE monthly_candidates SET reason='link_refresh_not_found' WHERE note_id=?", (note_id,))
        if not found:
            raise StopRun('monthly_link_refresh_needs_review')

    def next_sample(self):
        rows = self.db.execute(
            "SELECT c.*,n.state AS note_state,n.reason AS note_reason,n.detail IS NOT NULL AS has_detail,"
            "n.pages AS note_pages "
            "FROM monthly_candidates c JOIN notes n USING(note_id) "
            "WHERE c.selected=1 AND c.origin='new' AND n.state!='complete'").fetchall()
        if not rows:
            return None
        if self.config.session_pacing is not None:
            # Session mode reads one note to the end (or to the page cap) before opening the next,
            # instead of interleaving comment pages of different notes.
            active = [r for r in rows if r['has_detail'] and r['note_state'] == 'comments' and r['note_pages']]
            if active:
                return max(active, key=lambda r: (r['last_used'] or 0, r['priority'] or ''))
        # Rotate months, retaining one comment cursor per selected note.
        # Because verify_selected() does not bump month_last_used, a newly verified note
        # naturally stays at the front of the queue to immediately fetch its comments.
        order = {m: i for i, m in enumerate(self.task['month_order'])}
        last = self.task.get('month_last_used', {})
        return min(rows, key=lambda r: (last.get(r['month'], 0), order[r['month']], r['last_used'], r['priority']))

    async def run(self, already_ready=False):
        self.preflight()
        if not already_ready:
            await self.engine.session.ensure_ready()
        while True:
            self.preflight()
            if self.task['phase'] == 'complete':
                raise StopRun('monthly_sampling_complete')
            if self.task['phase'] in ('searching', 'discovering'):
                if await self.search():
                    continue
                row = self.db.execute("SELECT * FROM monthly_candidates WHERE status='pending' ORDER BY rowid LIMIT 1").fetchone()
                if row is None:
                    self.freeze()
                    continue
            else:
                row = self.next_sample()
                if row is None:
                    self.task['phase'] = 'complete'
                    self.save_task()
                    raise StopRun('monthly_sampling_complete')
                if row['note_state'] == 'needs_review':
                    raise StopRun('monthly_comments_needs_review')
            note_id = row['note_id']
            if row['reason'].startswith('link_'):
                await self.refresh(row)
                continue
            try:
                if self.task['phase'] in ('searching', 'discovering'):
                    await self.verify(row)
                elif not row['has_detail']:
                    await self.verify_selected(row)
                else:
                    note = self.db.execute('SELECT * FROM notes WHERE note_id=?', (note_id,)).fetchone()
                    raw = await self.engine.session.call('comments', lambda: self.engine.session.adapter.comments(
                        note_id, note['token'], note['cursor']), note_id, note['cursor'])
                    comments, cursor, more = self.engine.validate('comments', comments_page, raw, note_id)
                    self.store.save_comments_page(note_id, note['cursor'], cursor, comments, more, self.clock.now(), self.config)
                    self.task['sequence'] += 1
                    self.task.setdefault('month_last_used', {})[row['month']] = self.task['sequence']
                    with self.store.transaction():
                        self.db.execute('UPDATE monthly_candidates SET last_used=? WHERE note_id=?', (self.task['sequence'], note_id))
                        self.save_task()
                    self.engine.progress('已保存入选帖一级评论；%s' % progress_description(self.store))
            except Unavailable as exc:
                reason = 'empty_note_text' if str(exc) == 'empty_note_text' else 'note_unavailable'
                with self.store.transaction():
                    self.store.mark_note(note_id, 'unavailable', reason, self.clock.now())
                    self.db.execute(
                        "UPDATE monthly_candidates SET status='excluded',reason=?,selected=0 WHERE note_id=?",
                        (reason, note_id))
                    if self.task['phase'] not in ('searching', 'discovering'):
                        self.fill_slots()
                self.engine.progress('候选帖已排除（%s），同月顺位递补；%s' % (
                    reason, progress_description(self.store)))
            except StaleLink:
                self.db.execute("UPDATE monthly_candidates SET reason='link_expired' WHERE note_id=?", (note_id,))


def sample_tables(store, config, local):
    """Return the same three-sheet schema, with only selected samples (including reused rows)."""
    check_task(store, config)
    result = {name: [rows[0]] for name, rows in local.items()}
    selected = list(store.db.execute('SELECT * FROM monthly_candidates WHERE selected=1 ORDER BY month,priority')) if store.get('monthly_task') else []
    new_ids = {r['note_id'] for r in selected if r['origin'] == 'new'}
    for name, rows in local.items():
        index = rows[0].index('note_id')
        result[name].extend(row for row in rows[1:] if row[index] in new_ids)
    for candidate in selected:
        if candidate['origin'] == 'total':
            snapshot = json.loads(candidate['snapshot'])
            for name, rows in result.items():
                rows.extend([record.get(k, '') for k in rows[0]] for record in snapshot.get(name, []))
        # Keep exact group membership even when the total's original sources differ.
        for source in store.db.execute('SELECT * FROM monthly_sources WHERE note_id=?', (candidate['note_id'],)):
            record = dict(source)
            record.update(sort=config.sort, sampling_version=config.sampling_version)
            result['sources'].append([record.get(k, '') for k in result['sources'][0]])
    for name, rows in result.items():
        seen, unique = set(), []
        for row in rows[1:]:
            key = str(row[0]) if name in ('notes', 'comments') else json.dumps(row, ensure_ascii=False)
            if key not in seen:
                seen.add(key)
                unique.append(row)
        result[name] = [rows[0]] + unique
    return result


def candidate_records(store):
    if not store.get('monthly_task'):
        return []
    candidates = []
    for row in store.db.execute('SELECT * FROM monthly_candidates ORDER BY month,priority,note_id'):
        record = {k: row[k] for k in ('note_id', 'month', 'status', 'reason', 'origin', 'selected', 'priority')}
        record['keywords'] = json.dumps([r[0] for r in store.db.execute(
            'SELECT DISTINCT keyword FROM monthly_sources WHERE note_id=? ORDER BY keyword', (row['note_id'],))], ensure_ascii=False)
        snapshot = json.loads(row['snapshot']) if row['snapshot'] else {}
        record['total_sha256'] = snapshot.get('_provenance', {}).get('total_sha256', '')
        candidates.append(record)
    return candidates


def write_reports(directory, report, candidates):
    import csv
    from .export import csv_value
    if not report:
        return
    for filename, rows, header in [
        ('monthly_coverage.csv', report['coverage'], list(report['coverage'][0])),
        ('monthly_candidates.csv', candidates,
         ['note_id', 'month', 'status', 'reason', 'origin', 'selected', 'priority', 'keywords', 'total_sha256'])]:
        with (directory / filename).open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.writer(stream)
            writer.writerow(header)
            writer.writerows([csv_value(row.get(k, '')) for k in header] for row in rows)
