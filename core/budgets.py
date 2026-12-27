"""Resource-budget limits and accounting helpers.

Budgets are per agent run. Global limits come from config.json; a thread may
store smaller overrides in its sessions.json entry. Invalid or missing thread
overrides are ignored — they can never disable a global hard cap.

Usage is enforced at backend event boundaries. This is a protective limit,
not a sandbox: a backend can overshoot a reported usage limit before the next
event, and tool side effects may already have happened. Reported step usage is
summed; a backend that reports cumulative rather than per-step values can cause
an earlier stop (fail-closed).
"""
import math

LIMIT_NAMES = ("cost", "tokens", "tools")


def normalize_limit(name, value):
    """Return a positive enabled limit, or None for a disabled limit.

    cost accepts positive finite numbers (including numeric strings);
    tokens/tools accept positive integers or decimal integer strings.
    Booleans, zero, negative values, NaN and infinity are rejected.
    """
    if name not in LIMIT_NAMES:
        raise ValueError(f"unknown budget limit {name!r}")
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} budget must be a positive number")
    if name == "cost":
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("cost budget must be a positive number")
        if not math.isfinite(number) or number <= 0:
            raise ValueError("cost budget must be a positive finite number")
        return number
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        raise ValueError(f"{name} budget must be a positive integer")
    if number <= 0:
        raise ValueError(f"{name} budget must be a positive integer")
    return number


def normalize_limits(limits):
    """Normalize a mapping, returning only enabled limits."""
    if limits is None:
        return {}
    if not isinstance(limits, dict):
        raise ValueError("budget limits must be an object")
    out = {}
    for name in LIMIT_NAMES:
        if name not in limits:
            continue
        value = normalize_limit(name, limits[name])
        if value is not None:
            out[name] = value
    return out


def global_limits():
    """Read the current global hard caps from core.config."""
    # Lazy import avoids a config <-> budgets import cycle during config load.
    from . import config as _config
    return normalize_limits({
        "cost": getattr(_config, "MAX_COST_PER_RUN", None),
        "tokens": getattr(_config, "MAX_TOKENS_PER_RUN", None),
        "tools": getattr(_config, "MAX_TOOL_CALLS_PER_RUN", None),
    })


def thread_overrides(info):
    """Return valid per-thread overrides from a sessions.json entry.

    Malformed stored values are ignored. Global caps are applied separately
    by effective_limits(), so a corrupt override cannot widen a limit.
    """
    if not isinstance(info, dict) or not isinstance(info.get("budget"), dict):
        return {}
    out = {}
    for name in LIMIT_NAMES:
        if name not in info["budget"]:
            continue
        try:
            value = normalize_limit(name, info["budget"][name])
        except ValueError:
            continue
        if value is not None:
            out[name] = value
    return out


def effective_limits(thread_info=None, globals_=None):
    """Combine global hard caps with a thread's smaller overrides."""
    globals_ = global_limits() if globals_ is None else normalize_limits(globals_)
    overrides = thread_overrides(thread_info)
    out = {}
    for name in LIMIT_NAMES:
        global_value = globals_.get(name)
        thread_value = overrides.get(name)
        if global_value is not None and thread_value is not None:
            out[name] = min(global_value, thread_value)
        elif global_value is not None:
            out[name] = global_value
        elif thread_value is not None:
            out[name] = thread_value
    return out


def _raw_usage(state):
    """Return validated numeric usage, or None for malformed backend data."""
    try:
        cost = float(getattr(state, "cost", 0.0) or 0.0)
        tokens_in = int(getattr(state, "tokens_in", 0) or 0)
        tokens_out = int(getattr(state, "tokens_out", 0) or 0)
        tools = int(getattr(state, "tool_calls", 0) or 0)
    except (TypeError, ValueError, OverflowError):
        return None
    if (not math.isfinite(cost) or cost < 0 or tokens_in < 0
            or tokens_out < 0 or tools < 0):
        return None
    return {"cost": cost, "tokens": tokens_in + tokens_out, "tools": tools,
            "input": tokens_in, "output": tokens_out}


def usage(state):
    """Return normalized current usage for a RunState-like object.

    Invalid values are displayed as zero; exceeded() separately reports them
    as a budget failure so malformed usage cannot silently bypass a limit.
    """
    return _raw_usage(state) or {
        "cost": 0.0, "tokens": 0, "tools": 0, "input": 0, "output": 0}


def missing_usage(state):
    """Return enabled resources whose usage was not completely reported."""
    limits = getattr(state, "limits", None) or {}
    reported = getattr(state, "usage_reported", None) or {}
    return [name for name in ("cost", "tokens")
            if name in limits and not reported.get(name, False)]


def exceeded(state):
    """Return a human-readable reason when a limit is strictly exceeded."""
    limits = getattr(state, "limits", None) or {}
    if getattr(state, "usage_invalid", False):
        return "invalid resource usage reported by backend"
    current = _raw_usage(state)
    if current is None:
        return "invalid resource usage reported by backend"
    reasons = []
    cost_limit = limits.get("cost")
    if cost_limit is not None and current["cost"] > cost_limit:
        reasons.append(
            f"cost budget exceeded (${current['cost']:.4f} > ${cost_limit:.4f})")
    token_limit = limits.get("tokens")
    if token_limit is not None and current["tokens"] > token_limit:
        reasons.append(
            f"token budget exceeded ({current['tokens']:,} > {token_limit:,} total tokens)")
    tool_limit = limits.get("tools")
    if tool_limit is not None and current["tools"] > tool_limit:
        reasons.append(
            f"tool-call budget exceeded ({current['tools']} > {tool_limit})")
    return "; ".join(reasons)


def usage_text(state):
    """Compact ASCII usage summary for email replies and /status."""
    current = usage(state)
    return (f"cost ${current['cost']:.4f} | tokens {current['tokens']:,} "
            f"({current['input']:,} in / {current['output']:,} out) | "
            f"tool calls {current['tools']}")


def format_limit(name, value):
    """Format one limit for human-readable command/status output."""
    if value is None:
        return "off"
    if name == "cost":
        return f"${value:,.4f}".rstrip("0").rstrip(".")
    return f"{value:,}"
