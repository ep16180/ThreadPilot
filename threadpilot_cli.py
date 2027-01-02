#!/usr/bin/env python3
"""Read-only command-line interface for ThreadPilot.

The CLI intentionally exposes only safe status and health information. It never
prints configuration values, credentials, tokens, or log contents.
"""
from __future__ import annotations

import argparse
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from admin import panel

PRIVATE_FILES = (
    "config.json",
    "credentials.json",
    "token.json",
    "sessions.json",
    "send_pending.json",
    "approval_settings.json",
    "agent.log",
)
PRIVATE_DIRS = ("attachments", "approvals", ".sandbox-home")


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


def status_report(root: Path) -> dict:
    """Build a status report containing no configuration values or secrets."""
    config = panel.read_config_file(root)
    backend = config.get("agent")
    if backend not in {"qwen", "opencode"}:
        backend = "unknown"
    return {
        "version": _version(root),
        "backend": backend,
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


def _print_status(report: dict) -> None:
    print(f"version: {report['version']}")
    print(f"backend: {report['backend']}")
    for name in ("daemon", "panel"):
        state = report[name]
        pids = state.get("pids") or []
        suffix = f" (PID {', '.join(map(str, pids))})" if pids else ""
        print(f"{name}: {'running' if state.get('running') else 'stopped'}{suffix}")
    counts = report.get("counts", {})
    print(f"sessions: {counts.get('sessions', 0)}")
    print(f"approvals: {counts.get('approvals', 0)}")


def _print_health(report: dict) -> None:
    print("health: " + ("ok" if report["ok"] else "failed"))
    for check in report["checks"]:
        print(f"{check['status'].upper():7} {check['name']}: {check['detail']}")


def _print_nested(kind: str, report: dict) -> None:
    state = report[kind]
    pids = state.get("pids") or []
    suffix = f" (PID {', '.join(map(str, pids))})" if pids else ""
    print(f"{kind}: {'running' if state.get('running') else 'stopped'}{suffix}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=Path(sys.argv[0]).name,
        description="Read-only ThreadPilot status and health checks.",
    )
    parser.add_argument(
        "--root", default=str(ROOT),
        help="ThreadPilot installation directory (default: this repository)",
    )
    parser.add_argument(
        "--json", action="store_true", help="emit machine-readable JSON",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("status", help="show version and process status")
    commands.add_parser("health", help="check installation health")

    panel_parser = commands.add_parser("panel", help="panel commands")
    panel_commands = panel_parser.add_subparsers(
        dest="panel_command", required=True,
    )
    panel_commands.add_parser("status", help="show panel process status")

    daemon_parser = commands.add_parser("daemon", help="daemon commands")
    daemon_commands = daemon_parser.add_subparsers(
        dest="daemon_command", required=True,
    )
    daemon_commands.add_parser("status", help="show email daemon status")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    root = Path(args.root).expanduser().resolve()
    try:
        if args.command == "status":
            report = status_report(root)
            if args.json:
                print(json.dumps(report, sort_keys=True))
            else:
                _print_status(report)
            return 0
        if args.command == "health":
            report = health_report(root)
            if args.json:
                print(json.dumps(report, sort_keys=True))
            else:
                _print_health(report)
            return 0 if report["ok"] else 1
        if args.command == "panel":
            report = {"panel": panel_status(root)}
        elif args.command == "daemon":
            report = {"daemon": panel.daemon_status(root)}
        else:
            return 2
        if args.json:
            print(json.dumps(report, sort_keys=True))
        else:
            _print_nested(args.command, report)
        return 0
    except (OSError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
