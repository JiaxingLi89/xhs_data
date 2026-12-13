#!/usr/bin/env bash
set -u
cd "$(dirname "$0")"
export PYTHONUTF8=1
if [ ! -x .venv/bin/python ]; then
  echo "[!] .venv not found. Run ./01_install.sh first."
  exit 2
fi
exec .venv/bin/python -m xhs_research review-menu "$@"
