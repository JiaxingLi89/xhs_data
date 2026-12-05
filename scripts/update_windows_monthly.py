#!/usr/bin/env python3
"""Offline Windows update. No research data, workbook or session is distributed."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import errno
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import sqlite3
import subprocess
import sys
import tempfile
from uuid import uuid4


class UpdateError(Exception):
    pass


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def safe_path(root, relative):
    part, win = Path(relative), PureWindowsPath(relative)
    if (not relative or part.is_absolute() or win.drive or win.root or
            '..' in part.parts or '..' in win.parts or ':' in relative or '\\' in relative or
            any(p.rstrip(' .') != p or PureWindowsPath(p).is_reserved() for p in part.parts)):
        raise UpdateError('无效或不安全的更新路径：' + relative)
    path = root / part
    for node in [path, *path.parents]:
        if node == root:
            break
        if node.is_symlink() or (hasattr(node, 'is_junction') and node.is_junction()):
            raise UpdateError('更新路径含符号链接或目录联接：' + relative)
    return path


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.monthly-update-', dir=str(path.parent))
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def update_lock(path):
    fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
    acquired = False
    try:
        try:
            if os.name == 'nt':
                import msvcrt
                if os.fstat(fd).st_size == 0:
                    os.write(fd, b'0')
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:  # Offline tests on the development host.
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except OSError as exc:
            if exc.errno not in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                raise
            raise UpdateError('采集仍在运行，请先 Ctrl+C 停止整个采集循环。') from exc
        yield
    finally:
        if acquired and os.name == 'nt':
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)


def target_python(target):
    python = target / '.venv' / 'Scripts' / 'python.exe'
    if not python.is_file():
        raise UpdateError('未找到原项目 .venv\\Scripts\\python.exe，请先运行原项目的 01_install.cmd。')
    return str(python)


def task_fingerprint(config):
    data = [sorted(dict.fromkeys(k.strip() for k in config['keywords'])), config.get('sort', 'general'),
            config.get('monthly_sampling'), config.get('comments_per_note'), config.get('max_comment_pages')]
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def check_existing_task(database, config):
    if not database.exists():
        return
    # Caller holds worker.lock. Immutable mode only when no WAL may contain new state.
    uri = database.resolve().as_uri() + '?mode=ro'
    if not database.with_name(database.name + '-wal').exists():
        uri += '&immutable=1'
    try:
        with sqlite3.connect(uri, uri=True) as db:
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone():
                return
            row = db.execute("SELECT value FROM meta WHERE key='monthly_task'").fetchone()
            if row and json.loads(row[0]).get('fingerprint') != task_fingerprint(config):
                raise UpdateError('已有月度任务与更新参数不一致；未修改程序或配置。请恢复原任务设置，独立研究使用新的 data_dir 和 export_dir。')
    except (sqlite3.Error, ValueError) as exc:
        raise UpdateError('无法安全检查已有数据库；未覆盖程序，请检查数据库状态。') from exc


def allowed_file(name):
    return ((name.startswith('xhs_research/') and len(Path(name).parts) == 2 and name.endswith('.py')) or
            name in {'upstream.lock.json', 'README.md', 'VALIDATION.md', 'SOURCE.json',
                     'PACKAGE_FILES.txt', 'docs/月度抽样更新说明.md'})


def apply_update(package, target):
    if sys.platform != 'win32':
        raise UpdateError('此更新包仅用于 Windows 版。')
    package, target = Path(package).resolve(), Path(target).resolve()
    manifest = json.loads((package / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('format') != 1 or manifest.get('platform') != 'windows':
        raise UpdateError('不支持的更新包格式。')
    payload, files = package / 'payload', manifest['files']
    for name, expected in files.items():
        if not allowed_file(name):
            raise UpdateError('更新清单包含非程序文件。')
        if digest(safe_path(payload, name)) != expected:
            raise UpdateError('更新包校验失败：' + name)
        safe_path(target, name)
    config_path = safe_path(target, 'config.json')
    original = config_path.read_bytes()
    config = json.loads(original)
    if not isinstance(config, dict):
        raise UpdateError('config.json 必须是 JSON 对象。')
    state_name = config.get('data_dir', 'data')
    if not isinstance(state_name, str):
        raise UpdateError('data_dir 无效。')
    # Legacy Windows JSON often uses backslashes for relative directories.
    state_name = state_name.replace('\\', '/')
    state_dir = safe_path(target, state_name)
    if state_dir == target:
        raise UpdateError('data_dir 不能是项目根目录。')
    runtime = {n: h for n, h in files.items() if n.startswith('xhs_research/') or n == 'upstream.lock.json'}
    def matches(baseline):
        installed = {'xhs_research/' + p.name for p in (target / 'xhs_research').glob('*.py')}
        return (installed == {n for n in baseline if n.startswith('xhs_research/')} and
                all(digest(safe_path(target, n)) == h for n, h in baseline.items()))
    supported = manifest['supported_versions'] + [runtime]
    if not any(matches(b) for b in supported):
        raise UpdateError('原程序版本未知或有个人代码修改；未覆盖任何文件，请提供版本制作对应更新包。')
    python = target_python(target)
    state_dir.mkdir(parents=True, exist_ok=True)
    with update_lock(safe_path(target, state_name + '/worker.lock')):
        if config_path.read_bytes() != original or not any(matches(b) for b in supported):
            raise UpdateError('检查期间程序或配置发生变化，请停止其他操作后重试。')
        marker = safe_path(target, 'monthly-update-installed.json')
        installed = json.loads(marker.read_text(encoding='utf-8')) if marker.exists() else {}
        repeated = installed.get('release') == manifest['release']
        updated = dict(config)
        if not repeated:
            updated.update(manifest['collection_profile'])
            for key in ('pilot_notes', 'reviewed_notes', 'daily_notes_pilot', 'daily_requests_pilot', 'comment_sort'):
                updated.pop(key, None)
            if updated.get('total_research_path') is None:
                updated['total_research_path'] = 'totalresearch.xlsx'
        check = subprocess.run([python, '-B', '-c',
            'import sys,json; from pathlib import Path; sys.path.insert(0,sys.argv[1]); '
            'from xhs_research.config import Config; Config(**json.loads(sys.argv[2]),root=Path(sys.argv[3])).validate()',
            str(payload), json.dumps(updated), str(target)], capture_output=True, text=True, timeout=30,
            env={**os.environ, 'PYTHONUTF8': '1'})
        if check.returncode:
            raise UpdateError('个人配置或 Python 环境与新版不兼容，未更新；请运行原项目 02_check.cmd 检查。')
        check_existing_task(safe_path(target, state_name + '/research.sqlite3'), updated)
        changed = {n: safe_path(payload, n).read_bytes() for n in files if digest(safe_path(target, n)) != files[n]}
        if updated != config:
            changed['config.json'] = (json.dumps(updated, ensure_ascii=False, indent=2) + '\n').encode()
        if not repeated:
            changed[marker.name] = (json.dumps(dict(release=manifest['release']), indent=2) + '\n').encode()
        if not changed:
            return None
        backup = target / ('monthly-update-backup-' + uuid4().hex)
        backup.mkdir()
        old = {}
        for name in changed:
            path = safe_path(target, name)
            old[name] = path.read_bytes() if path.exists() else None
            if old[name] is not None:
                saved = backup / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_bytes(old[name])
        (backup / 'update-record.json').write_text(json.dumps(dict(release=manifest['release'],
            originally_absent=[n for n, data in old.items() if data is None], files=list(changed)),
            ensure_ascii=False, indent=2), encoding='utf-8')
        written = []
        try:
            for name, data in changed.items():
                atomic_write(safe_path(target, name), data)
                written.append(name)
        except BaseException:
            for name in reversed(written):
                path = safe_path(target, name)
                if old[name] is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, old[name])
            raise
        return backup


def main():
    parser = argparse.ArgumentParser(description='Windows 月度采集离线更新；不启动采集')
    parser.add_argument('--target', type=Path, help='原采集项目文件夹')
    args = parser.parse_args()
    try:
        if args.target is None:
            value = input('请粘贴原采集项目文件夹的完整路径（不是更新包目录）：\n').strip().strip('"')
            if not value:
                raise UpdateError('未输入目录。')
            args.target = Path(value)
        backup = apply_update(Path(__file__).resolve().parent, args.target)
        print('更新完成；原程序和配置备份：' + str(backup) if backup else '已是此版本，个人配置和数据未改动。')
        print('首次安装已统一月度采集参数；全部关键词合为一组。直接正式采集，无需试采或 promote。')
        print('请确认原项目的 totalresearch.xlsx 已放妥，再双击原项目 05_run.cmd。')
        return 0
    except (UpdateError, OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print('更新未完成：' + str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
