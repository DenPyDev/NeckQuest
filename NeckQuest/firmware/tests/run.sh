#!/usr/bin/env bash
# Run NeckQuest ESP32 integration tests against a live device.
# Uses the shared repo venv (venv-docker / venv-host); see scripts/venv.sh.
#
# Usage:
#   ./run.sh                          # device at 192.168.1.8 (default, MAC reservation)
#   NECKQUEST_IP=192.168.1.5 ./run.sh # custom IP
#
# The ESP32 must already be powered on and connected to WiFi before running.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../../scripts/venv.sh
source "$SCRIPT_DIR/../../scripts/venv.sh"

cd "$SCRIPT_DIR"
echo ""
echo "========================================"
echo " NeckQuest ESP32-S3 Integration Tests"
echo " Target: ${NECKQUEST_IP:-192.168.1.8}"
echo "========================================"
echo ""
pytest test_esp32.py -v "$@"
