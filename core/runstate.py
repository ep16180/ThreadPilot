"""In-memory per-thread run state: events, tool log, usage and budgets.

Powers /status, /tail, resource-budget enforcement and the TUI-style digest
emails. Volatile by design: state is rebuilt per run and a daemon restart
loses it (the mailbox remains the source of truth). One RunState per thread,
replaced when a new run begins on that thread.
"""
import math
import threading
import time
from collections import deque

from . import budgets, parse

MAX_EVENTS = 60          # ring buffer depth for /tail and digests
MAX_TOOLS = 50           # tool log depth for the summary email


class RunState:
    def __init__(self, thread_id, subject, session_id, backend, limits=None,
                 agent=None, model=None):
        self.thread_id = thread_id
        self.subject = subject
        self.session_id = session_id
        self.backend = backend
        self.agent = agent
        self.model = model
        self.started = time.time()
        self.last_activity = time.time()
        self.status = "running"   # running | done | error | timeout | stopped | budget_exceeded
        self.steps = 0
        self.tokens_in = 0
        self.tokens_out = 0
        self.cost = 0.0
        self.tool_calls = 0       # uncapped count; tools list is display-capped
        self.limits = budgets.normalize_limits(limits)
        self.budget_reason = None
        self.usage_invalid = False
        self.usage_reported = {"cost": False, "tokens": False}
        # per-step tok/s samples: "read" = input-token processing speed,
        # "write" = output-token generation speed (opencode step_finish events)
        self.rates_in = []
        self.rates_out = []
        self._last_step_t = self.started
        self.tools = []           # [{name, input, output, exit, status, t}]
        self.events = deque(maxlen=MAX_EVENTS)
        self.stop_requested = threading.Event()

    def duration(self):
        return max(0, int(self.last_activity - self.started))


_lock = threading.RLock()
_runs = {}


def begin(thread_id, subject, session_id, backend, limits=None,
          agent=None, model=None):
    """Start (or restart) the run state for a thread; returns the RunState."""
    with _lock:
        state = RunState(thread_id, subject, session_id, backend, limits=limits,
                         agent=agent, model=model)
        _runs[thread_id] = state
        return state


def get(thread_id):
    with _lock:
        return _runs.get(thread_id)


def finish(thread_id, status):
    with _lock:
        state = _runs.get(thread_id)
        if state is not None:
            state.status = status
            state.last_activity = time.time()


def recent(thread_id, n=10):
    state = get(thread_id)
    return list(state.events)[-n:] if state else []


def all_runs():
    with _lock:
        return list(_runs.values())


# ---------- event recording ----------

def record(state, kind, payload):
    """Record one backend event (kind: tool | tool_result | text | step | error).

    Called from the dispatch on_event wrapper; never raises into the backend.
    """
    if state is None:
        return
    if kind == "step":
        if not isinstance(payload, dict):
            state.usage_invalid = True
            payload = {}
        elif (payload.get("tokens") is not None
              and not isinstance(payload.get("tokens"), dict)):
            state.usage_invalid = True
            payload = dict(payload)
            payload["tokens"] = {}
    now = time.time()
    try:
        with _lock:
            state.events.append({"t": now, "kind": kind,
                                 "line": _describe(kind, payload)})
            state.last_activity = now
            if kind == "tool":
                state.tool_calls += 1
                state.tools.append({
                    "name": str((payload or {}).get("name") or "tool"),
                    "input": (payload or {}).get("input"),
                    "output": None, "exit": None, "status": "running", "t": now})
                if len(state.tools) > MAX_TOOLS:
                    del state.tools[:len(state.tools) - MAX_TOOLS]
            elif kind == "tool_result":
                payload = payload or {}
                entry = _find_open(state, str(payload.get("name") or "tool"))
                out = str(payload.get("output") or "")
                if entry is not None:
                    entry.update(output=out, exit=payload.get("exit"),
                                 status=str(payload.get("status") or "completed"),
                                 t=now)
                else:
                    state.tools.append({
                        "name": str(payload.get("name") or "tool"),
                        "input": None, "output": out,
                        "exit": payload.get("exit"),
                        "status": str(payload.get("status") or "completed"),
                        "t": now})
            elif kind == "step":
                state.steps += 1
                tokens = payload.get("tokens") or {}
                for key in ("input", "output", "total"):
                    if key in tokens and not _valid_usage_int(tokens[key]):
                        state.usage_invalid = True
                if "cost" in payload and not _valid_usage_float(payload["cost"]):
                    state.usage_invalid = True
                # A reported total lets us reconstruct a missing side. Keep the
                # total in the payload so inconsistent values fail closed below.
                if (tokens.get("total") is not None
                        and _valid_usage_int(tokens["total"])):
                    total = _as_int(tokens["total"])
                    has_input = tokens.get("input") is not None
                    has_output = tokens.get("output") is not None
                    if has_input and not has_output:
                        tokens["output"] = total - _as_int(tokens["input"])
                    elif has_output and not has_input:
                        tokens["input"] = total - _as_int(tokens["output"])
                    elif not has_input and not has_output:
                        tokens["input"] = total
                        tokens["output"] = 0
                # Inferred values can be negative; validate them as well.
                for key in ("input", "output", "total"):
                    if key in tokens and not _valid_usage_int(tokens[key]):
                        state.usage_invalid = True
                cost_reported = payload.get("cost") is not None
                tokens_complete = (
                    ("total" in tokens and tokens["total"] is not None)
                    or ("input" in tokens and tokens["input"] is not None
                        and "output" in tokens and tokens["output"] is not None))
                if cost_reported:
                    state.usage_reported["cost"] = True
                if tokens_complete:
                    state.usage_reported["tokens"] = True
                if "cost" in state.limits and not cost_reported:
                    state.usage_invalid = True
                if "tokens" in state.limits and not tokens_complete:
                    state.usage_invalid = True
                if (tokens.get("total") is not None
                        and _valid_usage_int(tokens["total"])):
                    if (_as_int(tokens.get("input")) +
                            _as_int(tokens.get("output")) != _as_int(tokens["total"])):
                        state.usage_invalid = True
                step_in = _as_int(tokens.get("input"))
                step_out = _as_int(tokens.get("output"))
                state.tokens_in += step_in
                state.tokens_out += step_out
                state.cost += _as_float(payload.get("cost"))
                # tok/s samples over this step's duration (event timestamps are
                # epoch ms; fall back to wall-clock when absent)
                t_ms = _as_float((payload or {}).get("t"))
                t = t_ms / 1000.0 if t_ms > 0 else now
                dur = t - state._last_step_t
                state._last_step_t = t
                if dur > 0.05:
                    if step_in > 0:
                        state.rates_in.append(step_in / dur)
                    if step_out > 0:
                        state.rates_out.append(step_out / dur)
            if state.limits and state.budget_reason is None:
                reason = budgets.exceeded(state)
                if reason:
                    state.budget_reason = reason
                    state.stop_requested.set()
    except Exception:
        # Bookkeeping must not silently disable a configured budget. If an
        # unexpected accounting error occurs, fail closed for budgeted runs.
        if state.limits and state.budget_reason is None:
            state.budget_reason = "run-state accounting error; budget enforcement failed closed"
            state.stop_requested.set()


def _find_open(state, name):
    for entry in reversed(state.tools):
        if entry["name"] == name and entry["status"] == "running":
            return entry
    return None


def _valid_usage_int(value):
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return False
    if isinstance(value, float) and not value.is_integer():
        return False
    return number >= 0


def _valid_usage_float(value):
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(number) and number >= 0


def _as_int(value):
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def _as_float(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _describe(kind, payload):
    """One-line human description of an event (for /tail and digests)."""
    payload = payload or {}
    if kind == "tool":
        return f"{payload.get('name', 'tool')}: " \
               f"{parse.summarize_tool_input(payload.get('input'), 120)}"
    if kind == "tool_result":
        out = " ".join(str(payload.get("output") or "").split())[:120]
        exit_code = payload.get("exit")
        suffix = f" exit={exit_code}" if exit_code is not None else ""
        return f"{payload.get('name', 'tool')} done{suffix}: {out}"
    if kind == "text":
        return " ".join(str(payload).split())[:160]
    if kind == "step":
        tokens = payload.get("tokens") or {}
        return (f"step: +{_as_int(tokens.get('input'))} in / "
                f"+{_as_int(tokens.get('output'))} out")
    if kind == "error":
        return f"error: {str(payload)[:160]}"
    return f"{kind}: {str(payload)[:120]}"