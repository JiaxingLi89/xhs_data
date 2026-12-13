"""Cross-platform (macOS / Windows / Linux) isolated .venv live dependency installer."""
from __future__ import annotations

import argparse
import glob
import os
import shutil
import subprocess
import sys
import venv
from pathlib import Path


SOURCES = {
    "pypi": "https://pypi.org/simple",
    "tuna": "https://mirrors.tuna.tsinghua.edu.cn/pypi/web/simple",
}


def _venv_python(environment: Path) -> Path:
    if os.name == "nt":
        return environment / "Scripts" / "python.exe"
    return environment / "bin" / "python"


def _probe_python(command: list[str]) -> bool:
    try:
        out = subprocess.check_output(
            command + ["-c", "import sys, struct; print(int(sys.version_info >= (3, 10) and (sys.platform != 'win32' or struct.calcsize('P') == 8)))"],
            text=True,
            timeout=15,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out == "1"
    except (OSError, subprocess.SubprocessError):
        return False


def _find_compatible_python() -> list[str] | None:
    candidates: list[list[str]] = []
    if os.name == "nt":
        candidates += [["py", "-3.12"], ["py", "-3"], ["python3.12"], ["python3"], ["python"]]
        for base in (os.environ.get("LOCALAPPDATA"), os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432")):
            if not base:
                continue
            for pattern in (
                os.path.join(base, "Programs", "Python", "Python3*", "python.exe"),
                os.path.join(base, "Python3*", "python.exe"),
            ):
                for match in sorted(glob.glob(pattern), reverse=True):
                    candidates.append([match])
    else:
        for name in ("python3.12", "python3.13", "python3.14", "python3.11", "python3.10", "python3"):
            found = shutil.which(name)
            if found:
                candidates.append([found])
        for dist in ("miniconda3", "miniforge3", "anaconda3"):
            p = Path.home() / dist / "bin" / "python"
            if p.is_file():
                candidates.append([str(p)])
    for cmd in candidates:
        if _probe_python(cmd):
            return cmd
    return None


def main(argv=None):
    parser = argparse.ArgumentParser(description="安装小红书实采依赖到项目本地 .venv（支持 macOS / Windows / Linux）")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--wheels", type=Path, help="从本地 wheel 目录离线安装，不访问网络")
    source.add_argument("--source", choices=sorted(SOURCES), default=None, help="选择 pip 源：pypi 或 tuna")
    args = parser.parse_args(argv)

    if sys.version_info < (3, 10):
        cmd = _find_compatible_python()
        if cmd:
            print("使用已有兼容 Python 环境创建项目虚拟环境：" + " ".join(cmd), flush=True)
            return subprocess.run(cmd + [str(Path(__file__).resolve()), *(sys.argv[1:] if argv is None else argv)]).returncode
        print("实采依赖需要 Python >= 3.10（推荐 64 位 Python 3.12）。请先安装后重试。", file=sys.stderr)
        return 2

    root = Path(__file__).resolve().parents[1]
    environment = root / ".venv"
    venv.EnvBuilder(with_pip=True, symlinks=(os.name != "nt")).create(environment)
    python = _venv_python(environment)
    command = [
        str(python), "-m", "pip", "--isolated", "--disable-pip-version-check",
        "install", "--no-cache-dir", "--retries", "0", "--timeout", "30",
        "-r", str(root / "requirements-live.txt"),
    ]
    if args.wheels:
        if not args.wheels.is_dir():
            print("离线依赖目录不存在：" + str(args.wheels), file=sys.stderr)
            return 2
        command += ["--no-index", "--find-links", str(args.wheels.resolve())]
    else:
        command += ["--index-url", SOURCES[args.source or "pypi"]]

    installed = subprocess.run(command, cwd=root)
    if installed.returncode:
        print("依赖安装未完成，项目虚拟环境已保留。可重试、使用 --source tuna 或 --wheels 本地目录。", file=sys.stderr)
        return 2

    # Save a resolved dependency snapshot for later reproduction; never auto-upgrade it.
    freeze = subprocess.check_output([str(python), "-m", "pip", "freeze"], text=True)
    (root / "requirements-resolved.txt").write_text(freeze, encoding="utf-8")
    result = subprocess.run([str(python), "-m", "xhs_research", "doctor"], cwd=root)
    if result.returncode:
        print("依赖已安装，但环境检查未通过。请按 doctor 中的 issues 提示处理（切换浏览器可运行 python -m xhs_research browser）。", file=sys.stderr)
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
