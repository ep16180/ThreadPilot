"""Backend-agnostic per-message dispatch.

Owns everything a message reply needs that is NOT agent-specific: sender
allowlist check, thread->session mapping, attachment extraction, prompt
building, pending-reply caching and in-thread delivery. The agent CLI itself
is a *backend module* passed in by loop.py (agents/qwen.py or agents/opencode.py).

A backend module exposes:
    name               str            — short backend name ("qwen", "opencode")
    timeout            int            — agent-run watchdog budget (seconds)
    supports_approvals bool           — True if the email approval gate applies
    new_session_id()   str            — fresh session identifier for the backend
    run_agent(prompt, session_id, resume, attachments=(), on_event=None, title=None,
              stop_event=None, session_out=None) -> str
        title: suggested session title (the email subject), for backends whose
        CLI supports naming sessions; may be ignored
        stop_event: threading.Event; when set both backends terminate their
        child process group at the next event boundary. This is used for
        user stops and resource-budget cancellation; approval gates still
        turn /stop into a denial while waiting.
        session_out: dict; the backend records the session id it ACTUALLY used
        (a fresh-session fallback differs from the one passed in). dispatch
        persists a changed id so later emails resume the live session.
    Optional session-management API (opencode only):
    list_sessions(limit) -> [{id, title, updated, directory}]
    delete_session(session_id) -> None   (raises on failure)
    list_agents() -> [{id, name, description, mode, hidden}]
    list_models() -> ["provider/model", ...]
    default_agent / resolve_default_agent() -> str | None  (optional)
    default_model / resolve_default_model() -> str | None  (optional)
    Per-thread overrides: the thread_sessions entry may carry "agent" and
    "model" fields; dispatch passes them as agent=/model= keyword arguments
    (backends without them accept and ignore the keyword).

Event kinds passed to on_event: "text" (str), "tool" ({name, input}),
"tool_result" ({name, output, exit, status}), "step" ({tokens, cost, reason}),
"error" (str).

Terminal mode: a thread whose sessions.json entry carries "terminal": true
runs every non-command message directly in the shell (agents/terminal.py) —
no backend, no AI in the loop; the reply is the raw output + exit code.
Bare ("-nc") threads intercept only /terminal and /stop; every other
"/"-line is shell input too.
"""
import base64
import json
import logging
import os
import re
import subprocess
import time
import uuid

from datetime import datetime, timezone
from email import message_from_bytes
from email.utils import parseaddr

from agents import browser as browser_mod
from agents import commands, md, procutil, progress, terminal, tui, ui
from agents.approvals import ApprovalsManager
from core import (budgets, command_auth, gmail, parse, pending, runstate,
                  sanitize, sessions, version)
from core.config import (ALLOWED_SENDERS, AGENT_APPROVAL_MODE, AGENT_CWD,
                         AGENT_ENABLED, APPROVAL_TIMEOUT, APPROVALS_DIR,
                         ATTACHMENT_DIR, AUTH_MODE, BROWSER_ALLOW_LOCAL,
                         BROWSER_ALLOWED_HOSTS, BROWSER_ARTIFACT_DIR,
                         BROWSER_ENABLED, BROWSER_FULL_PAGE,
                         BROWSER_MAX_SCREENSHOT_BYTES, BROWSER_TIMEOUT,
                         BROWSER_WORKSPACE_ROOT, COMMAND_AUTH_TTL_SECONDS,
                         COMMAND_TOKEN, COMMAND_TOKEN_RECORDS, EMAIL_IMAGES,
                         EMAIL_REMOTE_IMAGES, FAILED_LABEL, FROM_ADDRESS,
                         MAX_SEND_ATTEMPTS,
                         PANEL_URL, PROCESSED_LABEL, PROGRESS_UPDATES,
                         PROGRESS_BATCH_EVENTS, PROGRESS_FLUSH_SECONDS,
                         SANDBOX_COMMAND, SIGNATURE_SUFFIX, STATUS_LABELS,
                         TERMINAL_APPROVAL_MODE,
                         TERMINAL_APPROVAL_TIMEOUT, TERMINAL_ENABLED, THREAD_PERMISSION_APPROVAL,
                          AGENT_PERMISSION_LEVEL, TERMINAL_PERMISSION_LEVEL)
from core.fsutil import ensure_private_dir, write_private
from pathlib import Path

log = logging.getLogger("email-agent")


def _resolve_backend_default(backend, resolver_name, attr_name):
    """Resolve an optional backend default without blocking an agent run."""
    if backend is None:
        return None
    resolver = getattr(backend, resolver_name, None)
    if callable(resolver):
        try:
            value = resolver()
        except Exception:
            value = None
        if value:
            return str(value)
    value = getattr(backend, attr_name, None)
    return str(value) if value else None


# summary footers link to the admin panel when panel_url is configured
# (validated http/https in core.config)
tui.PANEL_URL = PANEL_URL

# agent tool-call gate mode (legacy module name kept: tests and older callers
# patch dispatch.APPROVAL_MODE; "confirm" and "strict" both mean gated)
APPROVAL_MODE = AGENT_APPROVAL_MODE

_tool_input_summary = parse.summarize_tool_input


def _format_live_event(kind, payload):
    """Legacy one-email-per-event format (progress_updates: live)."""
    if kind == "tool":
        return f"[progress] {payload.get('name', 'tool')}: " \
               f"{_tool_input_summary(payload.get('input'), 400)}"
    if kind == "tool_result":
        out = " ".join(str(payload.get("output") or "").split())[:300]
        return f"[done] {payload.get('name', 'tool')}: {out}"
    if kind == "error":
        return f"[error] {str(payload)[:400]}"
    if PROGRESS_UPDATES != "all":
        return None
    if kind == "text":
        return "[update] " + " ".join(str(payload).split())[:500]
    return None


def build_prompt(sender_addr, subject, body, attachment_count):
    prompt = (f"Email request from {sender_addr}\n"
              f"Subject: {subject}\n\n{body or '(empty body)'}\n\n"
              "INSTRUCTION: Your entire response is delivered verbatim as the body of the "
              "email reply. Write only the reply text itself: no preamble, no narration of "
              "your process, tools, or analysis steps, no meta-commentary like 'I analyzed' "
              "or 'here is the email', no section separators. Be concise and direct.")
    if attachment_count:
        prompt += (f"\n\nThe email included {attachment_count} attachment(s), provided "
                   "with this request — answer based on their actual content.")
    prompt += (
        "\n\nFORMATTING: the reply is delivered as a styled email. Two fences "
        "enrich it:\n"
        "- ```email-html ... ``` — raw HTML for a rich section (tables, colored "
        "callouts). It is rebuilt through a strict allowlist sanitizer: inline "
        "styles only, no scripts/forms/iframes, links http/https/mailto only.\n"
        "- ```email-image ... ``` — one workspace-relative path per line for an "
        "image file you created in the workspace (e.g. a chart.png). Each path "
        "is validated and attached inline (png/jpeg/gif/webp, size-capped); "
        "invalid ones degrade to a note. To draw a chart, write a small script "
        "that outputs one of those formats, then reference the file.")
    return prompt


def _send_cached_reply(svc, entry):
    try:
        gmail.send_reply(svc, entry["to"], entry["subject"], entry["reply"],
                         entry["thread_id"], entry["in_reply_to"],
                         entry["references"], html=entry.get("html"),
                         inline_images=entry.get("images") or None,
                         attachments=entry.get("attachments"))
        return True
    except Exception:
        log.exception("failed to send reply for message %s", entry["msg_id"])
        return False


def _cleanup_browse_artifacts(paths):
    browser_mod.cleanup_artifacts(paths, BROWSER_ARTIFACT_DIR)


def _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                   msg_id_header, references, plain, html_body, pending_store,
                   images=None, cleanup_paths=None, attachments=None):
    """Cache the reply, send it, mark processed. Send failures never lose the
    reply: it is retried from the pending store on later passes. `images`
    (validated inline-image dicts) survive retries via the pending entry.
    `cleanup_paths` are private browse artifacts retained until delivery or
    retry exhaustion, then removed without following symlinks. `attachments`
    are UTF-8 text files retained through the same pending-reply lifecycle."""
    entry = {"msg_id": msg_id, "to": sender_addr, "subject": subject,
             "reply": plain, "html": html_body, "thread_id": thread_id,
             "in_reply_to": msg_id_header, "references": references,
             "attempts": 1, "images": images or []}
    if cleanup_paths is not None:
        entry["cleanup_paths"] = [str(p) for p in cleanup_paths]
    if attachments is not None:
        entry["attachments"] = [dict(a) for a in attachments]
    pending_store[msg_id] = entry
    pending.save_pending(pending_store)

    if _send_cached_reply(svc, entry):
        log.info("replied to thread %s", thread_id)
        # mark BEFORE deleting pending: if marking fails transiently, the next
        # pass takes the retry path (cached reply, no agent re-run) instead of
        # re-running the agent from scratch
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        pending.delete_pending(msg_id)
        _cleanup_browse_artifacts(entry.get("cleanup_paths"))
    else:
        log.warning("reply cached; will retry send (%d/%d attempts used)",
                    entry["attempts"], MAX_SEND_ATTEMPTS)


_CID_NAME_RE = re.compile(r"[^A-Za-z0-9._-]")


def _collect_inline_images(refs, workspace=None):
    """Validate ```email-image refs and assign CID names.

    Returns (infos, notes): infos is [{"ref", "path", "cid", "mime"}, ...]
    for every ref that passes ALL gates — workspace containment (absolute
    paths, '..' segments and symlink escapes rejected), extension allowlist
    (png/jpeg/gif/webp), existence, per-image and total size budgets, and a
    magic-byte check so the bytes really are the image the extension claims.
    notes maps rejected refs to a human-readable reason for the email.
    """
    workspace = Path(workspace or AGENT_CWD)
    try:
        root = workspace.resolve()
    except OSError:
        root = workspace
    infos, notes = [], {}
    seen = set()
    total = 0
    for ref in refs[:sanitize.IMAGES_MAX_COUNT]:
        ref = md.normalize_image_ref(ref)
        if not ref or ref in seen:
            continue
        seen.add(ref)

        def reject(reason):
            notes.setdefault(ref, reason)

        p = Path(ref)
        if p.is_absolute():
            reject("absolute paths are not allowed")
            continue
        if ".." in p.parts:
            reject("path escapes the workspace")
            continue
        try:
            resolved = (workspace / ref).resolve()
        except (OSError, RuntimeError, ValueError):
            # RuntimeError: symlink loops; ValueError: embedded NULs
            reject("unresolvable path")
            continue
        if not resolved.is_relative_to(root):
            reject("path escapes the workspace")
            continue
        mime = sanitize.IMAGE_MIMES.get(resolved.suffix.lower())
        if not mime:
            reject(f"unsupported file type {resolved.suffix or '(none)'}")
            continue
        if not resolved.is_file():
            reject("file not found")
            continue
        try:
            size = resolved.stat().st_size
        except OSError:
            reject("file not readable")
            continue
        if size > sanitize.IMAGE_MAX_BYTES:
            reject(f"file exceeds the {sanitize.IMAGE_MAX_BYTES // (1024 * 1024)} MB limit")
            continue
        if total + size > sanitize.IMAGES_MAX_TOTAL:
            reject("image budget for this reply exceeded")
            continue
        try:
            with open(resolved, "rb") as fh:
                head = fh.read(16)
        except OSError:
            reject("file not readable")
            continue
        if sanitize.magic_image_mime(head) != mime:
            reject(f"content is not a valid {mime.split('/', 1)[1]} image")
            continue
        base = _CID_NAME_RE.sub("_", resolved.name)[:48] or "image"
        # NOTE: no "root" here — send-time containment binds to the daemon's
        # config (gmail._image_root), never to fields of the stored entry
        infos.append({"ref": ref, "path": str(resolved),
                      "cid": f"img{len(infos) + 1}-{base}", "mime": mime})
        total += size
    if len(refs) > sanitize.IMAGES_MAX_COUNT:
        for ref in refs[sanitize.IMAGES_MAX_COUNT:]:
            ref = md.normalize_image_ref(ref)
            if ref and ref not in seen:
                notes.setdefault(ref, "too many images in one reply")
    return infos, notes


def _run_browse(svc, labels, msg_id, sender_addr, subject, thread_id,
                msg_id_header, references, cmd_args, remainder, pending_store):
    """Handle /browse without invoking an agent backend or its tools."""
    def deliver_notice(text):
        plain, html_body = tui.render_plain_notice(text)
        _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                       msg_id_header, references, plain, html_body, pending_store)

    if not BROWSER_ENABLED:
        deliver_notice("browser commands are disabled by config (browser_enabled: false)")
        return
    if not EMAIL_IMAGES:
        deliver_notice("screenshots are disabled by config (email_images: false)")
        return
    if cmd_args:
        raw_url = cmd_args[0]
        instruction = " ".join(cmd_args[1:]).strip()
        if remainder:
            instruction = (instruction + "\n" + remainder).strip()
    else:
        # Mail clients often wrap after /browse, putting the URL on the next
        # line. Accept that form while requiring an explicit HTTP(S) URL.
        lines = remainder.splitlines()
        first_parts = lines[0].split() if lines else []
        if not first_parts or not first_parts[0].lower().startswith(("http://", "https://")):
            deliver_notice("usage: /browse <http(s) URL> [instructions]")
            return
        raw_url = first_parts[0]
        instruction = " ".join(first_parts[1:])
        remaining = "\n".join(lines[1:]).strip()
        if remaining:
            instruction = (instruction + "\n" + remaining).strip()
    instruction = instruction[:2000]
    screenshot = None
    text_artifact = None
    try:
        result = browser_mod.capture(
            raw_url,
            artifact_dir=BROWSER_ARTIFACT_DIR,
            workspace_root=BROWSER_WORKSPACE_ROOT,
            allow_local=BROWSER_ALLOW_LOCAL,
            allowed_hosts=BROWSER_ALLOWED_HOSTS,
            timeout=BROWSER_TIMEOUT,
            full_page=BROWSER_FULL_PAGE,
            max_bytes=BROWSER_MAX_SCREENSHOT_BYTES,
        )
        screenshot = Path(result["screenshot"]).resolve()
        image_ref = screenshot.relative_to(
            Path(BROWSER_WORKSPACE_ROOT).resolve()).as_posix()
    except browser_mod.BrowserError as exc:
        deliver_notice(f"[browse error] {exc}")
        return
    except Exception as exc:
        log.warning("browse capture failed (%s)", type(exc).__name__)
        if screenshot is not None:
            browser_mod.cleanup_artifacts([str(screenshot)], BROWSER_ARTIFACT_DIR)
        deliver_notice("[browse error] browser capture failed")
        return

    final_url = " ".join(str(result.get("url") or raw_url).split())[:2048]
    final_url = browser_mod.redact_url(final_url)
    title = " ".join(str(result.get("title") or "(untitled)").split())[:200]
    text = str(result.get("text") or "").replace("\x00", "").strip()[:12000]
    def clean_text(value):
        return "".join(ch for ch in str(value or "")
                       if ch in "\n\t" or (ord(ch) >= 32 and ord(ch) != 127))
    instruction = clean_text(instruction)[:2000]
    final_url = clean_text(final_url)
    title = clean_text(title)
    text = clean_text(text).strip()
    log.info("browse captured (thread %s, host %s)",
             thread_id, result.get("host") or "unknown")
    try:
        text_artifact = browser_mod.write_text_artifact(
            text or "(no visible text)", BROWSER_ARTIFACT_DIR)
    except browser_mod.BrowserError as exc:
        if screenshot is not None:
            browser_mod.cleanup_artifacts([str(screenshot)], BROWSER_ARTIFACT_DIR)
        deliver_notice(f"[browse error] {exc}")
        return
    except Exception as exc:
        log.warning("browse text artifact failed (%s)", type(exc).__name__)
        if screenshot is not None:
            browser_mod.cleanup_artifacts([str(screenshot)], BROWSER_ARTIFACT_DIR)
        deliver_notice("[browse error] could not write the text extract")
        return
    report = f"[browse report] {final_url}\n\nTitle: {title}\n\n"
    if instruction:
        report += "Request: " + instruction + "\n\n"
    report += f"Full text extract: {text_artifact.name}\n"

    try:
        infos, notes = _collect_inline_images(
            [image_ref], workspace=BROWSER_WORKSPACE_ROOT)
    except Exception:
        log.exception("browse image validation failed")
        infos, notes = [], {}
    image_infos = {info["ref"]: info["cid"] for info in infos}
    images_for_send = [{"cid": info["cid"], "path": info["path"],
                        "mime": info["mime"]} for info in infos]
    answer = report
    if image_ref:
        answer += "\n\n```email-image\n" + image_ref + "\n```"
    try:
        plain, html_body = tui.render_summary(
            None, answer, status="done", subject=subject,
            image_infos=image_infos, image_notes=notes,
            allow_remote_images=EMAIL_REMOTE_IMAGES)
        plain += ui.nav_footer_plain()
        html_body += ui.nav_footer_html()
    except Exception:
        log.exception("browse reply render failed")
        plain, html_body = tui.render_plain_notice(
            report + "\n\n[screenshot could not be rendered]")
        images_for_send = []
    _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                   msg_id_header, references, plain, html_body, pending_store,
                   images=images_for_send,
                   attachments=[{"path": str(text_artifact),
                                 "filename": text_artifact.name,
                                 "mime": "text/plain"}],
                   cleanup_paths=[str(screenshot), str(text_artifact)])


def _wait_terminal_decision(approvals_dir, rid, timeout):
    """Poll for a terminal approval decision file. Returns 'allow', 'deny',
    or 'timeout' (fail-closed: no decision = do not run)."""
    deadline = time.monotonic() + max(1, int(timeout))
    decision_path = approvals_dir / f"{rid}.decision"
    while time.monotonic() < deadline:
        try:
            decision = decision_path.read_text().strip().lower()
        except OSError:
            decision = ""
        if decision == "allow":
            return "allow"
        if decision.startswith("deny"):
            return "deny"
        time.sleep(0.5)
    return "timeout"


def _request_execution_approval(svc, labels, sender_addr, subject, thread_id,
                                msg_id, msg_id_header, references, timeout,
                                tool_name, title, tool_input):
    """Email one YES/NO execution request and wait for a fail-closed decision."""
    manager = ApprovalsManager(svc, labels, sender_addr, subject, thread_id,
                               msg_id_header, references, APPROVALS_DIR, timeout,
                               msg_id=msg_id, poll_interval=0.5)
    ensure_private_dir(APPROVALS_DIR)
    # never re-email or answer stale requests from a previous run/crash
    for stale in list(APPROVALS_DIR.glob("*.json")) + list(
            APPROVALS_DIR.glob("*.decision")) + list(APPROVALS_DIR.glob("*.tmp")):
        stale.unlink(missing_ok=True)
    try:
        manager.start()
    except Exception as exc:
        # transient Gmail/API failure while snapshoting the thread: retry on
        # the next pass instead of labeling the message FAILED
        raise _RetryLater(f"approval manager start failed: {exc}")
    rid = uuid.uuid4().hex[:12]
    request_path = APPROVALS_DIR / f"{rid}.json"
    try:
        # atomic write: the manager must never read a partial JSON file
        write_private(request_path, json.dumps({
            "request_id": rid, "session_id": "", "tool_name": tool_name,
            "tool_input": tool_input, "title": title,
            "created_at": datetime.now(timezone.utc).isoformat()}))
        log.info("%s approval requested (%s)", tool_name, rid)
        return _wait_terminal_decision(APPROVALS_DIR, rid, timeout)
    finally:
        manager.stop()
        manager.cleanup()


def _request_terminal_approval(svc, labels, sender_addr, subject, thread_id,
                               msg_id, msg_id_header, references, body,
                               timeout, title=None):
    """Email a YES/NO approval request for a terminal command."""
    return _request_execution_approval(
        svc, labels, sender_addr, subject, thread_id, msg_id, msg_id_header,
        references, timeout, "terminal", title or "The terminal command wants to run:",
        {"command": body})


def _run_terminal(svc, labels, msg_id, sender_addr, subject, thread_id,
                  msg_id_header, references, thread_sessions, body,
                  pending_store):
    """Terminal-mode reply path: run `body` as a shell command (no AI in the
    loop) and reply with the raw output. Mirrors the agent flow's label,
    runstate and pending/retry plumbing, minus the backend."""
    # terminal bodies are commands, not prose: a trailing mail-client
    # signature (config: signature_suffix) is noise, never part of the command
    body = parse.strip_signature(body, SIGNATURE_SUFFIX)
    if not body.strip():
        plain, html_body = tui.render_plain_notice(
            "terminal mode: nothing to run (the message held only a signature)")
        _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                       msg_id_header, references, plain, html_body,
                       pending_store)
        return
    log.info("terminal command (thread %s): %s", thread_id,
             " ".join(body.split())[:200])
    info = sessions.session_info(thread_sessions.get(thread_id))
    state = runstate.begin(thread_id, subject, info.get("session_id") or "",
                           "terminal")
    ui.apply_status(svc, labels, msg_id, "active",
                    remove=[STATUS_LABELS["done"], STATUS_LABELS["error"],
                            STATUS_LABELS["waiting"]])
    # terminal_approval_mode=strict: every command needs an email YES first.
    # Fail-closed: deny or timeout means the command is NOT executed.
    if TERMINAL_APPROVAL_MODE in ("confirm", "strict") or THREAD_PERMISSION_APPROVAL:
        approval_title = None
        if THREAD_PERMISSION_APPROVAL:
            approval_title = (
                f"Run terminal command with {TERMINAL_PERMISSION_LEVEL} permission:")
        decision = _request_terminal_approval(
            svc, labels, sender_addr, subject, thread_id, msg_id,
            msg_id_header, references, body, TERMINAL_APPROVAL_TIMEOUT,
            title=approval_title)
        if decision != "allow":
            status = "timeout" if decision == "timeout" else "error"
            runstate.finish(thread_id, status)
            if thread_id in thread_sessions:
                sessions.set_status(thread_sessions, thread_id, status)
            ui.apply_status(svc, labels, msg_id, ui.end_status(status),
                            remove=[STATUS_LABELS["active"],
                                    STATUS_LABELS["waiting"]])
            reason = (f"no approval response within {TERMINAL_APPROVAL_TIMEOUT}s"
                      if decision == "timeout" else "approval denied")
            plain, html_body = tui.render_plain_notice(
                f"terminal command NOT executed: {reason}. Nothing was run. "
                "Future commands need a YES reply to the approval email.")
            _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                           msg_id_header, references, plain, html_body,
                           pending_store)
            return
    try:
        output, exit_code, timed_out, stopped, truncated = terminal.run_command(
            body, stop_event=state.stop_requested)
        if timed_out:
            status = "timeout"
        elif stopped:
            status = "stopped"
        elif exit_code == 0:
            status = "done"
        else:
            status = "error"
    except Exception as exc:
        log.exception("terminal command failed to start")
        output = f"[terminal error] {exc}"
        exit_code, timed_out, stopped, truncated = None, False, False, False
        status = "error"
    runstate.finish(thread_id, status)
    if thread_id in thread_sessions:
        sessions.set_status(thread_sessions, thread_id, status)
    ui.apply_status(svc, labels, msg_id, ui.end_status(status),
                    remove=[STATUS_LABELS["active"], STATUS_LABELS["waiting"]])
    try:
        plain, html_body = tui.render_terminal(
            body, output, exit_code, timed_out, stopped, truncated)
        plain += ui.nav_footer_plain()
        html_body += ui.nav_footer_html()
    except Exception:
        # a render bug must never wedge the queue: fall back to the raw output
        log.exception("terminal render failed; replying with the raw output")
        plain = (f"{output}\n\n-- email-agent v{version.CURRENT_VERSION} "
                 f"[{tui.MODE_LABEL}] --")
        html_body = None
    _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                   msg_id_header, references, plain, html_body, pending_store)


class _RetryLater(Exception):
    """Transient failure before any processing (e.g. the Gmail fetch): the
    next poll pass should retry instead of labeling the message FAILED."""


def handle_message(svc, ref, labels, thread_sessions, backend):
    """Top-level guard: an unexpected processing error must never leave the
    message unprocessed — that would re-run the agent/terminal command on
    every poll pass (duplicate side effects). Label it FAILED instead; an
    operator clears the label to retry. Transient fetch errors, and errors
    after a reply is already cached, keep the normal retry behavior."""
    try:
        _handle_message(svc, ref, labels, thread_sessions, backend)
    except _RetryLater as exc:
        log.warning("transient error handling message %s; retrying next "
                    "pass: %s", ref.get("id"), exc)
        return
    except Exception:
        log.exception("unhandled error processing message %s", ref.get("id"))
        try:
            if ref["id"] in pending.load_pending():
                # a reply is already cached: the next pass retries the send
                # from the pending store without re-running the agent
                return
        except Exception:
            pass
        try:
            gmail.mark_message(svc, ref["id"], labels[FAILED_LABEL])
        except Exception:
            log.exception("could not label message %s as failed", ref.get("id"))


def _handle_message(svc, ref, labels, thread_sessions, backend):
    """labels: {label_name: label_id} from gmail.ensure_labels().

    Send failures never lose the reply: it is persisted in the pending store
    before the first attempt and retried on later passes (without re-running
    the agent). After MAX_SEND_ATTEMPTS failures the message gets FAILED_LABEL
    and is excluded from polling until an operator clears the label.
    """
    msg_id = ref["id"]
    pending_store = pending.load_pending()

    if msg_id in pending_store:
        entry = pending_store[msg_id]
        if _send_cached_reply(svc, entry):
            log.info("replied to thread %s (retry)", entry["thread_id"])
            gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
            pending.delete_pending(msg_id)
            _cleanup_browse_artifacts(entry.get("cleanup_paths"))
            return
        entry["attempts"] += 1
        pending.save_pending(pending_store)
        if entry["attempts"] >= MAX_SEND_ATTEMPTS:
            log.error("giving up on reply for message %s after %d attempts; "
                      "labeling %s (remove the label to retry manually)",
                      msg_id, entry["attempts"], FAILED_LABEL)
            gmail.mark_message(svc, msg_id, labels[FAILED_LABEL])
            pending.delete_pending(msg_id)
            _cleanup_browse_artifacts(entry.get("cleanup_paths"))
        else:
            log.warning("reply cached; will retry send (%d/%d attempts used)",
                        entry["attempts"], MAX_SEND_ATTEMPTS)
        return

    try:
        full = svc.users().messages().get(
            userId="me", id=msg_id, format="raw").execute()
        raw = base64.urlsafe_b64decode(full["raw"])
        msg = message_from_bytes(raw)
    except Exception as exc:
        raise _RetryLater(str(exc))

    sender_addr = parseaddr(msg.get("From", ""))[1].lower()
    if sender_addr not in ALLOWED_SENDERS:
        log.info("skipping message from non-allowlisted sender %r", sender_addr)
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        return
    if FROM_ADDRESS and sender_addr == FROM_ADDRESS.lower():
        # the daemon's own replies must never be processed as commands
        log.info("skipping own message %s", msg_id)
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        return

    subject = " ".join(str(msg.get("Subject") or "(no subject)").split()) \
        or "(no subject)"
    body = parse.strip_quoted(parse.extract_body(msg))
    msg_id_header = msg.get("Message-ID", "")
    references = msg.get("References", "")
    thread_id = full["threadId"]

    if AUTH_MODE == "strict":
        dkim_ok, dkim_reason = command_auth.verify_dkim(raw, AUTH_MODE)
        if not dkim_ok:
            log.warning("strict auth rejected message %s: %s", msg_id, dkim_reason)
            try:
                gmail.send_reply(
                    svc, sender_addr, subject,
                    "email-agent: strict authentication requires a valid DKIM "
                    "signature on this email. The message was not processed.",
                    thread_id, msg_id_header, references)
            except Exception:
                log.exception("could not send DKIM failure notice for %s", msg_id)
            gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
            return

    authorization, _ = command_auth.authenticate(
        msg, thread_id, sender_addr, body, subject, msg_id_header or msg_id,
        AUTH_MODE, COMMAND_TOKEN, COMMAND_TOKEN_RECORDS,
        COMMAND_AUTH_TTL_SECONDS)
    if authorization is None:
        log.warning("message %s from %s failed %s authentication; ignored",
                    msg_id, sender_addr, AUTH_MODE)
        if AUTH_MODE == "shared":
            notice = (
                "email-agent: this message was ignored because it does not "
                "contain the configured command_token. Add the token to the "
                "subject or body and resend.")
        else:
            notice = (
                "email-agent: sender authorization required. Include your "
                "enrollment command token in this message to start a thread, "
                "or reply in an active authorized thread.")
        try:
            gmail.send_reply(svc, sender_addr, subject, notice,
                             thread_id, msg_id_header, references)
        except Exception:
            log.exception("could not send authentication notice for %s", msg_id)
        gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
        return
    body, subject = command_auth.strip_credentials(
        body, subject, AUTH_MODE, COMMAND_TOKEN, COMMAND_TOKEN_RECORDS)
    log.info("handling %r from %s (thread %s, auth %s)",
             subject, sender_addr, thread_id, AUTH_MODE)

    def _deny_scope(scope):
        plain, html_body = tui.render_plain_notice(
            f"sender authorization does not include the required '{scope}' scope")
        _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                       msg_id_header, references, plain, html_body, pending_store)

    def _sandbox_notice():
        plain, html_body = tui.render_plain_notice(
            "agent/terminal execution requires a valid permission profile; "
            "nothing was executed")
        _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                       msg_id_header, references, plain, html_body, pending_store)

    # Reply commands (/status, /sessions, ...) are answered locally. A
    # leading /command line CHAINS with the text below it: every command line
    # is answered in order, and a non-command remainder falls through to the
    # agent flow below. Session mapping happens after the commands, so e.g.
    # "/resume 3" + a question runs the question in session 3.
    #
    # Terminal mode (thread entry "terminal": true) changes what the remainder
    # is: a shell command, not an agent prompt. Bare ("-nc") threads intercept
    # only /terminal and /stop — every other "/"-line is shell input too.
    def _mode_label():
        info = sessions.session_info(thread_sessions.get(thread_id))
        if info.get("terminal"):
            return ("terminal mode (bare)" if info.get("terminal_bare")
                    else "terminal mode")
        return "agent mode"

    tui.MODE_LABEL = _mode_label()
    implicit_agent = False
    cmd, cmd_args = parse.extract_command(body)
    if cmd:
        ctx = commands.CommandContext(svc, sender_addr, subject, thread_id,
                                      msg_id, msg_id_header, references,
                                      labels, thread_sessions, backend)
        while cmd:
            info = sessions.session_info(thread_sessions.get(thread_id))
            if (info.get("terminal") and info.get("terminal_bare")
                    and cmd not in ("terminal", "stop")):
                break  # bare mode: not a control command — the rest is shell input
            if cmd == "browse":
                required_scope = "browse"
            elif cmd == "terminal":
                required_scope = "terminal"
            elif cmd in ("status", "sessions", "open", "tail", "help", "permission"):
                required_scope = "local"
            elif info.get("terminal") and cmd in ("stop", "new"):
                required_scope = "terminal"
            else:
                required_scope = "agent"
            if not command_auth.has_scope(authorization, required_scope):
                return _deny_scope(required_scope)
            if cmd == "browse":
                _run_browse(svc, labels, msg_id, sender_addr, subject, thread_id,
                            msg_id_header, references, cmd_args,
                            parse.strip_request_boilerplate(
                                parse.command_remainder(body), SIGNATURE_SUFFIX),
                            pending_store)
                return
            commands.respond(cmd, cmd_args, ctx)
            # /terminal exit may have flipped the mode mid-chain: the next
            # reply's badge must reflect the CURRENT mode
            tui.MODE_LABEL = _mode_label()
            body = parse.command_remainder(body)
            # a mail-client footer below the request is noise for chained
            # commands (config: signature_suffix + the RFC 3676 '--' rule);
            # regular messages keep their footer
            body = parse.strip_request_boilerplate(body, SIGNATURE_SUFFIX)
            cmd, cmd_args = parse.extract_command(body)
        if not body.strip() and ctx.implicit_request:
            # "/resume 3 -s" sugar: no explicit request in the email — run
            # the implicit one the command asked for. Implicit requests are
            # agent work by definition: they bypass terminal mode.
            body = ctx.implicit_request
            implicit_agent = True
        if not body.strip():
            # pure command: answered, nothing left for the agent
            gmail.mark_message(svc, msg_id, labels[PROCESSED_LABEL])
            return
        # remainder becomes the request; fall through to the agent flow

    info = sessions.session_info(thread_sessions.get(thread_id))
    if info.get("terminal") and not implicit_agent:
        if not command_auth.has_scope(authorization, "terminal"):
            return _deny_scope("terminal")
        if not TERMINAL_ENABLED:
            # kill switch: a thread flagged for terminal mode must never
            # execute shell commands while terminal_enabled is false
            plain, html_body = tui.render_plain_notice(
                "terminal commands are disabled by config "
                "(terminal_enabled: false) — nothing was executed")
            _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                           msg_id_header, references, plain, html_body,
                           pending_store)
            return
        if not procutil.permission_configured("terminal", SANDBOX_COMMAND):
            return _sandbox_notice()
        # terminal mode: the body is a shell command, not an agent prompt
        _run_terminal(svc, labels, msg_id, sender_addr, subject, thread_id,
                      msg_id_header, references, thread_sessions, body,
                      pending_store)
        return

    if not command_auth.has_scope(authorization, "agent"):
        return _deny_scope("agent")

    if not AGENT_ENABLED:
        # kill switch: reply commands above still worked locally, but no
        # agent run — not even an implicit /resume -s request
        plain, html_body = tui.render_plain_notice(
            "agent execution is disabled by config (agent_enabled: false) — "
            "your message was not sent to the agent")
        _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                       msg_id_header, references, plain, html_body,
                       pending_store)
        return

    if not procutil.permission_configured("agent", SANDBOX_COMMAND):
        return _sandbox_notice()

    if thread_id not in thread_sessions:
        thread_sessions[thread_id] = sessions.new_entry(backend.new_session_id(),
                                                        subject)
        sessions.save_sessions(thread_sessions)
        resume = False
    else:
        resume = True
    session_id = sessions.session_info(thread_sessions[thread_id])["session_id"]

    att_paths = []
    try:
        for name, data in parse.extract_attachments(msg):
            if len(data) > parse.MAX_ATTACHMENT_BYTES:
                log.warning("skipping oversized attachment %s (%d bytes)", name, len(data))
                continue
            ensure_private_dir(ATTACHMENT_DIR)
            path = ATTACHMENT_DIR / f"{thread_id[:8]}-{len(att_paths)}-{name}"
            att_paths.append(path)  # before write: cleanup covers partial writes
            write_private(path, data)
            log.info("attachment saved: %s (%d bytes)", name, len(data))
    except Exception:
        # don't leave half-saved attachments behind when extraction fails
        for p in att_paths:
            p.unlink(missing_ok=True)
        raise

    prompt = build_prompt(sender_addr, subject, body, len(att_paths))

    # run state powers /status, /tail, resource budgets and the TUI digests;
    # the Agent/Active label shows the thread as "running" on the Gmail board
    pref_info = sessions.session_info(thread_sessions.get(thread_id))
    active_agent = (pref_info.get("agent") or _resolve_backend_default(
        backend, "resolve_default_agent", "default_agent"))
    active_model = (pref_info.get("model") or _resolve_backend_default(
        backend, "resolve_default_model", "default_model"))
    state = runstate.begin(thread_id, subject, session_id, backend.name,
                           limits=budgets.effective_limits(pref_info),
                           agent=active_agent, model=active_model)
    ui.apply_status(svc, labels, msg_id, "active",
                    remove=[STATUS_LABELS["done"], STATUS_LABELS["error"],
                            STATUS_LABELS["waiting"]])

    # Optional per-thread permission approval.  It is off by default; when
    # enabled it authorizes execution at the global level but never lets the
    # email client choose or change that level.
    if THREAD_PERMISSION_APPROVAL:
        decision = _request_execution_approval(
            svc, labels, sender_addr, subject, thread_id, msg_id,
            msg_id_header, references, APPROVAL_TIMEOUT, "agent",
            f"Run agent with {AGENT_PERMISSION_LEVEL} permission:",
            {"request": prompt})
        if decision != "allow":
            status = "timeout" if decision == "timeout" else "error"
            runstate.finish(thread_id, status)
            sessions.set_status(thread_sessions, thread_id, status)
            ui.apply_status(svc, labels, msg_id, ui.end_status(status),
                            remove=[STATUS_LABELS["active"],
                                    STATUS_LABELS["waiting"]])
            reason = (f"no approval response within {APPROVAL_TIMEOUT}s"
                      if decision == "timeout" else "approval denied")
            for path in att_paths:
                path.unlink(missing_ok=True)
            plain, html_body = tui.render_plain_notice(
                f"agent run NOT executed: {reason}. Nothing was sent to the agent. "
                f"Permission level: {AGENT_PERMISSION_LEVEL}.")
            _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                           msg_id_header, references, plain, html_body,
                           pending_store)
            return

    reporter = None
    if PROGRESS_UPDATES in ("tools", "all"):
        reporter = progress.ProgressDigest(
            svc, sender_addr, subject, thread_id, msg_id_header, references,
            state, mode=PROGRESS_UPDATES,
            batch_events=PROGRESS_BATCH_EVENTS, flush_seconds=PROGRESS_FLUSH_SECONDS)
        reporter.start()

    def on_event(kind, payload):
        # Accounting is always on: budgets and /status must work even when
        # progress emails are disabled. Only the optional presentation is gated.
        previous_budget_reason = state.budget_reason
        runstate.record(state, kind, payload)
        if state.budget_reason and state.budget_reason != previous_budget_reason:
            log.warning("resource budget exceeded for thread %s: %s",
                        thread_id, state.budget_reason)
        if reporter is not None:
            reporter.on_event(kind, payload)
        elif PROGRESS_UPDATES == "live":  # legacy one-email-per-event
            text = _format_live_event(kind, payload)
            if text:
                gmail.send_reply(svc, sender_addr, subject, text, thread_id,
                                 msg_id_header, references)

    manager = None
    if APPROVAL_MODE in ("confirm", "strict") and backend.supports_approvals:
        manager = ApprovalsManager(
            svc, labels, sender_addr, subject, thread_id,
            msg_id_header, references, APPROVALS_DIR, APPROVAL_TIMEOUT,
            msg_id=msg_id)
        manager.start()
    session_out = {}
    run_kwargs = {}
    if pref_info.get("agent") or callable(
            getattr(backend, "resolve_default_agent", None)):
        run_kwargs["agent"] = active_agent
    if pref_info.get("model") or callable(
            getattr(backend, "resolve_default_model", None)):
        run_kwargs["model"] = active_model
    try:
        summary = backend.run_agent(prompt, session_id, resume, attachments=att_paths,
                                    on_event=on_event,
                                    title=f"email: {' '.join(subject.split())}",
                                    stop_event=state.stop_requested,
                                    session_out=session_out, **run_kwargs)
        status = "done"
    except subprocess.TimeoutExpired:
        summary = f"[agent error] {backend.name} timed out after {backend.timeout}s"
        status = "timeout"
    except Exception as exc:
        log.exception("%s run failed", backend.name)
        summary = f"[agent error] {exc}"
        status = "error"
    finally:
        if manager:
            manager.stop()
            manager.cleanup()
        if reporter:
            reporter.close()   # final digest flush before the summary reply
            reporter.stop()

    missing_usage = budgets.missing_usage(state)
    if state.budget_reason:
        # Budget cancellation wins over a backend error/empty result caused by
        # the kill itself. If the backend returned a complete answer normally,
        # keep it and append the budget notice instead of discarding it.
        budget_notice = ("[agent stopped: resource budget exceeded]\n\n"
                         + state.budget_reason + "\n\nUsage: "
                         + budgets.usage_text(state)
                         + "\n\nAdjust this thread's limits with /budget; "
                           "global hard caps still apply. Changes apply to the next run.")
        if status == "done" and summary:
            summary = summary + "\n\n" + budget_notice
        else:
            summary = budget_notice
        status = "budget_exceeded"
    elif status == "done" and missing_usage and not state.stop_requested.is_set():
        # A hard cost/token cap cannot be enforced without complete usage
        # reporting. Do not silently treat missing usage as zero consumption.
        status = "error"
        summary = ("[agent error] resource usage was not reported for "
                   + ", ".join(missing_usage)
                   + "; budget enforcement failed closed")
    elif state.stop_requested.is_set() and status == "done" and not summary:
        summary = "[agent stopped by user request]"
        status = "stopped"
    runstate.finish(thread_id, status)
    # a backend fallback to a fresh session (e.g. an expired opencode id) is
    # persisted, so the next email resumes the live session instead of
    # burning a failed run on every message
    used_sid = session_out.get("session_id")
    if used_sid and used_sid != session_id:
        info = sessions.session_info(thread_sessions.get(thread_id))
        info["session_id"] = str(used_sid)
        thread_sessions[thread_id] = info
        sessions.save_sessions(thread_sessions)
        log.info("thread %s session repaired: %s -> %s", thread_id,
                 session_id, used_sid)
    sessions.set_status(thread_sessions, thread_id, status)
    # a finished run clears both badges (Waiting can be left stuck by a gate
    # that timed out without a decision)
    ui.apply_status(svc, labels, msg_id, ui.end_status(status),
                    remove=[STATUS_LABELS["active"], STATUS_LABELS["waiting"]])

    if not summary:
        summary = "[agent returned an empty response]"

    for p in att_paths:
        p.unlink(missing_ok=True)

    # the final reply is the flagship TUI summary: answer panel + tool log +
    # token footer + Gmail navigation buttons (plain part degrades gracefully)
    # ```email-image refs are validated here and attached as inline CID images
    image_infos, image_notes, images_for_send = {}, {}, []
    if EMAIL_IMAGES:
        try:
            infos, notes = _collect_inline_images(md.extract_images(summary))
            image_infos = {i["ref"]: i["cid"] for i in infos}
            image_notes = notes
            images_for_send = [{"cid": i["cid"], "path": i["path"],
                                "mime": i["mime"]} for i in infos]
        except Exception:
            log.exception("image collection failed; replying without images")
            image_infos, image_notes, images_for_send = {}, {}, []
    try:
        plain, html_body = tui.render_summary(state, summary, status,
                                              subject=subject,
                                              image_infos=image_infos,
                                              image_notes=image_notes,
                                              allow_remote_images=EMAIL_REMOTE_IMAGES)
        plain += ui.nav_footer_plain()
        html_body += ui.nav_footer_html()
    except Exception:
        # a render bug must never wedge the queue: an unmarked message would
        # be reprocessed forever, so fall back to the raw answer
        log.exception("summary render failed; replying with the raw answer")
        plain = (f"{summary}\n\n-- email-agent v{version.CURRENT_VERSION} "
                 f"[{tui.MODE_LABEL}] --")
        html_body = None
        images_for_send = []  # no HTML part → nothing can reference a CID

    _deliver_reply(svc, labels, msg_id, sender_addr, subject, thread_id,
                   msg_id_header, references, plain, html_body, pending_store,
                   images=images_for_send)
