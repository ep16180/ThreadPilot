#!/usr/bin/env python3
"""PreToolUse hook: gate a tool call on an out-of-band approval (e.g. email reply).

Runs as a qwen hook subprocess (stdin = hook event JSON). Writes a request
file into the approvals directory, then blocks until a decision file appears:

    <dir>/<rid>.json       request  {request_id, session_id, tool_name, tool_input, created_at}
    <dir>/<rid>.decision   "allow" | "deny"

exit 0 = allow, exit 2 = block (deny or timeout — safe default is block).
Stdlib only and standalone: no imports from the daemon packages.
"""
import json
import os
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone

POLL_INTERVAL = 2.0
DEFAULT_TIMEOUT = 600


def _write_private(path, data):
    """Atomically create a request file with mode 0600 from creation."""
    fd, tmp = tempfile.mkstemp(prefix=".request-", suffix=".tmp",
                               dir=os.path.dirname(path))
    try:
        with os.fdopen(fd, "w") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def main():
    approvals_dir = os.environ.get("EMAIL_AGENT_APPROVALS_DIR")
    timeout = float(os.environ.get("EMAIL_AGENT_APPROVAL_TIMEOUT", DEFAULT_TIMEOUT))
    if not approvals_dir:
        sys.stderr.write("approval gate: EMAIL_AGENT_APPROVALS_DIR not set")
        return 2
    try:
        event = json.load(sys.stdin)
    except (json.JSONDecodeError, ValueError) as exc:
        sys.stderr.write(f"approval gate: bad hook input ({exc})")
        return 2

    rid = uuid.uuid4().hex[:12]
    if os.path.islink(approvals_dir):
        sys.stderr.write("approval gate: approvals directory must not be a symlink")
        return 2
    try:
        os.makedirs(approvals_dir, mode=0o700, exist_ok=True)
        os.chmod(approvals_dir, 0o700)  # request files can hold tool inputs
    except OSError as exc:
        sys.stderr.write(f"approval gate: cannot secure approvals directory ({exc})")
        return 2
    request_path = os.path.join(approvals_dir, f"{rid}.json")
    decision_path = os.path.join(approvals_dir, f"{rid}.decision")
    request = {
        "request_id": rid,
        "session_id": event.get("session_id", ""),
        "tool_name": event.get("tool_name", "?"),
        "tool_input": event.get("tool_input", {}),
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        _write_private(request_path, json.dumps(request, indent=2))
    except OSError as exc:
        sys.stderr.write(f"approval gate: cannot write request file ({exc})")
        return 2

    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            try:
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(decision_path, flags)
                with os.fdopen(fd, "r") as f:
                    decision = f.read().strip().lower()
            except OSError:
                decision = ""
            if decision == "allow":
                return 0
            if decision.startswith("deny"):
                reason = decision[4:].strip() if len(decision) > 4 else ""
                sys.stderr.write(reason or "blocked: approval denied by user")
                return 2
            time.sleep(POLL_INTERVAL)
        sys.stderr.write(
            f"blocked: no approval response within {int(timeout)}s — "
            "denied for safety")
        return 2
    finally:
        for path in (request_path, decision_path):
            try:
                os.unlink(path)
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())