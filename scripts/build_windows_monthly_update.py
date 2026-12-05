"""Build the Windows update from a strict public-file allowlist."""
from pathlib import Path
import hashlib
import json
import zipfile

ROOT = Path(__file__).resolve().parents[1]
WINDOWS = ROOT / 'windows采集版'
RELEASE = 'windows-monthly-update-20261205'


def build(output=None):
    files = sorted(WINDOWS.glob('xhs_research/*.py')) + [WINDOWS / n for n in
        ('upstream.lock.json', 'README.md', 'VALIDATION.md', 'SOURCE.json', 'PACKAGE_FILES.txt',
         'docs/月度抽样更新说明.md')]
    hashes = {p.relative_to(WINDOWS).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest() for p in files}
    manifest = dict(format=1, platform='windows', release=RELEASE, files=hashes,
                    supported_versions=json.loads((ROOT / 'scripts/windows_monthly_update_baselines.json').read_text()),
                    collection_profile=json.loads((ROOT / 'scripts/windows_monthly_profile.json').read_text()))
    launcher = '''@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%~dp0"
where py >nul 2>nul
if not errorlevel 1 goto use_py
where python >nul 2>nul
if not errorlevel 1 goto use_python
echo Python not found. Run 01_install.cmd in the original project first.
pause >nul
exit /b 2
:use_py
py -3.12 update_monthly.py
set "RESULT=%ERRORLEVEL%"
goto finish
:use_python
python update_monthly.py
set "RESULT=%ERRORLEVEL%"
:finish
echo.
pause
exit /b %RESULT%
'''.replace('\n', '\r\n').encode('ascii')
    output = Path(output) if output is not None else ROOT / 'dist'
    output.mkdir(exist_ok=True)
    path = output / (RELEASE + '.zip')
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        def add(name, data):
            info = zipfile.ZipInfo(RELEASE + '/' + name)
            info.create_system = 0
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
        for source in files:
            add('payload/' + source.relative_to(WINDOWS).as_posix(), source.read_bytes())
        add('manifest.json', json.dumps(manifest, ensure_ascii=False, indent=2).encode())
        add('update_monthly.py', (ROOT / 'scripts/update_windows_monthly.py').read_bytes())
        add('更新.cmd', launcher)
        add('使用说明.txt', (WINDOWS / 'docs/月度抽样更新说明.md').read_bytes())
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_suffix('.zip.sha256').write_text(checksum + '  ' + path.name + '\n', encoding='ascii')
    print(path)
    print('SHA256: ' + checksum)
    return path


if __name__ == '__main__':
    build()
