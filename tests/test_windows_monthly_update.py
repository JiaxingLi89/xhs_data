import contextlib
import hashlib
import io
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import update_windows_monthly as updater
from scripts.build_windows_monthly_update import build, RELEASE, WINDOWS


class WindowsUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.shared = tempfile.TemporaryDirectory(prefix='Windows package ')
        with contextlib.redirect_stdout(io.StringIO()):
            cls.archive = build(cls.shared.name)
        with zipfile.ZipFile(cls.archive) as archive:
            archive.extractall(cls.shared.name)
        cls.package = Path(cls.shared.name) / RELEASE

    @classmethod
    def tearDownClass(cls):
        cls.shared.cleanup()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix='中文 space Windows ')
        self.addCleanup(self.tmp.cleanup)
        self.target = Path(self.tmp.name)
        with zipfile.ZipFile(WINDOWS / 'tests/fixtures/windows-before-monthly.zip') as fixture:
            fixture.extractall(self.target)
        self.config = dict(keywords=['自己的 搜索词', '另一词'], stage='pilot', reviewed_notes=0,
                           pilot_notes=50, daily_requests_pilot=700, comment_sort='time_asc',
                           request_interval_seconds=[180, 360], notes_per_run=8,
                           data_dir='个人数据', export_dir='个人结果', browser_channel='msedge',
                           total_research_path='个人总表.xlsx', run_timeout_seconds=None)
        self.config_path = self.target / 'config.json'
        self.config_path.write_text(json.dumps(self.config, ensure_ascii=False), encoding='utf-8')
        self.state = self.target / '个人数据'
        self.state.mkdir()
        self.db_path = self.state / 'research.sqlite3'
        with sqlite3.connect(self.db_path) as db:
            db.execute('CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)')
            db.execute('INSERT INTO meta VALUES(?,?)', ('next_request_at', '123456'))
        self.personal = {}
        for name in ['个人数据/browser-profile-msedge/Cookies', '个人总表.xlsx', '个人结果/old.csv']:
            path = self.target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'personal content')
            self.personal[path] = path.read_bytes()
        self.personal[self.db_path] = self.db_path.read_bytes()
        self.addCleanup(patch.stopall)
        patch.object(updater.sys, 'platform', 'win32').start()
        patch.object(updater, 'target_python', return_value=sys.executable).start()

    def apply(self):
        return updater.apply_update(self.package, self.target)

    def test_actual_old_runtime_updates_unifies_and_preserves_personal_data(self):
        backup = self.apply()
        self.assertTrue(backup.is_dir())
        updated = json.loads(self.config_path.read_text(encoding='utf-8'))
        profile = json.loads((self.package / 'manifest.json').read_text(encoding='utf-8'))['collection_profile']
        for key, value in profile.items():
            self.assertEqual(updated[key], value, key)
        for key in ['keywords', 'data_dir', 'export_dir', 'browser_channel', 'total_research_path']:
            self.assertEqual(updated[key], self.config[key])
        self.assertNotIn('pilot_notes', updated)
        self.assertNotIn('reviewed_notes', updated)
        self.assertNotIn('comment_sort', updated)
        for path, data in self.personal.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual(json.loads((backup / 'config.json').read_text(encoding='utf-8')), self.config)
        updated['request_interval_seconds'] = [150, 330]
        self.config_path.write_text(json.dumps(updated), encoding='utf-8')
        self.assertIsNone(self.apply())
        self.assertEqual(json.loads(self.config_path.read_text())['request_interval_seconds'], [150, 330])

    def test_first_update_adds_default_total_without_shipping_workbook(self):
        self.config.pop('total_research_path')
        self.config_path.write_text(json.dumps(self.config), encoding='utf-8')
        self.apply()
        self.assertEqual(json.loads(self.config_path.read_text())['total_research_path'], 'totalresearch.xlsx')
        self.assertFalse((self.target / 'totalresearch.xlsx').exists())

    def test_active_lock_blocks_without_backup(self):
        with updater.update_lock(self.state / 'worker.lock'):
            with self.assertRaisesRegex(updater.UpdateError, '仍在运行'):
                self.apply()
        self.assertFalse(list(self.target.glob('monthly-update-backup-*')))

    def test_unknown_code_and_corrupt_payload_are_rejected(self):
        path = self.target / 'xhs_research/engine.py'
        original = path.read_bytes()
        path.write_bytes(original + b'\n# custom\n')
        with self.assertRaisesRegex(updater.UpdateError, '版本未知'):
            self.apply()
        path.write_bytes(original)
        with patch.object(updater, 'digest', return_value='bad'):
            with self.assertRaisesRegex(updater.UpdateError, '校验失败'):
                self.apply()
        self.assertFalse(list(self.target.glob('monthly-update-backup-*')))

    def test_failed_last_write_rolls_back_config_marker_and_program(self):
        original = {p: p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
        write = updater.atomic_write
        def fail_marker(path, data):
            if path.name == 'monthly-update-installed.json':
                raise OSError('simulated disk failure')
            return write(path, data)
        with patch.object(updater, 'atomic_write', side_effect=fail_marker):
            with self.assertRaisesRegex(OSError, 'disk failure'):
                self.apply()
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data, str(path))
        self.assertFalse((self.target / 'xhs_research/monthly.py').exists())
        self.assertFalse((self.target / 'monthly-update-installed.json').exists())

    def test_conflicting_monthly_task_stops_before_program_or_config_changes(self):
        with sqlite3.connect(self.db_path) as db:
            db.execute('INSERT INTO meta VALUES(?,?)', ('monthly_task', json.dumps(dict(fingerprint='other', seed='keep'))))
        original = {p: p.read_bytes() for p in [self.db_path, self.config_path, self.target / 'xhs_research/engine.py']}
        with self.assertRaisesRegex(updater.UpdateError, '已有月度任务'):
            self.apply()
        self.assertFalse(list(self.target.glob('monthly-update-backup-*')))
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data)

    def test_matching_task_preserves_seed_and_checkpoints(self):
        manifest = json.loads((self.package / 'manifest.json').read_text(encoding='utf-8'))
        matching = dict(self.config, **manifest['collection_profile'])
        with sqlite3.connect(self.db_path) as db:
            db.execute('INSERT INTO meta VALUES(?,?)', ('monthly_task', json.dumps(dict(
                fingerprint=updater.task_fingerprint(matching), seed='keep', phase='collecting'))))
        original = self.db_path.read_bytes()
        self.apply()
        self.assertEqual(self.db_path.read_bytes(), original)

    def test_rejects_windows_path_aliases_and_traversal(self):
        for name in ['../escape', r'C:\outside', r'..\outside', 'CON', 'data.', 'xhs_research/a.py:stream']:
            with self.subTest(name=name), self.assertRaises(updater.UpdateError):
                updater.safe_path(self.target, name)

    def test_archive_integrity_privacy_and_cmd_encoding(self):
        manifest = json.loads((self.package / 'manifest.json').read_text(encoding='utf-8'))
        for name, expected in manifest['files'].items():
            self.assertEqual(hashlib.sha256((self.package / 'payload' / name).read_bytes()).hexdigest(), expected)
            self.assertTrue(updater.allowed_file(name))
        files = [p.relative_to(self.package).as_posix() for p in self.package.rglob('*') if p.is_file()]
        self.assertFalse(any(p.endswith(('.sqlite3', '.xlsx')) or '/.venv/' in p or 'Cookies' in p or
                             p == 'payload/config.json' for p in files))
        cmd = (self.package / '更新.cmd').read_bytes()
        self.assertTrue(cmd.isascii())
        self.assertEqual(cmd.count(b'\n'), cmd.count(b'\r\n'))
        self.assertIn(b'cd /d "%~dp0"', cmd)

    def test_packaged_updater_matches_tested_source(self):
        self.assertEqual((self.package / 'update_monthly.py').read_bytes(), Path(updater.__file__).read_bytes())
