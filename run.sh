#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x ".venv/bin/python" ]; then
  echo "JobHunt is not set up yet. Run ./setup.sh first." >&2
  exit 1
fi

export JOBHUNT_NO_UPDATE="${JOBHUNT_NO_UPDATE:-1}"
exec .venv/bin/python -m jobhunt "$@"
