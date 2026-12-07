#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PYTHON="${PYTHON:-python3}"
if command -v uv >/dev/null 2>&1; then
  echo "Setting up .venv with uv..."
  uv venv --python 3.12 .venv
  uv pip install --python .venv/bin/python -r requirements.txt
  if [ -d "../unbrowse-core/unbrowse-sdk/python" ]; then
    uv pip install --python .venv/bin/python -e ../unbrowse-core/unbrowse-sdk/python
  else
    uv pip install --python .venv/bin/python "unbrowse @ git+https://github.com/unbrowse-ai/unbrowse-core.git#subdirectory=unbrowse-sdk/python" || \
      echo "Note: Could not install optional unbrowse Python SDK from GitHub; JobHunt will still run with fallback browser."
  fi
else
  echo "Setting up .venv with $PYTHON..."
  "$PYTHON" -m venv .venv
  .venv/bin/python -m pip install --upgrade pip
  .venv/bin/python -m pip install -r requirements.txt
  if [ -d "../unbrowse-core/unbrowse-sdk/python" ]; then
    .venv/bin/python -m pip install -e ../unbrowse-core/unbrowse-sdk/python
  else
    .venv/bin/python -m pip install "unbrowse @ git+https://github.com/unbrowse-ai/unbrowse-core.git#subdirectory=unbrowse-sdk/python" || \
      echo "Note: Could not install optional unbrowse Python SDK from GitHub; JobHunt will still run with fallback browser."
  fi
fi

echo "Installing headless Chromium for PDF rendering & fallback browser..."
.venv/bin/playwright install chromium
echo "Done. Start JobHunt with ./run.sh (start the Unbrowse app first for routes & password manager vault)."
