#!/usr/bin/env python3
"""Offline, allowlisted Mac update. Never copies a sender's data or config."""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from uuid import uuid4


class UpdateError(Exception):
    pass


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def safe_path(root, relative):
    part = Path(relative)
    if part.is_absolute() or '..' in part.parts or not part.parts:
        raise UpdateError('更新清单含无效路径。')
    path = root / part
    for node in [path, *path.parents]:
        if node == root:
            break
        if node.is_symlink():
            raise UpdateError('更新路径含符号链接，请使用普通项目副本：' + relative)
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


def apply_update(package, target):
    package, target = Path(package).resolve(), Path(target).resolve()
    if sys.platform != 'darwin':
        raise UpdateError('此更新包仅用于 Mac 版。')
    manifest = json.loads((package / 'manifest.json').read_text(encoding='utf-8'))
    if manifest.get('format') != 1:
        raise UpdateError('不支持的更新包格式。')
    payload = package / 'payload'
    files = manifest['files']
    for name, expected in files.items():
        if not ((name.startswith('xhs_research/') and len(Path(name).parts) == 2 and name.endswith('.py'))
                or name in ('upstream.lock.json', 'docs/月度抽样更新说明.md')):
            raise UpdateError('更新清单包含非程序文件。')
        if digest(safe_path(payload, name)) != expected:
            raise UpdateError('更新包校验失败：' + name)
        safe_path(target, name)
    config_path = safe_path(target, 'config.json')
    try:
        original_config = config_path.read_bytes()
        config = json.loads(original_config)
    except (OSError, ValueError) as exc:
        raise UpdateError('目标文件夹没有有效的 config.json。') from exc
    state_name = config.get('data_dir', 'data')
    if not isinstance(state_name, str) or not state_name:
        raise UpdateError('data_dir 无效。')
    state_dir = safe_path(target, state_name)
    if state_dir == target:
        raise UpdateError('data_dir 不能是项目根目录。')
    runtime_names = {n for n in files if n.startswith('xhs_research/') or n == 'upstream.lock.json'}
    installed_names = {'xhs_research/' + p.name for p in (target / 'xhs_research').glob('*.py')}
    def matches(baseline):
        return (installed_names == {n for n in baseline if n.startswith('xhs_research/')} and
                all(digest(safe_path(target, n)) == h for n, h in baseline.items()))
    supported = manifest['supported_versions'] + [{n: files[n] for n in runtime_names}]
    if not any(matches(version) for version in supported):
        raise UpdateError('此项目版本不在已验证更新范围，或程序有个人修改；未覆盖任何文件。请提供程序版本供制作对应更新包。')
    updated = dict(config)
    if updated.get('monthly_sampling') is None:
        updated['monthly_sampling'] = manifest['monthly_defaults']
    if updated.get('total_research_path') is None:
        updated['total_research_path'] = 'totalresearch.xlsx'
    # Validate with the incoming code without importing the old installation.
    check = subprocess.run([sys.executable, '-B', '-c',
        'import sys,json; from pathlib import Path; sys.path.insert(0,sys.argv[1]); '
        'from xhs_research.config import Config; Config(**json.loads(sys.argv[2]),root=Path(sys.argv[3])).validate()',
        str(payload), json.dumps(updated), str(target)], capture_output=True, text=True, timeout=30)
    if check.returncode:
        raise UpdateError('个人配置与新版不兼容，未更新。请核对配置字段；原配置保留。')
    state_dir.mkdir(parents=True, exist_ok=True)
    lock_path = safe_path(target, str(Path(state_name) / 'worker.lock'))
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateError('采集仍在运行，请先 Ctrl+C 停止整个采集循环。') from exc
        # Recheck after locking so no running worker can change config mid-update.
        if config_path.read_bytes() != original_config or not any(matches(version) for version in supported):
            raise UpdateError('检查期间程序或配置发生变化，请停止其他操作后重试。')
        changed = {name: safe_path(payload, name).read_bytes() for name in files
                   if digest(safe_path(target, name)) != files[name]}
        config_bytes = (json.dumps(updated, ensure_ascii=False, indent=2) + '\n').encode()
        if updated != config:
            changed['config.json'] = config_bytes
        if not changed:
            return None
        backup = target / ('monthly-update-backup-' + uuid4().hex)
        backup.mkdir(mode=0o700)
        old = {}
        for name in changed:
            path = safe_path(target, name)
            old[name] = path.read_bytes() if path.exists() else None
            if old[name] is not None:
                saved = backup / name
                saved.parent.mkdir(parents=True, exist_ok=True)
                saved.write_bytes(old[name])
        (backup / 'update-record.json').write_text(json.dumps(
            dict(release=manifest['release'], originally_absent=[n for n, b in old.items() if b is None],
                 files=list(changed)), ensure_ascii=False, indent=2), encoding='utf-8')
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
    finally:
        os.close(fd)


def main():
    parser = argparse.ArgumentParser(description='Mac 月度抽样增量更新；不访问网络，不启动采集')
    parser.add_argument('--target', type=Path, help='原采集项目文件夹')
    args = parser.parse_args()
    target = args.target
    if target is None:
        value = input('请粘贴原采集项目文件夹的完整路径（不是更新包目录）：\n').strip().strip("\"'")
        if not value:
            print('未输入路径，未更新。')
            return 2
        target = Path(value)
    try:
        backup = apply_update(Path(__file__).resolve().parent, target)
        if backup:
            print('更新完成；原程序与配置备份：' + str(backup))
        else:
            print('已是此版本，配置和数据未改动。')
        print('请核对原 config.json：全部 keywords 合为一组，每月合计10篇；已保留个人关键词和停顿设置。')
        print('确认最新 totalresearch.xlsx 已放妥，再使用原入口启动。数据库首次启用月度模式时另行备份。')
        return 0
    except (UpdateError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
        print('更新未完成：' + str(exc), file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
