"""Shared configuration, runtime paths, and constants.

Everything generic that modules need: where state lives on disk, what the
daemon is allowed to do, and the security gate (ALLOWED_SENDERS). No Gmail
API knowledge and no agent knowledge live here.
"""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from . import agent_settings, budgets, command_tokens, permissions

ROOT = Path(__file__).resolve().parents[1]
CONFIG_FILE = ROOT / "config.json"
SESSIONS_FILE = ROOT / "sessions.json"
PENDING_FILE = ROOT / "send_pending.json"
AUTHORIZATIONS_FILE = ROOT / "authorizations.json"
ATTACHMENT_DIR = ROOT / "attachments"
APPROVALS_DIR = ROOT / "approvals"
PROCESSED_LABEL = "QwenProcessed"
FAILED_LABEL = "QwenSendFailed"
# Gmail-native UI: the daemon owns this label hierarchy so the Gmail sidebar
# acts as the agent's "session list" / status board. Slash-named labels render
# as a nested hierarchy in Gmail (both UI and API).
SESSION_LABEL = "Agent"
STATUS_LABELS = {"active": "Agent/Active", "waiting": "Agent/Waiting",
                 "done": "Agent/Done", "error": "Agent/Error"}
# Gmail API label colors (validated against the palette; ensure_labels falls
# back to uncolored if the API rejects one)
LABEL_COLORS = {"Agent": "#0b804b", "Agent/Active": "#eaa041",
                "Agent/Waiting": "#cc3a21", "Agent/Error": "#cc3a21"}

DEFAULTS = {
    "allowed_senders": [],       # required: addresses allowed to command the agent
    "from_address": None,        # optional; Gmail fills the authenticated sender if unset
    "poll_seconds": 10,
    "agent": "qwen",             # qwen | opencode — which CLI backend runs the agent
    "agent_enabled": False,      # enable only with strong auth and sandbox_command
    "terminal_enabled": False,   # enable only with strong auth and sandbox_command
    "agent_cwd": "~/email-agent-workspace",
    "permission_mode": "bypass_permissions",
    "qwen_bin": "qwen",
    "qwen_timeout": 900,
    "opencode_bin": "opencode",
    "opencode_agent": None,      # optional OpenCode agent id; null uses OpenCode's default
    "opencode_model": None,      # optional provider/model override (e.g. anthropic/claude-sonnet-4-5)
    "opencode_args": [],         # extra CLI args appended to every opencode run
    "opencode_timeout": None,    # agent-run timeout; defaults to qwen_timeout
    "opencode_auto_approve": False,  # email runs never pass --auto
    "sandbox_command": [],       # custom isolation wrapper (legacy/advanced)
    # Global permission policy. Channel overrides are optional and inherit
    # this value when null. Only the local CLI/admin panel may change these.
    "permission_level": "custom",
    "agent_permission_level": None,
    "terminal_permission_level": None,
    "seatbelt_profile": "",
    "vm_command": [],
    "thread_permission_approval": False,
    "terminal_timeout": 120,     # seconds a /terminal-mode command may run;
                                 # afterwards the whole process group is killed
    "max_cost_per_run": None,     # optional global hard cap per agent run
    "max_tokens_per_run": None,   # optional total input+output token cap
    "max_tool_calls_per_run": None,  # optional tool-call cap per agent run
    "max_messages_per_pass": 20,
    "max_send_attempts": 3,      # reply-send tries before the message is labeled failed
    "model": None,               # optional qwen -m override
    "qwen_args": [],             # extra CLI args appended to every qwen call
    "log_file": None,            # optional additional log destination
    "progress_updates": "off",   # off | tools | all | live — tools/all batch events
                                 # into TUI-style digest emails; live sends one
                                 # plain email per event (legacy behavior)
    "progress_batch_events": 5,  # digest flush threshold: buffered event count
    "progress_flush_seconds": 25,  # digest flush threshold: elapsed seconds
    "ui_labels": True,           # maintain the Agent label hierarchy in Gmail
    "ui_daemon_address": None,   # address the "New task" button composes to;
                                 # defaults to from_address
    "update_check": True,        # check the GitHub releases feed for new versions
    "update_check_hours": 24,    # throttle between release checks
    "update_repo": "ep16180/ThreadPilot",  # repo whose releases are watched
    "auto_update": False,        # apply only update_commit between poll passes
    "update_commit": "",         # full 40/64-character commit hash; required for updates
    "signature_suffix": [],      # trailing sign-off lines (e.g. ["Sincerely,", "Your Name"])
                                 # stripped from the request when a /command line
                                 # chains it; regular messages are untouched.
                                 # Case-insensitive, *emphasis* markers ignored.
                                 # Keep personal suffixes in config.json (gitignored),
                                 # never in committed code.
    "agent_approval_mode": "off",  # off | confirm | strict — gate approval_tools on an
                                   # email reply (qwen backend only; "confirm" is an
                                   # alias of "strict")
    "approval_mode": "off",      # DEPRECATED legacy alias of agent_approval_mode
    "terminal_approval_mode": "off",  # off | strict — every /terminal command needs an
                                      # email YES before it runs (fail-closed on
                                      # timeout; "confirm" is an alias of "strict")
    "terminal_approval_timeout": 600,  # seconds a terminal command waits for approval
    "approval_tools": ["Bash", "Write", "Edit"],
    "approval_timeout": 600,     # seconds a tool call waits for an approval reply
    "auth_mode": "off",          # off | shared | thread | strict
    "command_token": None,       # shared mode secret; thread mode legacy enrollment key
    "command_tokens": [],        # per-sender hashed 256-bit enrollment credentials
    "command_auth_ttl_seconds": 30 * 24 * 3600,
    "email_images": True,        # attach agent-referenced images (```email-image
                                 # fences in the answer) to summary replies as
                                 # inline CID attachments; kill switch
    "email_remote_images": False, # allow HTTP(S) img src in agent HTML; CID only by default
    "preview_root": "",          # directory the admin panel's /preview endpoint
                                 # serves (default: agent_cwd — the agent workspace)
    "panel_url": "",             # optional URL (http/https) linked from summary
                                 # email footers as the panel's "live view"
    "browser_enabled": False,     # opt-in /browse network capture
    "browser_allow_local": False, # allow explicitly allowed local applications
    "browser_allowed_hosts": [],  # additional hosts allowed for local/cross-origin use
    "browser_timeout_seconds": 30,
    "browser_full_page": False,
    "browser_artifact_dir": "",   # default: <agent_cwd>/.browser
    "browser_max_screenshot_bytes": 3 * 1024 * 1024,
}


def load_config(path=None):
    """Load config.json (or `path`). Validates security-relevant values and
    raises SystemExit with a clear message on invalid ones."""
    cfg = dict(DEFAULTS)
    config_path = Path(path) if path else CONFIG_FILE
    if config_path.exists():
        try:
            user_cfg = json.loads(config_path.read_text())
        except json.JSONDecodeError as exc:
            raise SystemExit(f"config.json is not valid JSON: {exc}")
        for key in user_cfg:
            if key.startswith("_") or key in DEFAULTS:
                cfg[key] = user_cfg[key]
            else:
                print(f"warning: ignoring unknown config key {key!r}", file=sys.stderr)
        # legacy alias: approval_mode -> agent_approval_mode
        if "approval_mode" in user_cfg:
            if "agent_approval_mode" not in user_cfg:
                cfg["agent_approval_mode"] = user_cfg["approval_mode"]
            print("warning: 'approval_mode' is deprecated; use "
                  "'agent_approval_mode'", file=sys.stderr)
    else:
        print("warning: no config.json found; using defaults "
              "(allowed_senders is empty — the agent will refuse to run)", file=sys.stderr)
    for key in ("agent_approval_mode", "terminal_approval_mode"):
        value = str(cfg[key]).lower()
        if value not in ("off", "confirm", "strict"):
            raise SystemExit(f"config.json: {key} must be one of "
                             f"off/confirm/strict, got {value!r}")
        cfg[key] = value
    timeout = cfg.get("terminal_approval_timeout")
    try:
        cfg["terminal_approval_timeout"] = (int(timeout)
                                            if timeout is not None else 600)
    except (TypeError, ValueError):
        raise SystemExit("config.json: terminal_approval_timeout must be a "
                         "number of seconds")
    if cfg["terminal_approval_timeout"] <= 0:
        raise SystemExit("config.json: terminal_approval_timeout must be a "
                         "positive number of seconds")
    for key, name in (("max_cost_per_run", "cost"),
                      ("max_tokens_per_run", "tokens"),
                      ("max_tool_calls_per_run", "tools")):
        try:
            cfg[key] = budgets.normalize_limit(name, cfg.get(key))
        except ValueError as exc:
            raise SystemExit(f"config.json: {key}: {exc}")
    if cfg.get("command_token") and len(str(cfg["command_token"]).strip()) < 8:
        raise SystemExit("config.json: command_token must be at least 8 characters")
    auth_mode = str(cfg.get("auth_mode") or "off").strip().lower()
    if auth_mode not in ("off", "shared", "thread", "strict"):
        raise SystemExit("config.json: auth_mode must be off, shared, thread, or strict")
    cfg["auth_mode"] = auth_mode
    sandbox = cfg.get("sandbox_command") or []
    if (not isinstance(sandbox, list)
            or any(not isinstance(part, str) or not part.strip() for part in sandbox)):
        raise SystemExit("config.json: sandbox_command must be a list of non-empty strings")
    cfg["sandbox_command"] = sandbox
    try:
        cfg["permission_level"] = permissions.normalize_level(
            cfg.get("permission_level") or "custom")
        for key in ("agent_permission_level", "terminal_permission_level"):
            cfg[key] = permissions.normalize_optional_level(cfg.get(key))
    except ValueError as exc:
        raise SystemExit(f"config.json: {exc}")
    try:
        cfg["opencode_agent"] = agent_settings.normalize_agent(
            cfg.get("opencode_agent"))
        cfg["opencode_model"] = agent_settings.normalize_model(
            cfg.get("opencode_model"))
    except ValueError as exc:
        raise SystemExit(f"config.json: {exc}")
    profile = cfg.get("seatbelt_profile") or ""
    if not isinstance(profile, str):
        raise SystemExit("config.json: seatbelt_profile must be a path string")
    cfg["seatbelt_profile"] = profile.strip()
    vm_command = cfg.get("vm_command") or []
    if (not isinstance(vm_command, (list, tuple))
            or any(not isinstance(part, str) or not part.strip()
                   for part in vm_command)):
        raise SystemExit("config.json: vm_command must be a list of non-empty strings")
    cfg["vm_command"] = list(vm_command)
    cfg["thread_permission_approval"] = _as_bool(
        cfg.get("thread_permission_approval", False))
    if auth_mode == "shared" and not str(cfg.get("command_token") or "").strip():
        raise SystemExit("config.json: auth_mode=shared requires command_token")
    try:
        ttl = int(cfg["command_auth_ttl_seconds"])
    except (TypeError, ValueError, OverflowError):
        raise SystemExit("config.json: command_auth_ttl_seconds must be a number")
    if not 3600 <= ttl <= 365 * 24 * 3600:
        raise SystemExit(
            "config.json: command_auth_ttl_seconds must be between 1 hour and 365 days")
    cfg["command_auth_ttl_seconds"] = ttl
    if auth_mode in ("thread", "strict"):
        try:
            records = command_tokens.load_records(
                cfg, include_legacy=(auth_mode == "thread"))
        except ValueError as exc:
            raise SystemExit(f"config.json: {exc}")
        if not records:
            raise SystemExit(
                "config.json: auth_mode=thread/strict requires at least one "
                "command_tokens credential (or a legacy command_token in thread mode)")
    if auth_mode == "strict":
        if cfg.get("terminal_approval_mode") != "strict":
            raise SystemExit(
                "config.json: auth_mode=strict requires terminal_approval_mode=strict")
        if (str(cfg.get("agent") or "").lower() == "qwen"
                and cfg.get("agent_approval_mode") != "strict"):
            raise SystemExit(
                "config.json: auth_mode=strict requires agent_approval_mode=strict for qwen")
    # panel_url lands in email footers as an <a href> — only http(s) ever
    # passes (a javascript: URL there would be a stored-XSS vector in every
    # recipient's mail)
    panel_url = str(cfg.get("panel_url") or "").strip()
    if panel_url and not panel_url.lower().startswith(("http://", "https://")):
        raise SystemExit("config.json: panel_url must start with http:// or "
                         "https:// (or be empty)")
    if len(panel_url) > 500:
        raise SystemExit("config.json: panel_url is too long (max 500 characters)")
    cfg["panel_url"] = panel_url
    for key in ("browser_enabled", "browser_allow_local", "browser_full_page"):
        cfg[key] = _as_bool(cfg[key])
    try:
        cfg["browser_timeout_seconds"] = int(cfg["browser_timeout_seconds"])
    except (TypeError, ValueError, OverflowError):
        raise SystemExit("config.json: browser_timeout_seconds must be a number")
    if not 5 <= cfg["browser_timeout_seconds"] <= 300:
        raise SystemExit("config.json: browser_timeout_seconds must be between 5 and 300")
    try:
        cfg["browser_max_screenshot_bytes"] = int(cfg["browser_max_screenshot_bytes"])
    except (TypeError, ValueError, OverflowError):
        raise SystemExit("config.json: browser_max_screenshot_bytes must be a number")
    if not 1024 <= cfg["browser_max_screenshot_bytes"] <= 3 * 1024 * 1024:
        raise SystemExit("config.json: browser_max_screenshot_bytes must be between 1 KiB and 3 MiB")
    hosts = cfg.get("browser_allowed_hosts") or []
    if not isinstance(hosts, list) or len(hosts) > 100:
        raise SystemExit("config.json: browser_allowed_hosts must be a list of at most 100 hosts")
    normalized_hosts = []
    for host in hosts:
        if not isinstance(host, str) or not host.strip() or len(host) > 253:
            raise SystemExit("config.json: browser_allowed_hosts contains an invalid host")
        normalized_hosts.append(host.strip().lower().rstrip("."))
    cfg["browser_allowed_hosts"] = normalized_hosts
    try:
        workspace = Path(str(cfg["agent_cwd"])).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        raise SystemExit("config.json: agent_cwd could not be resolved")
    artifact_value = cfg.get("browser_artifact_dir") or ""
    if not isinstance(artifact_value, str):
        raise SystemExit("config.json: browser_artifact_dir must be a path string")
    artifact = Path(artifact_value).expanduser() if artifact_value else workspace / ".browser"
    if not artifact.is_absolute():
        artifact = workspace / artifact
    try:
        artifact = artifact.resolve()
    except (OSError, RuntimeError, ValueError):
        raise SystemExit("config.json: browser_artifact_dir could not be resolved")
    if artifact == workspace or not artifact.is_relative_to(workspace):
        raise SystemExit(
            "config.json: browser_artifact_dir must be a dedicated subdirectory of agent_cwd")
    cfg["browser_artifact_dir"] = str(artifact)
    return cfg


def _as_bool(value):
    """Strict-ish boolean for config values: bool('false') is True in Python,
    so a config typo would silently enable a security-relevant flag."""
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("true", "1", "yes", "on"):
        return True
    if s in ("false", "0", "no", "off"):
        return False
    raise SystemExit(f"config.json: cannot interpret {value!r} as a boolean "
                     "(use true/false)")


CFG = load_config()
ALLOWED_SENDERS = {str(s).lower() for s in CFG["allowed_senders"] if "@" in str(s)}
FROM_ADDRESS = CFG.get("from_address")
AGENT = str(CFG["agent"]).lower()
AGENT_ENABLED = _as_bool(CFG["agent_enabled"])
TERMINAL_ENABLED = _as_bool(CFG["terminal_enabled"])
POLL_SECONDS = int(CFG["poll_seconds"])
AGENT_CWD = os.path.expanduser(str(CFG["agent_cwd"]))
PERMISSION_MODE = str(CFG["permission_mode"])
QWEN_TIMEOUT = int(CFG["qwen_timeout"])
MAX_MESSAGES_PER_PASS = int(CFG["max_messages_per_pass"])
MAX_SEND_ATTEMPTS = int(CFG["max_send_attempts"])
PROGRESS_UPDATES = str(CFG["progress_updates"]).lower()
AGENT_APPROVAL_MODE = CFG["agent_approval_mode"]
APPROVAL_MODE = AGENT_APPROVAL_MODE  # deprecated alias (legacy config name)
TERMINAL_APPROVAL_MODE = CFG["terminal_approval_mode"]
TERMINAL_APPROVAL_TIMEOUT = CFG["terminal_approval_timeout"]
APPROVAL_TOOLS = [str(t) for t in CFG["approval_tools"]]
APPROVAL_TIMEOUT = int(CFG["approval_timeout"])
OPENCODE_TIMEOUT = int(CFG["opencode_timeout"] or CFG["qwen_timeout"])
OPENCODE_AUTO_APPROVE = _as_bool(CFG["opencode_auto_approve"])
SANDBOX_COMMAND = tuple(CFG.get("sandbox_command") or [])
PERMISSION_LEVEL = CFG["permission_level"]
AGENT_PERMISSION_LEVEL = CFG["agent_permission_level"] or PERMISSION_LEVEL
TERMINAL_PERMISSION_LEVEL = CFG["terminal_permission_level"] or PERMISSION_LEVEL
SEATBELT_PROFILE = CFG["seatbelt_profile"]
VM_COMMAND = tuple(CFG["vm_command"])
THREAD_PERMISSION_APPROVAL = CFG["thread_permission_approval"]
TERMINAL_TIMEOUT = int(CFG.get("terminal_timeout") or 120)
MAX_COST_PER_RUN = CFG["max_cost_per_run"]
MAX_TOKENS_PER_RUN = CFG["max_tokens_per_run"]
MAX_TOOL_CALLS_PER_RUN = CFG["max_tool_calls_per_run"]
UI_LABELS = _as_bool(CFG["ui_labels"])
UI_DAEMON_ADDRESS = CFG.get("ui_daemon_address") or FROM_ADDRESS
PROGRESS_BATCH_EVENTS = int(CFG["progress_batch_events"])
PROGRESS_FLUSH_SECONDS = int(CFG["progress_flush_seconds"])
SIGNATURE_SUFFIX = [str(s) for s in (CFG.get("signature_suffix") or []) if str(s).strip()]
AUTH_MODE = CFG["auth_mode"]
COMMAND_TOKEN = str(CFG.get("command_token") or "").strip()
COMMAND_TOKEN_RECORDS = (
    command_tokens.load_records(CFG, include_legacy=(AUTH_MODE == "thread"))
    if AUTH_MODE in ("thread", "strict") else [])
COMMAND_AUTH_TTL_SECONDS = int(CFG["command_auth_ttl_seconds"])
UPDATE_CHECK = _as_bool(CFG["update_check"])
UPDATE_CHECK_HOURS = int(CFG["update_check_hours"])
UPDATE_REPO = str(CFG["update_repo"])
AUTO_UPDATE = _as_bool(CFG["auto_update"])
UPDATE_COMMIT = str(CFG.get("update_commit") or "").strip().lower()
EMAIL_IMAGES = _as_bool(CFG["email_images"])
EMAIL_REMOTE_IMAGES = _as_bool(CFG["email_remote_images"])
PREVIEW_ROOT = str(CFG.get("preview_root") or "").strip()
# scheme validation happens in load_config() (fail at startup, not at render)
PANEL_URL = str(CFG.get("panel_url") or "").strip()
BROWSER_WORKSPACE_ROOT = str(Path(AGENT_CWD).resolve())
BROWSER_ARTIFACT_DIR = str(Path(CFG["browser_artifact_dir"]).resolve())
BROWSER_ENABLED = _as_bool(CFG["browser_enabled"])
BROWSER_ALLOW_LOCAL = _as_bool(CFG["browser_allow_local"])
BROWSER_ALLOWED_HOSTS = tuple(CFG["browser_allowed_hosts"])
BROWSER_TIMEOUT = int(CFG["browser_timeout_seconds"])
BROWSER_FULL_PAGE = _as_bool(CFG["browser_full_page"])
BROWSER_MAX_SCREENSHOT_BYTES = int(CFG["browser_max_screenshot_bytes"])


_SANDBOX_RUNTIMES = {
    "docker", "podman", "bwrap", "firejail", "sandbox-exec",
    "systemd-run", "lxc", "incus",
}
def _root_mount(value):
    """Return True for a bind mount whose source or destination is `/`."""
    value = str(value).lower()
    if value in {"/", "//"}:
        return True
    if "type=bind" in value:
        for field in value.split(","):
            key, separator, target = field.partition("=")
            if separator and key in {"src", "source", "dst", "target"} \
                    and target in {"/", "//"}:
                return True
    parts = value.split(":")
    if parts and parts[0] in {"/", "//"}:
        return True
    return len(parts) > 1 and parts[1] in {"", "/", "//"}


def _sandbox_arg_pairs(command):
    """Yield normalized (flag, value) pairs for common CLI forms."""
    args = [str(arg) for arg in command[1:]]
    value_flags = {
        "--network", "--pid", "--ipc", "--user", "--privileged",
        "--cap-add", "--volume", "--bind", "--dev-bind", "-v", "--mount",
        "--security-opt",
    }
    index = 0
    while index < len(args):
        arg = args[index]
        normalized = arg.lower()
        if normalized.startswith("--") and "=" in normalized:
            key, value = normalized.split("=", 1)
            yield key, value
        elif normalized in value_flags and index + 1 < len(args):
            yield normalized, args[index + 1].lower()
            index += 1
        else:
            yield normalized, ""
        index += 1


def validate_sandbox_command(command=None):
    """Return an error unless command uses an approved, non-dangerous runtime."""
    command = list(SANDBOX_COMMAND if command is None else command)
    if not command:
        return "sandbox_command is required for agent or terminal execution"
    executable = shutil.which(command[0])
    if not executable or Path(executable).name not in _SANDBOX_RUNTIMES:
        return ("sandbox_command must use an approved isolation runtime: "
                + ", ".join(sorted(_SANDBOX_RUNTIMES)))
    for key, value in _sandbox_arg_pairs(command):
        if "unconfined" in value:
            return "sandbox_command contains a dangerous isolation flag"
        if key in {"--network", "--pid", "--ipc"} and value == "host":
            return "sandbox_command contains a dangerous isolation flag"
        if key == "--user" and value in {"root", "0"}:
            return "sandbox_command contains a dangerous isolation flag"
        if key == "--privileged" and value not in {"false", "0", "no"}:
            return "sandbox_command contains a dangerous isolation flag"
        if key == "--cap-add" and value == "all":
            return "sandbox_command contains a dangerous isolation flag"
        if key in {"--volume", "--bind", "--dev-bind", "-v", "--mount"} \
                and _root_mount(value):
            return "sandbox_command must not mount the host root filesystem"
    return None


def _admin_permission_error():
    """Return an error unless the current macOS user has admin privileges."""
    if sys.platform != "darwin":
        return "admin permission is only available on macOS"
    if os.getuid() == 0:
        return None
    try:
        result = subprocess.run(["id", "-Gn"], capture_output=True, text=True,
                                timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        result = None
    if result is not None and result.returncode == 0 \
            and "admin" in result.stdout.split():
        return None
    return "admin permission requires the daemon to run as a macOS admin user"


def validate_permission_profile(level, channel="agent", sandbox_command=None,
                                seatbelt_profile=None, vm_command=None,
                                verify=False):
    """Validate an effective permission profile without printing secrets.

    ``verify=True`` performs harmless runtime checks (noninteractive sudo and
    Seatbelt profile loading) during daemon startup.  The per-message path uses
    ``verify=False`` to avoid repeatedly invoking those checks.
    """
    if channel not in permissions.CHANNELS:
        return f"unknown execution channel {channel!r}"
    try:
        level = permissions.normalize_level(level)
    except ValueError as exc:
        return str(exc)
    if level == "custom":
        command = SANDBOX_COMMAND if sandbox_command is None else sandbox_command
        return validate_sandbox_command(command)
    if level == "user":
        return None
    if level == "admin":
        return _admin_permission_error()
    if level == "root":
        sudo = shutil.which("sudo")
        if not sudo:
            return "root permission requires sudo on PATH"
        if verify:
            try:
                result = subprocess.run([sudo, "-n", "true"], capture_output=True,
                                        text=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                result = None
            if result is None or result.returncode != 0:
                return ("root permission requires noninteractive sudo; "
                        "configure passwordless sudo or a cached credential")
        return None
    if level == "seatbelt":
        profile = SEATBELT_PROFILE if seatbelt_profile is None else seatbelt_profile
        if not profile:
            return "seatbelt permission requires seatbelt_profile"
        profile_path = Path(profile).expanduser()
        if not profile_path.is_file():
            return f"seatbelt profile is not a readable file: {profile_path}"
        sandbox = shutil.which("sandbox-exec")
        if not sandbox:
            return "seatbelt permission requires sandbox-exec on macOS"
        if verify:
            try:
                result = subprocess.run(
                    [sandbox, "-f", str(profile_path), "/usr/bin/true"],
                    capture_output=True, text=True, timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                result = None
            if result is None or result.returncode != 0:
                return "seatbelt profile could not be loaded; verify its syntax"
        return None
    if level == "vm":
        command = VM_COMMAND if vm_command is None else vm_command
        if not command:
            return "vm permission requires vm_command"
        if not isinstance(command, (list, tuple)):
            return "vm_command must be a list of non-empty strings"
        if any(not isinstance(part, str) or not part.strip() for part in command):
            return "vm_command must be a list of non-empty strings"
        if not shutil.which(command[0]):
            return f"vm command executable is not available: {command[0]}"
        return None
    return f"unknown permission level {level!r}"


def execution_security_errors():
    """Return startup errors for insecure agent/terminal execution settings."""
    errors = []
    if AUTO_UPDATE and not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})",
                                        UPDATE_COMMIT):
        errors.append(
            "auto_update requires update_commit to be a full 40/64-character "
            "commit hash; tags and branches are not accepted")
    if AUTH_MODE == "off" and (AGENT_ENABLED or TERMINAL_ENABLED):
        errors.append(
            "auth_mode=off cannot be used with agent or terminal execution; "
            "choose shared, thread, or strict")
    if AGENT == "opencode" and AGENT_ENABLED and OPENCODE_AUTO_APPROVE:
        errors.append(
            "opencode_auto_approve must be false for email-driven agent runs")
    if AGENT == "opencode" and AGENT_APPROVAL_MODE in ("confirm", "strict"):
        errors.append(
            "agent_approval_mode is unsupported with OpenCode; use Qwen or disable it")
    if any(str(arg).split("=", 1)[0] == "--auto"
           for arg in CFG.get("opencode_args") or []):
        errors.append("opencode_args must not include --auto")
    if AGENT_ENABLED:
        error = validate_permission_profile(AGENT_PERMISSION_LEVEL, "agent",
                                            verify=True)
        if error:
            errors.append(error)
    if TERMINAL_ENABLED:
        error = validate_permission_profile(TERMINAL_PERMISSION_LEVEL, "terminal",
                                            verify=True)
        if error and error not in errors:
            errors.append(error)
    return errors
