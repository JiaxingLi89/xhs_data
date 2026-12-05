#!/usr/bin/env python3
"""Build a small allowlisted update; never package data, cookies, or personal config."""
from pathlib import Path
import hashlib
import json
import zipfile


ROOT = Path(__file__).resolve().parents[1]
RELEASE = 'mac-monthly-update-20261205-r3'


def build():
    files = sorted(ROOT.glob('xhs_research/*.py')) + [ROOT / 'upstream.lock.json', ROOT / 'docs/月度抽样更新说明.md']
    hashes = {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    baselines = json.loads((ROOT / 'scripts/monthly_update_baselines.json').read_text(encoding='utf-8'))
    manifest = dict(format=1, release=RELEASE, files=hashes, supported_versions=baselines,
                    monthly_defaults=dict(start_month='2021-11', end_month='2025-12',
                                          notes_per_group_month=10, max_search_pages_per_keyword=50))
    output = ROOT / 'dist'
    output.mkdir(exist_ok=True)
    path = output / (RELEASE + '.zip')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        def add(name, data, executable=False):
            info = zipfile.ZipInfo(RELEASE + '/' + name)
            info.create_system = 3
            info.external_attr = (0o100755 if executable else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
        for source in files:
            add('payload/' + str(source.relative_to(ROOT)), source.read_bytes())
        add('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2).encode())
        add('update_monthly.py', (ROOT / 'scripts/update_monthly.py').read_bytes())
        add('更新.command', '#!/bin/zsh\ncd -- "$(dirname -- "$0")" || exit 1\npython3 update_monthly.py\nresult=$?\nprintf "\\n按回车关闭窗口。"\nread -r answer\nexit "$result"\n', True)
        add('使用说明.txt', (ROOT / 'docs/月度抽样更新说明.md').read_bytes())
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_suffix('.zip.sha256').write_text(digest + '  ' + path.name + '\n', encoding='utf-8')
    print(path)
    print('SHA256: ' + digest)
    return path


if __name__ == '__main__':
    build()
