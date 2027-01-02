"""Shared subprocess helpers.

Backend CLIs and terminal commands are spawned with start_new_session=True so
each gets its own process group; kill_group() then takes down the shell/CLI
AND everything it spawned (a plain proc.kill() would leave children running).
"""
import contextvars
import logging
import os
import selectors
import shutil
import signal
import time
from pathlib import Path

from core import config as _config
from core import permissions as _permissions
from core.config import AGENT_CWD, SANDBOX_COMMAND

log = logging.getLogger("email-agent")

# Kept as module attributes for compatibility with existing tests and embedders.
AGENT_PERMISSION_LEVEL = _config.AGENT_PERMISSION_LEVEL
TERMINAL_PERMISSION_LEVEL = _config.TERMINAL_PERMISSION_LEVEL
SEATBELT_PROFILE = _config.SEATBELT_PROFILE
VM_COMMAND = _config.VM_COMMAND
_EXECUTION_CHANNEL = contextvars.ContextVar("threadpilot_execution_channel",
                                            default="agent")


def sandbox_home(cwd=None):
    """Return a dedicated home directory inside the agent workspace."""
    return Path(cwd or AGENT_CWD).expanduser() / ".sandbox-home"


def ensure_sandbox_home(cwd=None):
    home = sandbox_home(cwd)
    home.mkdir(parents=True, exist_ok=True)
    os.chmod(home, 0o700)
    return home


def _permission_level(channel):
    if channel == "agent":
        return AGENT_PERMISSION_LEVEL
    if channel == "terminal":
        return TERMINAL_PERMISSION_LEVEL
    raise RuntimeError(f"unknown execution channel {channel!r}")


def permission_error(channel="agent"):
    """Return the effective profile's validation error, if any."""
    return _config.validate_permission_profile(
        _permission_level(channel), channel,
        sandbox_command=SANDBOX_COMMAND,
        seatbelt_profile=SEATBELT_PROFILE,
        vm_command=VM_COMMAND)


def permission_configured(channel="agent", sandbox_command=None):
    """Check only whether the selected profile has its required settings.

    Full executable/profile validation remains in ``sandbox_wrap`` and startup
    security checks.  This lightweight gate preserves fail-closed dispatch
    behavior without rejecting backend test doubles prematurely.
    """
    level = _permissions.normalize_level(_permission_level(channel))
    if level == "custom":
        command = SANDBOX_COMMAND if sandbox_command is None else sandbox_command
        return bool(command)
    if level == "seatbelt":
        return bool(SEATBELT_PROFILE) and Path(SEATBELT_PROFILE).expanduser().is_file()
    if level == "vm":
        return bool(VM_COMMAND)
    return True


def _wrap_for_level(level, args):
    args = [str(arg) for arg in args]
    level = _permissions.normalize_level(level)
    if level == "custom":
        return [*SANDBOX_COMMAND, *args]
    if level in ("user", "admin"):
        # These are deliberate unsandboxed privilege levels.  Authentication
        # and the optional approval gate remain independent of the wrapper.
        return args
    if level == "root":
        sudo = shutil.which("sudo")
        if not sudo:
            raise RuntimeError("root permission requires sudo on PATH")
        return [sudo, "-n", "--", *args]
    if level == "seatbelt":
        sandbox = shutil.which("sandbox-exec")
        profile = Path(SEATBELT_PROFILE).expanduser()
        if not sandbox or not profile.is_file():
            raise RuntimeError("seatbelt permission requires sandbox-exec and a profile")
        return [sandbox, "-f", str(profile), *args]
    if level == "vm":
        command = list(VM_COMMAND)
        if not command:
            raise RuntimeError("vm permission requires vm_command")
        return [*command, *args]
    raise RuntimeError(f"unknown permission level {level!r}")


def sandbox_wrap(args, channel=None):
    """Wrap a command using the effective global profile for its channel."""
    channel = channel or _EXECUTION_CHANNEL.get()
    error = permission_error(channel)
    if error:
        raise RuntimeError(error)
    return _wrap_for_level(_permission_level(channel), args)


def terminal_wrap(args):
    """Wrap a terminal command while preserving the legacy one-arg call shape."""
    token = _EXECUTION_CHANNEL.set("terminal")
    try:
        return sandbox_wrap(args)
    finally:
        _EXECUTION_CHANNEL.reset(token)


_ENV_ALLOWLIST = {
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TMP", "TEMP",
    "USER", "LOGNAME", "SHELL", "TERM", "HOSTNAME",
}
_UNSANDBOXED_HOME_LEVELS = frozenset({"user", "admin", "root"})


def execution_home(channel=None, cwd=None):
    """Return the home directory visible to an execution-profile command.

    Isolated profiles use a private home inside the agent workspace.  The
    deliberately unsandboxed profiles retain the caller's home so backend CLIs
    can load their normal config, providers, and authentication files.
    """
    level = _permissions.normalize_level(
        _permission_level(channel or _EXECUTION_CHANNEL.get()))
    if level in _UNSANDBOXED_HOME_LEVELS and os.environ.get("HOME"):
        return Path(os.environ["HOME"])
    return ensure_sandbox_home(cwd)


def sandbox_env(channel=None):
    """Return a minimal subprocess environment for an execution profile."""
    env = {key: value for key, value in os.environ.items()
           if key in _ENV_ALLOWLIST}
    env["HOME"] = str(execution_home(channel))
    return env


def kill_group(proc):
    """SIGKILL proc's whole process group; fall back to killing proc alone.

    Never signals our own process group: a caller that forgot
    start_new_session must not take the daemon (or test runner) down with
    the child. If the group leader has already exited, its pid still IS the
    process-group id (start_new_session), so children can still be killed.
    A group-existence check avoids signaling a reused group after the leader
    has been reaped; the single-process fallback is only used for a live child.
    """
    if proc.returncode is None:
        proc.poll()
    try:
        pgid = os.getpgid(proc.pid)
    except (ProcessLookupError, PermissionError, OSError):
        pgid = proc.pid  # leader gone; with start_new_session pgid == pid
    if pgid != os.getpgrp():
        try:
            os.killpg(pgid, 0)  # does the group still exist?
        except ProcessLookupError:
            if proc.returncode is not None:
                return  # no group remains; do not signal a reused leader pid
        except PermissionError:
            pass
        try:
            os.killpg(pgid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if proc.returncode is None:
        try:
            proc.kill()
        except Exception:
            pass


def iter_stdout_lines(proc, stop_event=None):
    """Yield stdout lines without ever blocking past process exit.

    A plain `for line in proc.stdout` waits for pipe EOF, which never comes
    while a detached grandchild still holds the write end — wedging the
    daemon. select() with a timeout plus a poll() check bounds every wait,
    and os.read() avoids the buffered-reader/select interaction. An optional
    stop_event also ends iteration promptly when a budget cancels the run.
    """
    sel = selectors.DefaultSelector()
    sel.register(proc.stdout, selectors.EVENT_READ)
    pending = b""
    exit_at = None
    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                return
            if proc.poll() is not None and exit_at is None:
                exit_at = time.monotonic()
            if exit_at is not None and time.monotonic() - exit_at > 2:
                break  # direct child gone: don't follow detached writers forever
            if not sel.select(0.5):
                if stop_event is not None and stop_event.is_set():
                    return
                if proc.poll() is not None:
                    break  # exited and no more output on the pipe
                continue
            try:
                chunk = os.read(proc.stdout.fileno(), 65536)
            except OSError:
                break
            if not chunk:
                break  # EOF
            pending += chunk
            if len(pending) > 1024 * 1024:
                log.warning("oversized stdout line buffer; dropping middle")
                pending = pending[-65536:]
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                yield line.decode("utf-8", "replace")
        if pending.strip():
            yield pending.decode("utf-8", "replace")
    finally:
        sel.close()
