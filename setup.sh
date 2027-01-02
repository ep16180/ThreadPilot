#!/usr/bin/env bash
# One-time setup: venv + dependencies + config scaffold.
set -euo pipefail
umask 077
cd "$(dirname "$0")"
PYTHON="${PYTHON:-python3}"

command -v "$PYTHON" >/dev/null 2>&1 || { echo "error: $PYTHON not found"; exit 1; }

"$PYTHON" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' || {
  echo "error: Python 3.11+ is required by the locked dependencies"
  exit 1
}
"$PYTHON" -m venv .venv
.venv/bin/python -m pip install -q -r requirements.lock

if [ "${SKIP_BROWSER:-0}" != "1" ]; then
  echo "==> Installing Chromium for /browse (set SKIP_BROWSER=1 to skip)"
  .venv/bin/playwright install chromium
fi

if [ ! -f config.json ]; then
  cp config.example.json config.json
  echo "==> Created config.json — EDIT allowed_senders before running!"
fi
if [ -L config.json ]; then
  echo "error: refusing to use a symlink as config.json" >&2
  exit 1
fi
chmod 600 config.json
for file in credentials.json token.json approval_settings.json; do
  if [ -L "$file" ]; then
    echo "error: refusing to use a symlink as $file" >&2
    exit 1
  fi
  if [ -e "$file" ]; then chmod 600 "$file"; fi
done
if [ -L agent.log ]; then
  echo "error: refusing to use a symlink as agent.log" >&2
  exit 1
fi
if [ -e agent.log ]; then chmod 600 agent.log; fi
for dir in attachments approvals; do
  if [ -L "$dir" ]; then
    echo "error: refusing to use a symlink as $dir" >&2
    exit 1
  fi
  if [ -d "$dir" ]; then
    chmod 700 "$dir"
    find "$dir" -type f -exec chmod 600 {} +
  elif [ -e "$dir" ]; then
    chmod 700 "$dir"
  fi
done
if [ ! -f credentials.json ]; then
  echo "==> NOTE: credentials.json missing. Download the OAuth client (Desktop app)"
  echo "    from Google Cloud Console and save it in this directory (README step 1)."
fi
AGENT="${AGENT:-qwen}"
if [ "$AGENT" = "opencode" ]; then
  if ! command -v opencode >/dev/null 2>&1; then
    echo "==> WARNING: 'opencode' not found on PATH. Install OpenCode and sign in first."
  fi
else
  if ! command -v qwen >/dev/null 2>&1; then
    echo "==> WARNING: 'qwen' not found on PATH. Install Qwen Code and sign in first."
  fi
fi

echo
echo "Setup complete. Next steps:"
echo "  1. Edit config.json (allowed_senders is required)"
echo "  2. Put credentials.json in this directory"
echo "  3. .venv/bin/python core/auth.py # browser sign-in as the DAEMON mailbox"
echo "  4. .venv/bin/python loop.py --once"