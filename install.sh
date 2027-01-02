#!/usr/bin/env bash
# Email Agent one-command installer with a small interactive TUI.
# Usage: bash install.sh
# Environment overrides: EMAIL_AGENT_DIR, EMAIL_AGENT_VERSION, EMAIL_AGENT_SHA256,
# ALLOWED_SENDERS, FROM_ADDRESS, PYTHON, SKIP_BROWSER, SKIP_AUTH, SKIP_SERVICE,
# NONINTERACTIVE, FORCE_TUI.
set -euo pipefail
umask 077

VERSION="${EMAIL_AGENT_VERSION:-v1.12.3}"
EXPECTED_SHA256="${EMAIL_AGENT_SHA256:-}"
REPO_URL="https://github.com/ep16180/ThreadPilot"
INSTALL_DIR="${EMAIL_AGENT_DIR:-$HOME/local-ai/email-to-computer}"
PYTHON="${PYTHON:-python3}"
SKIP_BROWSER="${SKIP_BROWSER:-0}"
SKIP_AUTH="${SKIP_AUTH:-0}"
SKIP_SERVICE="${SKIP_SERVICE:-0}"
NONINTERACTIVE="${NONINTERACTIVE:-0}"

log() { printf '%s\n' "$*"; }
die() { printf 'error: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }
AGENT="${AGENT:-}"
if [ -z "$AGENT" ] && [ -f "$INSTALL_DIR/config.json" ]; then
  AGENT="$($PYTHON -c 'import json,sys; print(json.load(open(sys.argv[1])).get("agent", "qwen"))' "$INSTALL_DIR/config.json" 2>/dev/null || true)"
fi
AGENT="${AGENT:-qwen}"
case "$AGENT" in
  opencode|qwen) ;;
  *) die "AGENT must be opencode or qwen" ;;
esac
AGENT_BIN="$AGENT"
clear_screen() {
  if [ "${TERM:-}" != "dumb" ]; then
    printf '\033[2J\033[H'
  fi
}
use_tui() {
  [ "$NONINTERACTIVE" != "1" ] || return 1
  [ "${FORCE_TUI:-0}" = "1" ] && return 0
  [ -t 1 ] || return 1
  [ -t 0 ] || [ -r /dev/tty ]
}

SPINNER_PID=""
spinner_start() {
  use_tui || return 0
  [ -z "$SPINNER_PID" ] || return 0
  local message="$1"
  (
    set +e
    frames=( '|' '/' '-' '\' )
    i=0
    while :; do
      printf '\r%s %s' "${frames[$i]}" "$message"
      sleep 0.12
      i=$(( (i + 1) % 4 ))
    done
  ) &
  SPINNER_PID=$!
}
spinner_stop() {
  if [ -n "${SPINNER_PID:-}" ]; then
    kill "$SPINNER_PID" 2>/dev/null || true
    wait "$SPINNER_PID" 2>/dev/null || true
    SPINNER_PID=""
    if [ "${TERM:-}" != "dumb" ]; then
      printf '\r\033[K'
    else
      printf '\r\n'
    fi
  fi
}

tty_read() {
  local prompt="$1" var="$2"
  if [ -t 0 ] || [ "${FORCE_TUI:-0}" = "1" ]; then
    read -r -p "$prompt" "$var"
  else
    [ -r /dev/tty ] || die "Interactive input requires a terminal; use NONINTERACTIVE=1"
    read -r -p "$prompt" "$var" < /dev/tty
  fi
}

python_ok() {
  have "$PYTHON" && "$PYTHON" -c 'import sys; raise SystemExit(sys.version_info < (3, 11))' >/dev/null 2>&1
}

download() {
  if have curl; then
    # curl's built-in progress bar is portable and shows transfer progress.
    curl -fSL --retry 3 --progress-bar "$1" -o "$2"
  elif have wget; then
    wget --progress=bar -O "$2" "$1"
  else
    die "curl or wget is required to download the release"
  fi
}

download_quiet() {
  if have curl; then
    curl -fsSL "$1" -o "$2"
  elif have wget; then
    wget -q -O "$2" "$1"
  else
    die "curl or wget is required to download the release"
  fi
}

sha256() {
  if have shasum; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif have sha256sum; then
    sha256sum "$1" | awk '{print $1}'
  else
    die "shasum or sha256sum is required to verify the release"
  fi
}

ensure_python() {
  if have "$PYTHON"; then
    python_ok || die "$PYTHON is older than 3.11; install Python 3.11+ and rerun"
    return
  fi
  case "$(uname -s)" in
    Darwin)
      have brew || die "$PYTHON is required. Install Python 3 or Homebrew."
      brew install python
      ;;
    Linux)
      if have apt-get; then
        SUDO=""
        have sudo && SUDO="sudo"
        $SUDO apt-get update
        $SUDO apt-get install -y python3 python3-venv python3-pip
      elif have dnf; then
        SUDO=""
        have sudo && SUDO="sudo"
        $SUDO dnf install -y python3 python3-pip
      elif have yum; then
        SUDO=""
        have sudo && SUDO="sudo"
        $SUDO yum install -y python3 python3-pip
      else
        die "$PYTHON is required and no supported package manager was found"
      fi
      ;;
    *) die "Unsupported operating system: $(uname -s)" ;;
  esac
  python_ok || die "$PYTHON 3.11+ installation failed"
}

MISSING=()
RESULTS=()
dep() {
  local label="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    RESULTS+=("✓ $label")
  else
    RESULTS+=("✗ $label")
    MISSING+=("$label")
  fi
}
dep_optional() {
  local label="$1"
  shift
  if "$@" >/dev/null 2>&1; then
    RESULTS+=("✓ $label")
  else
    RESULTS+=("✗ $label (optional)")
  fi
}
print_results() {
  local result
  for result in "${RESULTS[@]}"; do
    log "  $result"
  done
}

check_dependencies() {
  RESULTS=()
  MISSING=()
  if use_tui; then
    clear_screen
    log "Email Agent installer — pre-install dependency check"
    log "=================================================="
    spinner_start "Checking dependencies..."
  else
    log "==> Pre-install dependency check"
  fi
  dep "curl or wget" bash -c 'command -v curl >/dev/null || command -v wget >/dev/null'
  dep "SHA-256 checksum tool" bash -c 'command -v shasum >/dev/null || command -v sha256sum >/dev/null'
  dep "Python 3.11+ ($PYTHON)" python_ok
  dep "tar" bash -c 'command -v tar >/dev/null'
  dep "awk" bash -c 'command -v awk >/dev/null'
  dep "mktemp" bash -c 'command -v mktemp >/dev/null'
  dep "uname" bash -c 'command -v uname >/dev/null'
  dep "tr" bash -c 'command -v tr >/dev/null'
  dep "sleep" bash -c 'command -v sleep >/dev/null'
  if [ "$AGENT_BIN" = "opencode" ]; then
    dep "OpenCode CLI" bash -c 'command -v opencode >/dev/null && opencode --version >/dev/null 2>&1'
    dep "OpenCode auth store" bash -c 'command -v opencode >/dev/null && opencode auth list >/dev/null 2>&1'
  else
    dep "Agent CLI ($AGENT_BIN)" bash -c 'command -v "$1" >/dev/null && "$1" --version >/dev/null 2>&1' _ "$AGENT_BIN"
    dep_optional "OpenCode CLI (optional)" bash -c 'command -v opencode >/dev/null && opencode --version >/dev/null 2>&1'
    dep_optional "OpenCode auth store (optional)" bash -c 'command -v opencode >/dev/null && opencode auth list >/dev/null 2>&1'
  fi
  if use_tui; then
    spinner_stop
  fi
  print_results
  if ! have curl && ! have wget; then
    die "curl or wget is required; install one and rerun the installer"
  fi
  if ! have shasum && ! have sha256sum; then
    die "shasum or sha256sum is required to verify the release"
  fi
  local cmd
  for cmd in tar awk mktemp uname tr sleep; do
    have "$cmd" || die "Required command not found: $cmd"
  done
  have "$AGENT_BIN" || die "Agent CLI $AGENT_BIN is required; install and authenticate it before rerunning"
  "$AGENT_BIN" --version >/dev/null 2>&1 || die "Agent CLI $AGENT_BIN failed its --version check"
  if [ "$AGENT_BIN" = "opencode" ]; then
    opencode auth list >/dev/null 2>&1 || die "OpenCode authentication check failed; run opencode auth login"
  fi
  log "  Agent CLI authentication is a required pre-install step (see README)."
  if [ "${#MISSING[@]}" -gt 0 ]; then
    log "  Missing: ${MISSING[*]}"
  else
    log "  All required dependencies are present."
  fi
}

select_features() {
  use_tui || return 0
  clear_screen
  log "Email Agent installer"
  log "====================="
  log "Core features included: AI agent, terminal mode, approvals, budgets,"
  log "sessions, rich email, and the admin panel."
  log "Agent and terminal start disabled until sandbox_command is configured."
  log "Choose optional components to install (comma-separated numbers):"
  log "  1) Core app + Python dependencies (required)"
  log "  2) Browser capture (/browse) — Chromium"
  log "  3) Daemon service — launchd/systemd"
  log "  4) Google OAuth sign-in"
  local default="1"
  [ "$SKIP_BROWSER" = "1" ] || default="$default,2"
  [ "$SKIP_SERVICE" = "1" ] || default="$default,3"
  [ "$SKIP_AUTH" = "1" ] || default="$default,4"
  local choice
  tty_read "Components [$default]: " choice
  choice="${choice:-$default}"
  SKIP_BROWSER=1
  SKIP_SERVICE=1
  SKIP_AUTH=1
  local item
  IFS=',' read -ra items <<< "$choice"
  for item in "${items[@]}"; do
    item="$(printf '%s' "$item" | tr -d '[:space:]')"
    case "$item" in
      1) ;;
      2) SKIP_BROWSER=0 ;;
      3) SKIP_SERVICE=0 ;;
      4) SKIP_AUTH=0 ;;
      *) die "Invalid component selection: $item" ;;
    esac
  done
}

trap 'spinner_stop' EXIT
check_dependencies
select_features
spinner_start "Preparing Python..."
ensure_python
spinner_stop

TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/email-agent-install.XXXXXX")"
trap 'spinner_stop; rm -rf "$TMP_DIR"' EXIT
ARCHIVE="$TMP_DIR/email-agent.tar.gz"
log "==> Downloading $REPO_URL archive $VERSION"
download "$REPO_URL/archive/refs/tags/$VERSION.tar.gz" "$ARCHIVE"
if [ -z "$EXPECTED_SHA256" ]; then
  CHECKSUM_FILE="$TMP_DIR/SHA256SUMS"
  download_quiet "$REPO_URL/releases/download/$VERSION/SHA256SUMS" "$CHECKSUM_FILE"
  EXPECTED_SHA256="$(awk 'NR==1 {print $1}' "$CHECKSUM_FILE")"
fi
[ -n "$EXPECTED_SHA256" ] || die "Could not read the expected SHA-256"
[[ "$EXPECTED_SHA256" =~ ^[0-9a-fA-F]{64}$ ]] || die "Expected SHA-256 is not a valid 64-character hex digest"
ACTUAL_SHA256="$(sha256 "$ARCHIVE")"
[ "$ACTUAL_SHA256" = "$EXPECTED_SHA256" ] || die "Checksum mismatch: expected $EXPECTED_SHA256, got $ACTUAL_SHA256"
log "==> Checksum verified"

mkdir "$TMP_DIR/src"
tar -xzf "$ARCHIVE" -C "$TMP_DIR/src" --strip-components=1
[ -f "$TMP_DIR/src/loop.py" ] || die "Downloaded archive does not contain loop.py"
ARCHIVE_VERSION="$(cat "$TMP_DIR/src/VERSION")"
[ "$ARCHIVE_VERSION" = "${VERSION#v}" ] || die "Archive VERSION $ARCHIVE_VERSION does not match $VERSION"

if [ -f "$INSTALL_DIR/loop.py" ]; then
  EXISTING_VERSION="$(cat "$INSTALL_DIR/VERSION" 2>/dev/null || true)"
  [ "$EXISTING_VERSION" = "$ARCHIVE_VERSION" ] || die "Existing install has version $EXISTING_VERSION; expected $ARCHIVE_VERSION"
  log "==> Using existing installation at $INSTALL_DIR"
else
  [ ! -e "$INSTALL_DIR" ] || die "$INSTALL_DIR exists but is not an Email Agent installation"
  mkdir -p "$(dirname "$INSTALL_DIR")"
  mv "$TMP_DIR/src" "$INSTALL_DIR"
  log "==> Installed files at $INSTALL_DIR"
fi

cd "$INSTALL_DIR"
if [ ! -x .venv/bin/python ]; then
  log "==> Creating Python virtual environment"
  "$PYTHON" -m venv .venv
fi
[ -f requirements.lock ] || die "Downloaded installation is missing requirements.lock"
log "==> Installing locked Python dependencies"
spinner_start "Installing locked Python dependencies..."
.venv/bin/python -m pip install -q -r requirements.lock
spinner_stop
if [ "$SKIP_BROWSER" != "1" ]; then
  log "==> Installing Chromium for /browse (set SKIP_BROWSER=1 to skip)"
  .venv/bin/playwright install chromium
fi

if [ ! -f config.json ]; then
  cp config.example.json config.json
  chmod 600 config.json
  if [ -z "${ALLOWED_SENDERS:-}" ]; then
    [ "$NONINTERACTIVE" != "1" ] || die "Set ALLOWED_SENDERS for a noninteractive install"
    tty_read "Allowed sender email (required): " ALLOWED_SENDERS
  fi
  if [ -z "${FROM_ADDRESS:-}" ] && [ "$NONINTERACTIVE" != "1" ]; then
    tty_read "Daemon Gmail address (optional): " FROM_ADDRESS
  fi
  ALLOWED_SENDERS="$ALLOWED_SENDERS" FROM_ADDRESS="${FROM_ADDRESS:-}" .venv/bin/python - <<'PY'
import json
import os
import secrets
from core.fsutil import write_private
path = "config.json"
with open(path) as f:
    cfg = json.load(f)
senders = [s.strip() for s in os.environ.get("ALLOWED_SENDERS", "").split(",") if s.strip()]
if not senders or any("@" not in s for s in senders):
    raise SystemExit("Allowed sender email is required")
cfg["allowed_senders"] = senders
cfg["from_address"] = os.environ.get("FROM_ADDRESS") or None
cfg["auth_mode"] = "thread"
if not cfg.get("command_token"):
    cfg["command_token"] = secrets.token_urlsafe(32)
cfg["agent_enabled"] = False
cfg["terminal_enabled"] = False
cfg["opencode_auto_approve"] = False
write_private(path, json.dumps(cfg, indent=2) + "\n")
PY
fi
if [ -L config.json ]; then
  die "refusing to use a symlink as config.json"
fi
chmod 600 config.json
for file in credentials.json token.json approval_settings.json; do
  if [ -L "$file" ]; then
    die "refusing to use a symlink as $file"
  fi
  if [ -e "$file" ]; then chmod 600 "$file"; fi
done
if [ -L agent.log ]; then
  die "refusing to use a symlink as agent.log"
fi
if [ -e agent.log ]; then chmod 600 agent.log; fi
for dir in attachments approvals; do
  if [ -L "$dir" ]; then
    die "refusing to use a symlink as $dir"
  fi
  if [ -d "$dir" ]; then
    chmod 700 "$dir"
    find "$dir" -type f -exec chmod 600 {} +
  elif [ -e "$dir" ]; then
    chmod 700 "$dir"
  fi
done

if [ ! -f credentials.json ] && [ ! -f token.json ]; then
  log "==> Google Cloud setup required"
  log "  1. Enable the Gmail API in Google Cloud Console."
  log "  2. Create OAuth credentials for a Desktop app and save them as:"
  log "     $INSTALL_DIR/credentials.json"
  if [ "$SKIP_AUTH" = "1" ]; then
    log "==> Skipping OAuth (SKIP_AUTH=1)"
  elif [ "$NONINTERACTIVE" = "1" ]; then
    die "credentials.json is required for a noninteractive install"
  else
    tty_read "Press Enter after saving credentials.json: " _
    [ -f credentials.json ] || die "credentials.json was not created"
  fi
fi

if [ ! -f token.json ] && [ "$SKIP_AUTH" != "1" ]; then
  if [ "$NONINTERACTIVE" = "1" ]; then
    die "token.json is required for a noninteractive install; run core/auth.py interactively first or set SKIP_AUTH=1"
  fi
  log "==> Signing in to the daemon Gmail mailbox"
  .venv/bin/python core/auth.py
fi

.venv/bin/python -c 'from core import config; assert config.ALLOWED_SENDERS, "allowed_senders is empty"; errors = config.execution_security_errors(); assert not errors, "; ".join(errors); print("==> Config valid; auth_mode=" + config.AUTH_MODE)'

if [ "$SKIP_SERVICE" = "1" ]; then
  log "==> Skipping service installation (SKIP_SERVICE=1)"
elif [ ! -f token.json ]; then
  log "==> Service not started. After Google OAuth, run:"
  log "    $INSTALL_DIR/services/install-service.sh install"
else
  "$INSTALL_DIR/services/install-service.sh" install
fi

log "==> Installation ready at $INSTALL_DIR"
log "==> Logs: $INSTALL_DIR/agent.log"
