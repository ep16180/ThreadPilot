#!/usr/bin/env python3
"""Command-line interface for ThreadPilot.

The CLI exposes status, health, process controls, global permission controls,
and OpenCode agent/model defaults. It never prints credentials, tokens, or logs.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from admin import panel
from core import agent_settings, permissions as permission_mod
from core.fsutil import touch_private

PRIVATE_FILES = (
    "config.json",
    "credentials.json",
    "token.json",
    "sessions.json",
    "send_pending.json",
    "approval_settings.json",
    "agent.log",
    "panel.log",
)
PRIVATE_DIRS = ("attachments", "approvals", ".sandbox-home")


class Style:
    """Shared ANSI styling for human-readable command output."""

    COLORS = {
        "good": "32",
        "bad": "31",
        "warn": "33",
        "info": "34",
        "dry_run": "36",
    }

    def __init__(self, enabled: bool = False):
        self.enabled = enabled

    def paint(self, text, role: str) -> str:
        text = str(text)
        if not self.enabled:
            return text
        return f"\033[{self.COLORS[role]}m{text}\033[0m"


def _color_enabled(args) -> bool:
    if args.color == "always":
        return True
    if args.color == "never" or "NO_COLOR" in os.environ:
        return False
    return sys.stdout.isatty()


def _version(root: Path) -> str:
    try:
        return (root / "VERSION").read_text().strip() or "unknown"
    except OSError:
        return "unknown"


def _process_cwd(pid: int) -> str:
    """Return a process working directory without invoking a shell."""
    try:
        result = subprocess.run(
            ["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if result.returncode != 0:
        return ""
    for line in result.stdout.splitlines():
        if line.startswith("n"):
            return line[1:]
    return ""


def panel_processes(root: Path) -> list[int]:
    """Find admin-panel processes belonging to this installation."""
    try:
        result = subprocess.run(
            ["ps", "-ax", "-o", "pid=,args="],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if result.returncode != 0:
        return []
    real_root = os.path.realpath(str(root))
    pids = set()
    for line in result.stdout.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2 or not parts[0].isdigit():
            continue
        if "admin/panel.py" not in parts[1]:
            continue
        pid = int(parts[0])
        cwd = _process_cwd(pid)
        if cwd and os.path.realpath(cwd) == real_root:
            pids.add(pid)
    return sorted(pids)


def panel_status(root: Path) -> dict:
    pids = panel_processes(root)
    return {"running": bool(pids), "pids": pids}


def _action_report(action, ok, message, planned=None, dry_run=False, **extra):
    report = {
        "ok": ok,
        "action": action,
        "message": message,
        "planned": planned or [],
        "dry_run": dry_run,
    }
    report.update(extra)
    return report


def _panel_command(root: Path, port: int, tailscale: bool) -> list[str]:
    command = [
        sys.executable,
        str(root / "admin" / "panel.py"),
        "--root", str(root),
        "--port", str(port),
    ]
    if tailscale:
        command.append("--tailscale")
    return command


def _wait_for_panel_start(process, root: Path, timeout: float = 5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            return False
        if process.pid in panel_processes(root):
            return True
        time.sleep(0.1)
    return False


def _wait_for_panel_stop(root: Path, pids: list[int], timeout: float = 5) -> list[int]:
    deadline = time.monotonic() + timeout
    remaining = list(pids)
    while remaining and time.monotonic() < deadline:
        remaining = [pid for pid in remaining if pid in panel_processes(root)]
        if not remaining:
            break
        time.sleep(0.1)
    return remaining


def panel_start(root: Path, port: int = 8760, tailscale: bool = False,
                dry_run: bool = False) -> dict:
    command = _panel_command(root, port, tailscale)
    if panel_processes(root):
        return _action_report(
            "panel start", True, "already running", dry_run=dry_run,
        )
    if not (root / "admin" / "panel.py").is_file():
        return _action_report(
            "panel start", False, "panel script is missing", dry_run=dry_run,
        )
    if not panel.panel_password(root):
        return _action_report(
            "panel start", False, "panel_password is not set", dry_run=dry_run,
        )
    if dry_run:
        return _action_report("panel start", True, "dry-run", [command], True)

    log_path = root / "panel.log"
    try:
        touch_private(log_path)
        with log_path.open("ab") as log:
            process = subprocess.Popen(
                command,
                cwd=str(root),
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
    except OSError as exc:
        return _action_report(
            "panel start", False, f"could not start panel: {exc}", [command],
        )
    if _wait_for_panel_start(process, root):
        return _action_report(
            "panel start", True, f"started (PID {process.pid})", [command],
            pid=process.pid, log=str(log_path),
        )
    if process.poll() is None:
        process.terminate()
    return _action_report(
        "panel start", False,
        "panel exited or could not be detected; see panel.log", [command],
        pid=process.pid, log=str(log_path),
    )


def panel_stop(root: Path, dry_run: bool = False) -> dict:
    pids = panel_processes(root)
    planned = [["kill", str(pid)] for pid in pids]
    if dry_run:
        return _action_report("panel stop", True, "dry-run", planned, True)
    if not pids:
        return _action_report("panel stop", True, "not running")
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            continue
        except OSError as exc:
            return _action_report(
                "panel stop", False, f"could not stop panel: {exc}", planned,
            )
    remaining = _wait_for_panel_stop(root, pids)
    if remaining:
        return _action_report(
            "panel stop", False, f"panel still running: {remaining}", planned,
        )
    return _action_report("panel stop", True, "stopped", planned, stopped=pids)


def daemon_action(root: Path, action: str, dry_run: bool = False) -> dict:
    ok, message, planned = panel.run_daemon_action(
        action, root, dry_run=dry_run,
    )
    return _action_report(
        f"daemon {action}", ok, message, planned, dry_run,
    )


def status_report(root: Path) -> dict:
    """Build a status report containing no configuration values or secrets."""
    config = panel.read_config_file(root)
    backend = config.get("agent")
    if backend not in {"qwen", "opencode"}:
        backend = "unknown"
    try:
        permission = _permission_report(root)
    except ValueError:
        permission = {"global": "invalid", "agent": "invalid", "terminal": "invalid",
                      "thread_permission_approval": False}
    return {
        "version": _version(root),
        "backend": backend,
        "permission": permission,
        "config_error": bool(config.get("_parse_error")),
        "daemon": panel.daemon_status(root),
        "panel": panel_status(root),
        "counts": {
            "sessions": len(panel.read_sessions(root)),
            "approvals": len(panel.read_approvals(root)),
        },
    }


def _check(name: str, status: str, detail: str) -> dict:
    return {"name": name, "status": status, "detail": detail}


def _private_file_check(root: Path, name: str) -> dict | None:
    path = root / name
    if not path.exists() and not path.is_symlink():
        return None
    try:
        mode = stat.S_IMODE(path.lstat().st_mode)
        regular = path.is_file() and not path.is_symlink()
        ok = regular and mode == 0o600
        detail = f"mode {mode:04o}" if ok else "expected a regular file with mode 0600"
    except OSError:
        ok = False
        detail = "could not inspect file"
    return _check(f"permissions:{name}", "ok" if ok else "fail", detail)


def _private_dir_check(root: Path, name: str) -> dict | None:
    path = root / name
    if not path.exists() and not path.is_symlink():
        return None
    try:
        mode = stat.S_IMODE(path.lstat().st_mode)
        directory = path.is_dir() and not path.is_symlink()
        ok = directory and mode == 0o700
        detail = f"mode {mode:04o}" if ok else "expected a directory with mode 0700"
    except OSError:
        ok = False
        detail = "could not inspect directory"
    return _check(f"permissions:{name}/", "ok" if ok else "fail", detail)


def _git_worktree_check(root: Path) -> dict | None:
    if not (root / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return _check("git_worktree", "warning", "could not inspect git status")
    if result.returncode != 0:
        return _check("git_worktree", "warning", "could not inspect git status")
    if result.stdout.strip():
        return _check(
            "git_worktree", "warning",
            "modified or untracked files may block auto-update",
        )
    return _check("git_worktree", "ok", "clean")


def health_report(root: Path) -> dict:
    """Return health checks without revealing configuration contents."""
    checks = []
    version = _version(root)
    checks.append(_check(
        "version_file", "ok" if version != "unknown" else "fail", version,
    ))

    config_path = root / "config.json"
    try:
        config = json.loads(config_path.read_text())
        config_ok = isinstance(config, dict)
    except (OSError, json.JSONDecodeError):
        config = {}
        config_ok = False
    checks.append(_check(
        "config", "ok" if config_ok else "fail",
        "valid JSON object" if config_ok else "missing or invalid JSON object",
    ))
    if config_ok:
        senders = config.get("allowed_senders")
        allowlist_ok = isinstance(senders, list) and any(
            isinstance(sender, str) and sender.strip() for sender in senders
        )
        checks.append(_check(
            "sender_allowlist", "ok" if allowlist_ok else "fail",
            "configured" if allowlist_ok else "empty",
        ))
        password_set = bool(config.get("panel_password"))
        checks.append(_check(
            "panel_password", "ok" if password_set else "warning",
            "set" if password_set else "unset; panel login will be disabled",
        ))

    for name in PRIVATE_FILES:
        check = _private_file_check(root, name)
        if check:
            checks.append(check)
    for name in PRIVATE_DIRS:
        check = _private_dir_check(root, name)
        if check:
            checks.append(check)

    lockfile = root / "requirements.lock"
    checks.append(_check(
        "requirements_lock", "ok" if lockfile.is_file() else "fail",
        "present" if lockfile.is_file() else "missing",
    ))
    venv_python = root / ".venv" / "bin" / "python"
    venv_ok = venv_python.is_file() and os.access(venv_python, os.X_OK)
    checks.append(_check(
        "venv_python", "ok" if venv_ok else "fail",
        "executable" if venv_ok else "missing or not executable",
    ))
    git_check = _git_worktree_check(root)
    if git_check:
        checks.append(git_check)

    return {
        "ok": not any(check["status"] == "fail" for check in checks),
        "checks": checks,
    }


def _print_status(report: dict, style: Style | None = None) -> None:
    style = style or Style()
    print(f"{style.paint('version', 'info')}: {report['version']}")
    print(f"{style.paint('backend', 'info')}: {report['backend']}")
    for name in ("daemon", "panel"):
        state = report[name]
        pids = state.get("pids") or []
        suffix = f" (PID {', '.join(map(str, pids))})" if pids else ""
        running = bool(state.get("running"))
        state_text = style.paint(
            "running" if running else "stopped", "good" if running else "warn",
        )
        print(f"{style.paint(name, 'info')}: {state_text}{suffix}")
    counts = report.get("counts", {})
    print(f"{style.paint('sessions', 'info')}: {counts.get('sessions', 0)}")
    print(f"{style.paint('approvals', 'info')}: {counts.get('approvals', 0)}")


def _print_health(report: dict, style: Style | None = None) -> None:
    style = style or Style()
    summary = "ok" if report["ok"] else "failed"
    print("health: " + style.paint(summary, "good" if report["ok"] else "bad"))
    roles = {"ok": "good", "fail": "bad", "warning": "warn"}
    for check in report["checks"]:
        role = roles.get(check["status"], "info")
        label = f"{check['status'].upper():7}"
        print(f"{style.paint(label, role)} {check['name']}: {check['detail']}")


def _print_nested(kind: str, report: dict, style: Style | None = None) -> None:
    style = style or Style()
    state = report[kind]
    pids = state.get("pids") or []
    suffix = f" (PID {', '.join(map(str, pids))})" if pids else ""
    running = bool(state.get("running"))
    state_text = style.paint(
        "running" if running else "stopped", "good" if running else "warn",
    )
    print(f"{style.paint(kind, 'info')}: {state_text}{suffix}")


def _print_action(report: dict, style: Style | None = None) -> None:
    style = style or Style()
    if not report.get("ok", True):
        role = "bad"
    elif report.get("dry_run"):
        role = "dry_run"
    elif report.get("message") in {"stopped", "not running"}:
        role = "warn"
    else:
        role = "good"
    print(style.paint(report["message"], role))
    if report.get("dry_run"):
        for command in report.get("planned", []):
            prefix = style.paint("dry-run: ", "dry_run")
            print(prefix + " ".join(map(str, command)))


def _port(value: str) -> int:
    try:
        port = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("port must be an integer") from exc
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 1 and 65535")
    return port


def _permission_report(root: Path) -> dict:
    config = panel.read_config_file(root)
    if config.get("_parse_error"):
        raise ValueError("config.json is not valid JSON")
    return {
        "global": permission_mod.normalize_level(
            config.get("permission_level") or "custom"),
        "agent": permission_mod.effective_level(config, "agent"),
        "terminal": permission_mod.effective_level(config, "terminal"),
        "thread_permission_approval": str(
            config.get("thread_permission_approval", False)).lower() == "true",
    }


def _validate_permission_selection(config, patch, scope, level):
    """Validate a proposed profile before committing it to config.json."""
    from core import config as core_config
    channel = "terminal" if scope == "terminal" else "agent"
    error = core_config.validate_permission_profile(
        level, channel,
        sandbox_command=patch.get("sandbox_command",
                                  config.get("sandbox_command", [])),
        seatbelt_profile=patch.get("seatbelt_profile",
                                   config.get("seatbelt_profile", "")),
        vm_command=patch.get("vm_command", config.get("vm_command", [])))
    if error:
        raise ValueError(error)


def _set_permission(root: Path, scope: str, level: str, profile=None,
                    vm_command=None) -> dict:
    if scope not in ("both", "agent", "terminal"):
        raise ValueError("permission target must be both, agent, or terminal")
    level = permission_mod.normalize_level(level)
    config = panel.read_config_file(root)
    if config.get("_parse_error"):
        raise ValueError("config.json is not valid JSON")
    patch = {}
    if scope == "both":
        patch["permission_level"] = level
        # A global set is retroactive across every session and channel.
        patch["agent_permission_level"] = None
        patch["terminal_permission_level"] = None
    else:
        patch[f"{scope}_permission_level"] = level
    if level == "seatbelt":
        if profile is not None:
            patch["seatbelt_profile"] = profile
        elif not config.get("seatbelt_profile"):
            raise ValueError("seatbelt requires --profile or a configured seatbelt_profile")
    if level == "vm":
        if vm_command is not None:
            patch["vm_command"] = vm_command
        elif not config.get("vm_command"):
            raise ValueError("vm requires --vm-command or a configured vm_command")
    _validate_permission_selection(config, patch, scope, level)
    _, error = panel.write_flags(root, patch, restart=True)
    if error:
        raise ValueError(error)
    return _permission_report(root)


def _print_permission(report: dict, style: Style) -> None:
    print(f"{style.paint('global', 'info')}: {report['global']}")
    print(f"{style.paint('agent', 'info')}: {report['agent']}")
    print(f"{style.paint('terminal', 'info')}: {report['terminal']}")
    approval = "enabled" if report["thread_permission_approval"] else "disabled"
    print(f"{style.paint('thread approval', 'info')}: {approval}")


def _defaults_report(root: Path) -> dict:
    config = panel.read_config_file(root)
    if config.get("_parse_error"):
        raise ValueError("config.json is not valid JSON")
    agent = agent_settings.normalize_agent(config.get("opencode_agent"))
    model = agent_settings.normalize_model(config.get("opencode_model"))
    return {
        "agent": agent or "build",
        "model": model,
        "model_auto": model is None,
    }


def _set_default(root: Path, kind: str, value) -> dict:
    if kind not in ("agent", "model"):
        raise ValueError("default target must be agent or model")
    if isinstance(value, str) and value.strip().lower() in {
            "auto", "default", "null", "none"}:
        value = None
    if kind == "agent":
        normalized = agent_settings.normalize_agent(value)
        patch = {"opencode_agent": normalized}
    else:
        normalized = agent_settings.normalize_model(value)
        patch = {"opencode_model": normalized}
    _, error = panel.write_flags(root, patch, restart=True)
    if error:
        raise ValueError(error)
    return _defaults_report(root)


def _print_defaults(report: dict, style: Style, kind: str) -> None:
    if kind == "agent":
        print(f"{style.paint('default agent', 'info')}: {report['agent']}")
    else:
        model = report["model"] or "auto (#1)"
        print(f"{style.paint('default model', 'info')}: {model}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name,
        description="ThreadPilot status, health, and process controls.",
    )
    parser.add_argument(
        "--root", default=str(ROOT),
        help="ThreadPilot installation directory (default: this repository)",
    )
    parser.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON",
    )
    parser.add_argument(
        "--color", choices=("auto", "always", "never"), default="auto",
        help="colorize human output (default: auto)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    status_parser = commands.add_parser(
        "status", help="show version and process status",
    )
    health_parser = commands.add_parser("health", help="check installation health")

    panel_parser = commands.add_parser("panel", help="panel commands")
    panel_commands = panel_parser.add_subparsers(
        dest="panel_command", required=True,
    )
    panel_status_parser = panel_commands.add_parser(
        "status", help="show panel process status",
    )
    panel_start = panel_commands.add_parser(
        "start", help="start the panel in the background",
    )
    panel_start.add_argument("--tailscale", action="store_true")
    panel_start.add_argument("--port", type=_port, default=8760)
    panel_start.add_argument("--dry-run", action="store_true")
    panel_stop = panel_commands.add_parser(
        "stop", help="stop panel processes for this installation",
    )
    panel_stop.add_argument("--dry-run", action="store_true")

    daemon_parser = commands.add_parser("daemon", help="daemon commands")
    daemon_commands = daemon_parser.add_subparsers(
        dest="daemon_command", required=True,
    )
    daemon_status_parser = daemon_commands.add_parser(
        "status", help="show email daemon status",
    )
    daemon_parsers = {"status": daemon_status_parser}
    for action in ("start", "stop", "restart"):
        daemon_command = daemon_commands.add_parser(
            action, help=f"{action} the email daemon",
        )
        daemon_command.add_argument("--dry-run", action="store_true")
        daemon_parsers[action] = daemon_command

    permission_parser = commands.add_parser(
        "permission", help="show or set global execution permission levels",
    )
    permission_commands = permission_parser.add_subparsers(
        dest="permission_command", required=True)
    permission_commands.add_parser("show", help="show effective permission levels")
    permission_set = permission_commands.add_parser(
        "set", help="set both, agent, or terminal permission level",
    )
    permission_set.add_argument(
        "target", help="level (both channels), or agent/terminal/both followed by level")
    permission_set.add_argument("level", nargs="?", help="permission level")
    permission_set.add_argument("--profile", help="Seatbelt profile path")
    permission_set.add_argument(
        "--vm-command", nargs=argparse.REMAINDER,
        help="VM wrapper prefix, for example: ssh my-vm")
    permission_approval = permission_commands.add_parser(
        "approval", help="enable or disable optional per-thread permission approval",
    )
    permission_approval.add_argument("value", choices=("on", "off"))

    def add_default_commands(name, help_text):
        parser = commands.add_parser(name, help=help_text)
        subcommands = parser.add_subparsers(
            dest="defaults_command", required=True)
        subcommands.add_parser("show", help=f"show the global {name} default")
        set_parser = subcommands.add_parser(
            "set", help=f"set the global {name} default")
        set_parser.add_argument("value", help="value, or auto/default/null/none")
        subcommands.add_parser("auto", help=f"restore the automatic {name} default")
        return parser, subcommands

    agent_parser, agent_commands = add_default_commands(
        "agent", "show or set the global OpenCode agent default")
    model_parser, model_commands = add_default_commands(
        "model", "show or set the global OpenCode model default")

    help_parser = commands.add_parser(
        "help", help="show general or command-specific help",
    )
    help_parser.add_argument(
        "help_command", nargs=argparse.REMAINDER,
        help="command path, for example: panel start",
    )
    help_targets = {
        "": parser,
        "status": status_parser,
        "health": health_parser,
        "panel": panel_parser,
        "panel status": panel_status_parser,
        "panel start": panel_start,
        "panel stop": panel_stop,
        "daemon": daemon_parser,
        "help": help_parser,
    }
    for action, command_parser in daemon_parsers.items():
        help_targets[f"daemon {action}"] = command_parser
    help_targets.update({
        "permission": permission_parser,
        "permission show": permission_commands.choices["show"],
        "permission set": permission_set,
        "permission approval": permission_approval,
        "agent": agent_parser,
        "agent show": agent_commands.choices["show"],
        "agent set": agent_commands.choices["set"],
        "agent auto": agent_commands.choices["auto"],
        "model": model_parser,
        "model show": model_commands.choices["show"],
        "model set": model_commands.choices["set"],
        "model auto": model_commands.choices["auto"],
    })
    parser.help_targets = help_targets
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    style = Style(_color_enabled(args))
    try:
        if args.command == "help":
            path = " ".join(args.help_command)
            target = parser.help_targets.get(path)
            if target is None:
                print(f"error: unknown help topic: {path}", file=sys.stderr)
                return 2
            target.print_help()
            return 0
        if args.command in ("agent", "model"):
            kind = args.command
            if args.defaults_command == "show":
                report = _defaults_report(root)
            elif args.defaults_command == "set":
                report = _set_default(root, kind, args.value)
            elif args.defaults_command == "auto":
                report = _set_default(root, kind, None)
            else:
                return 2
            if args.json:
                print(json.dumps({"ok": True, "defaults": report},
                                 sort_keys=True, default=str))
            else:
                _print_defaults(report, style, kind)
            return 0
        if args.command == "permission":
            if args.permission_command == "show":
                report = _permission_report(root)
            elif args.permission_command == "set":
                if args.level is None:
                    scope, level = "both", args.target
                else:
                    scope, level = args.target.lower(), args.level
                report = _set_permission(
                    root, scope, level, profile=args.profile,
                    vm_command=args.vm_command)
            elif args.permission_command == "approval":
                _, error = panel.write_flags(
                    root, {"thread_permission_approval": args.value == "on"},
                    restart=True)
                if error:
                    raise ValueError(error)
                report = _permission_report(root)
            else:
                return 2
            if args.json:
                print(json.dumps({"ok": True, "permission": report},
                                 sort_keys=True, default=str))
            else:
                _print_permission(report, style)
            return 0
        if args.command == "status":
            report = status_report(root)
            if args.json:
                print(json.dumps(report, sort_keys=True, default=str))
            else:
                _print_status(report, style)
            return 0
        if args.command == "health":
            report = health_report(root)
            if args.json:
                print(json.dumps(report, sort_keys=True, default=str))
            else:
                _print_health(report, style)
            return 0 if report["ok"] else 1

        action = False
        if args.command == "panel":
            if args.panel_command == "status":
                report = {"panel": panel_status(root)}
            elif args.panel_command == "start":
                report = panel_start(
                    root, port=args.port, tailscale=args.tailscale,
                    dry_run=args.dry_run,
                )
                action = True
            elif args.panel_command == "stop":
                report = panel_stop(root, dry_run=args.dry_run)
                action = True
            else:
                return 2
        elif args.command == "daemon":
            if args.daemon_command == "status":
                report = {"daemon": panel.daemon_status(root)}
            else:
                report = daemon_action(
                    root, args.daemon_command, dry_run=args.dry_run,
                )
                action = True
        else:
            return 2
        if args.json:
            print(json.dumps(report, sort_keys=True, default=str))
        elif action:
            _print_action(report, style)
        else:
            _print_nested(args.command, report, style)
        return 0 if report.get("ok", True) else 1
    except (OSError, ValueError) as exc:
        print(style.paint("error", "bad") + f": {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
