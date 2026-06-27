#!/usr/bin/env bash
# NeckQuest proxy server launcher.
# Uses the shared repo venv (venv-docker / venv-host); see scripts/venv.sh.
# All args are passed through (e.g. --ip 192.168.1.8 --port 8080).
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../scripts/venv.sh
source "$SCRIPT_DIR/../scripts/venv.sh"

cd "$SCRIPT_DIR"
echo "[run] http://127.0.0.1:8080"
exec python app.py "$@"
