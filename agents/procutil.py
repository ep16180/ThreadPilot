"""Shared subprocess helpers.

Backend CLIs and terminal commands are spawned with start_new_session=True so
each gets its own process group; kill_group() then takes down the shell/CLI
AND everything it spawned (a plain proc.kill() would leave children running).
"""
import logging
import os
import selectors
import signal
import time
from pathlib import Path

from core.config import (AGENT_CWD, SANDBOX_COMMAND,
                         validate_sandbox_command)

log = logging.getLogger("email-agent")


def sandbox_home(cwd=None):
    """Return a dedicated home directory inside the agent workspace."""
    return Path(cwd or AGENT_CWD).expanduser() / ".sandbox-home"


def ensure_sandbox_home(cwd=None):
    home = sandbox_home(cwd)
    if home.is_symlink():
        raise OSError(f"sandbox home must not be a symlink: {home}")
    home.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(home, 0o700)
    return home


def sandbox_wrap(args):
    """Prefix an agent/terminal command with a validated isolation wrapper."""
    error = validate_sandbox_command(SANDBOX_COMMAND)
    if error:
        raise RuntimeError(error)
    return [*SANDBOX_COMMAND, *[str(arg) for arg in args]]


_ENV_ALLOWLIST = {
    "PATH", "LANG", "LC_ALL", "LC_CTYPE", "TMPDIR", "TMP", "TEMP",
    "USER", "LOGNAME", "SHELL", "TERM", "HOSTNAME",
}


def sandbox_env():
    """Return a minimal subprocess environment with a private home directory."""
    env = {key: value for key, value in os.environ.items()
           if key in _ENV_ALLOWLIST}
    env["HOME"] = str(ensure_sandbox_home())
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
