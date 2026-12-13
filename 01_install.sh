#!/usr/bin/env bash
set -u
cd "$(dirname "$0")"
export PYTHONUTF8=1
PY=""
for name in python3.12 python3.13 python3.14 python3.11 python3.10 python3; do
  if command -v "$name" >/dev/null 2>&1 && "$name" -c 'import sys; assert sys.version_info >= (3, 10)' 2>/dev/null; then
    PY="$name"; break
  fi
done
if [ -z "$PY" ]; then
  echo "[!] Python 3.10+ not found. Ubuntu/Debian: sudo apt install python3 python3-venv"
  exit 2
fi
echo "Using $PY   (extra options, e.g.  ./01_install.sh --source tuna )"
exec "$PY" scripts/setup_live.py "$@"
