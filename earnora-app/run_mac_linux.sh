#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3.11 or newer is required. Install it from https://www.python.org/downloads/macos/ and run this launcher again."
  exit 1
fi
if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)'; then
  echo "Your Python version is too old. EARNORA requires Python 3.11 or newer. Install it from https://www.python.org/downloads/macos/"
  exit 1
fi

if [ ! -d .venv ]; then python3 -m venv .venv; fi
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
if [ ! -f .env ]; then cp .env.example .env; fi
mkdir -p data
echo
echo "EARNORA is starting at http://127.0.0.1:8000"
echo "Keep this Terminal window open while using EARNORA. Press Control+C to stop the server."
echo
python -m uvicorn earnora.main:app --host 127.0.0.1 --port 8000 --env-file .env
