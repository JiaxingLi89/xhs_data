import fcntl
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from scripts.update_monthly import apply_update, UpdateError
from xhs_research.monthly import DEFAULT_POLICY


ROOT = Path(__file__).resolve().parents[1]


class UpdateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.target, self.package = self.root / '个人采集', self.root / '更新包'
        self.target.mkdir()
        self.package.mkdir()
        files, baseline = {}, {}
        for source in sorted(ROOT.glob('xhs_research/*.py')) + [ROOT / 'upstream.lock.json']:
            name = str(source.relative_to(ROOT))
            incoming = self.package / 'payload' / name
            incoming.parent.mkdir(parents=True, exist_ok=True)
            incoming.write_bytes(source.read_bytes())
            files[name] = hashlib.sha256(incoming.read_bytes()).hexdigest()
            if source.name != 'monthly.py':
                old = self.target / name
                old.parent.mkdir(parents=True, exist_ok=True)
                old.write_bytes(source.read_bytes() + (b'\n# previous version\n' if name.endswith('.py') else b'\n'))
                baseline[name] = hashlib.sha256(old.read_bytes()).hexdigest()
        self.manifest = dict(format=1, release='test', files=files, supported_versions=[baseline], monthly_defaults=DEFAULT_POLICY)
        (self.package / 'manifest.json').write_text(json.dumps(self.manifest))
        self.config = dict(keywords=['自己的 搜索词', '另一个词'], request_interval_seconds=[180, 360],
                           data_dir='my-data', export_dir='my-exports', notes_per_run=7,
                           total_research_path='自己的总表.xlsx', browser_proxy_mode='system')
        (self.target / 'config.json').write_text(json.dumps(self.config))
        for name in ['my-data/research.sqlite3', 'my-data/browser-profile/Cookies', '自己的总表.xlsx', 'my-exports/old.csv']:
            path = self.target / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b'personal bytes')

    def tearDown(self):
        self.tmp.cleanup()

    def test_preserves_personal_files_and_config_and_is_idempotent(self):
        backup = apply_update(self.package, self.target)
        self.assertTrue(backup.is_dir())
        updated = json.loads((self.target / 'config.json').read_text())
        for k, v in self.config.items():
            self.assertEqual(updated[k], v)
        self.assertEqual(updated['monthly_sampling'], DEFAULT_POLICY)
        self.assertEqual(json.loads((backup / 'config.json').read_text()), self.config)
        for name in ['my-data/research.sqlite3', 'my-data/browser-profile/Cookies', '自己的总表.xlsx', 'my-exports/old.csv']:
            self.assertEqual((self.target / name).read_bytes(), b'personal bytes')
        self.assertIsNone(apply_update(self.package, self.target))

    def test_unknown_version_fails_without_overwrite(self):
        path = self.target / 'xhs_research/engine.py'
        path.write_text('custom code')
        with self.assertRaises(UpdateError):
            apply_update(self.package, self.target)
        self.assertEqual(path.read_text(), 'custom code')
        self.assertEqual(json.loads((self.target / 'config.json').read_text()), self.config)
        self.assertFalse(list(self.target.glob('monthly-update-backup-*')))

    def test_published_first_monthly_release_upgrades_without_changing_checkpoints(self):
        self.assert_published_release_upgrade('mac-monthly-update-20261205.zip')

    def test_published_r2_upgrades_without_changing_checkpoints(self):
        self.assert_published_release_upgrade('mac-monthly-update-20261205-r2.zip')

    def assert_published_release_upgrade(self, archive_name):
        archive = ROOT / 'dist' / archive_name
        with zipfile.ZipFile(archive) as release:
            prefix = archive.stem + '/'
            old_manifest = json.loads(release.read(prefix + 'manifest.json'))
            old_runtime = {n: h for n, h in old_manifest['files'].items()
                           if n.startswith('xhs_research/') or n == 'upstream.lock.json'}
            for name, expected in old_runtime.items():
                data = release.read(prefix + 'payload/' + name)
                self.assertEqual(hashlib.sha256(data).hexdigest(), expected)
                (self.target / name).write_bytes(data)
        baselines = json.loads((ROOT / 'scripts/monthly_update_baselines.json').read_text())
        self.assertIn(old_runtime, baselines)
        self.manifest['supported_versions'] = baselines
        (self.package / 'manifest.json').write_text(json.dumps(self.manifest))
        custom_policy = dict(DEFAULT_POLICY, start_month='2022-01', notes_per_group_month=7)
        self.config['monthly_sampling'] = custom_policy
        self.config.update(stage='formal', reviewed_notes=10)
        (self.target / 'config.json').write_text(json.dumps(self.config))
        # A real v1-format task/checkpoint file must be left byte-for-byte intact.
        import sqlite3
        checkpoint = self.target / 'my-data/research.sqlite3'
        checkpoint.write_bytes(b'')
        with sqlite3.connect(checkpoint) as db:
            db.execute('CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT)')
            db.execute('INSERT INTO meta VALUES(?,?)', ('monthly_task', json.dumps(
                dict(version=1, seed='preserve-seed', phase='collecting', policy=custom_policy))))
            db.execute('CREATE TABLE monthly_candidates(note_id TEXT,selected INTEGER,priority TEXT)')
            db.execute("INSERT INTO monthly_candidates VALUES('chosen',1,'stable-priority')")
        before = checkpoint.read_bytes()
        before_config = (self.target / 'config.json').read_bytes()
        backup = apply_update(self.package, self.target)
        self.assertTrue(backup.is_dir())
        self.assertEqual(checkpoint.read_bytes(), before)
        self.assertEqual((self.target / 'config.json').read_bytes(), before_config)
        self.assertEqual((self.target / 'my-data/browser-profile/Cookies').read_bytes(), b'personal bytes')
        self.assertIsNone(apply_update(self.package, self.target))

    def test_running_worker_blocks_update(self):
        with (self.target / 'my-data/worker.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaisesRegex(UpdateError, '仍在运行'):
                apply_update(self.package, self.target)
        self.assertFalse(list(self.target.glob('monthly-update-backup-*')))

    def test_corrupt_package_is_rejected(self):
        (self.package / 'payload/xhs_research/engine.py').write_text('broken')
        with self.assertRaisesRegex(UpdateError, '校验失败'):
            apply_update(self.package, self.target)

    def test_partial_failure_rolls_back_program_and_config(self):
        from scripts import update_monthly
        original = {p: p.read_bytes() for p in self.target.rglob('*') if p.is_file()}
        real_write = update_monthly.atomic_write
        writes = []
        def failing(path, data):
            writes.append(path)
            if len(writes) == 3:
                raise OSError('simulated disk error')
            return real_write(path, data)
        with patch.object(update_monthly, 'atomic_write', side_effect=failing), self.assertRaises(OSError):
            apply_update(self.package, self.target)
        for path, data in original.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertFalse((self.target / 'xhs_research/monthly.py').exists())


if __name__ == '__main__':
    unittest.main()
