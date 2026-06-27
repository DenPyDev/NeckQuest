#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# Shared Python virtualenv bootstrap for EVERY NeckQuest shell script.
#
# Source this file (don't execute it). It activates ONE environment for the
# whole repo and installs the single consolidated requirements.txt:
#
#   • venv-docker   when running inside the Docker sandbox
#   • venv-host     when running on the host machine
#
# Both live at the repo root, so flash.sh, the server, and both test runners
# all share the same interpreter and dependency set.
#
#   source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/../scripts/venv.sh"
# ─────────────────────────────────────────────────────────────────────────────

# Repo root = parent of the scripts/ directory this file lives in.
NQ_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

# Pick the env by detecting Docker (bind-mounted venvs are not portable between
# the container and the host, hence two separate ones).
if [ -f /.dockerenv ] || grep -qiE 'docker|lxc|kubepods' /proc/1/cgroup 2>/dev/null; then
    NQ_ENV="docker"
else
    NQ_ENV="host"
fi
NQ_VENV="$NQ_ROOT/venv-$NQ_ENV"

echo "[venv] $NQ_ENV → $NQ_VENV"

if [ ! -f "$NQ_VENV/bin/activate" ]; then
    echo "[venv] creating $NQ_VENV ..."
    python3 -m venv "$NQ_VENV"
fi

# shellcheck disable=SC1091
source "$NQ_VENV/bin/activate"

# Idempotent: pip is a no-op when everything is already satisfied.
pip install --quiet --upgrade pip
pip install --quiet -r "$NQ_ROOT/requirements.txt"
