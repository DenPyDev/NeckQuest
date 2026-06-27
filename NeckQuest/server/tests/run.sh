#!/usr/bin/env bash
# Run the offline server-side unit tests (EMG pipeline + classify engine).
# No device or running server required; pure numpy/scipy/sklearn.
# Uses the shared repo venv (venv-docker / venv-host); see scripts/venv.sh.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../scripts/venv.sh
source "$SCRIPT_DIR/../../scripts/venv.sh"

cd "$SCRIPT_DIR"
echo ""
echo "========================================"
echo " NeckQuest server unit tests"
echo "========================================"
echo ""
pytest -v "$@"
