"""Gmail API layer: service construction, labels, fetch, in-thread reply, marking."""
import base64
import logging
import os
import re
import stat
import threading
from pathlib import Path

from email.encoders import encode_base64
from email.message import EmailMessage
from email.mime.base import MIMEBase
from email.utils import formatdate, make_msgid
from googleapiclient.discovery import build

from . import authorizations, sanitize
from .auth import get_credentials
from .config import (ALLOWED_SENDERS, AGENT_CWD, AUTH_MODE, COMMAND_TOKEN_RECORDS,
                     FAILED_LABEL, FROM_ADDRESS, LABEL_COLORS,
                     MAX_MESSAGES_PER_PASS, PROCESSED_LABEL, SESSION_LABEL,
                     STATUS_LABELS, UI_LABELS)
from .sanitize import magic_image_mime

log = logging.getLogger("email-agent")


def make_service():
    return build("gmail", "v1", credentials=get_credentials(), cache_discovery=False)


def _create_label(svc, name):
    body = {"name": name,
            "labelListVisibility": "labelShow",
            "messageListVisibility": "show"}
    color = LABEL_COLORS.get(name)
    if color:
        # colors are cosmetic: retry uncolored if the API rejects the palette.
        # Gmail requires backgroundColor AND textColor to be defined together.
        try:
            return svc.users().labels().create(
                userId="me",
                body={**body, "color": {"backgroundColor": color,
                                        "textColor": "#ffffff"}}).execute()
        except Exception:
            log.info("label %s: color %s rejected; creating uncolored", name, color)
    return svc.users().labels().create(userId="me", body=body).execute()


def ensure_labels(svc):
    """Return {label_name: label_id} for all labels the daemon needs."""
    labels = svc.users().labels().list(userId="me").execute().get("labels", [])
    for lbl in labels:
        # hyphenated label names are not searchable via the Gmail search API
        if lbl["name"] == "email-agent-processed":
            svc.users().labels().delete(userId="me", id=lbl["id"]).execute()
            log.info("removed obsolete hyphenated label")
    names = [PROCESSED_LABEL, FAILED_LABEL]
    if UI_LABELS:
        # the Agent hierarchy is the Gmail-native "session board"; slash names
        # render as a nested sidebar group
        names += [SESSION_LABEL] + [STATUS_LABELS[s]
                                    for s in ("active", "waiting", "done", "error")]
    out = {}
    for name in names:
        existing = svc.users().labels().list(userId="me").execute().get("labels", [])
        found = next((lbl["id"] for lbl in existing if lbl["name"] == name), None)
        if found:
            out[name] = found
        else:
            created = _create_label(svc, name)
            log.info("created label %s", name)
            out[name] = created["id"]
    return out


def fetch_unprocessed(svc):
    # Gmail's from: search failed to match the full allowlisted address, so
    # pre-filter by domain; handle_message does the strict From check.
    # in:anywhere: default search excludes spam/trash, and Gmail spam-filters
    # first-time senders.
    # FAILED_LABEL messages are excluded: retries are exhausted, operator decides.
    clauses = [f"(from:{addr.split('@', 1)[1]} in:anywhere "
               f"-label:{PROCESSED_LABEL} -label:{FAILED_LABEL})"
               for addr in sorted(ALLOWED_SENDERS)]
    query = " OR ".join(clauses)
    res = svc.users().messages().list(
        userId="me", q=query, maxResults=MAX_MESSAGES_PER_PASS
    ).execute()
    return res.get("messages", [])


def mark_message(svc, msg_id, label_id, remove_labels=()):
    svc.users().messages().modify(
        userId="me", id=msg_id,
        body={"addLabelIds": [label_id],
              "removeLabelIds": ["UNREAD", "SPAM", *remove_labels]},
    ).execute()


def _clean_header_value(value):
    return " ".join(str(value or "").replace("\r", " ").replace("\n", " ").split())


def send_notice(svc, to_addr, subject, body):
    """Standalone notification email (no thread context), e.g. update alerts."""
    notice = EmailMessage()
    notice["To"] = _clean_header_value(to_addr)
    if FROM_ADDRESS:
        notice["From"] = _clean_header_value(FROM_ADDRESS)
    notice["Subject"] = _clean_header_value(subject)
    notice["Date"] = formatdate(localtime=True)
    notice["Message-ID"] = make_msgid()
    notice.set_content(body)
    raw = base64.urlsafe_b64encode(notice.as_bytes()).decode()
    return svc.users().messages().send(userId="me", body={"raw": raw}).execute()


# fullmatch (not ^...$ with match): Python's $ also matches before a trailing
# newline, which would let a CID ending in \n through into a MIME header
_CID_SAFE_RE = re.compile(r"[A-Za-z0-9._-]{1,80}")
_INLINE_IMAGE_MAX = sanitize.IMAGE_MAX_BYTES  # align send-time cap with dispatch
_INLINE_IMAGE_SUBTYPES = ("png", "jpeg", "gif", "webp")
_INLINE_READ_CHUNK = 64 * 1024


_image_root_lock = threading.Lock()
_image_root_cache = None  # None = never initialized; else (path, fd) or (None, None)


def _pin_directory(resolved):
    """Pin an already-resolved absolute path as a directory fd.

    Component-safe walk from "/" with O_NOFOLLOW over every component of the
    resolved path (any component swapped to a symlink after resolution fails
    the pin instead of being followed), then an inode verification that the
    fd IS the path (fstat vs lstat) — a swap racing the pin fails closed
    instead of pinning the replacement. Raises OSError/ValueError/
    RuntimeError on any failure; returns the pinned fd on success.
    """
    parts = resolved.parts
    if len(parts) < 2:
        raise ValueError("cannot pin a degenerate path")
    slash_fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = _walk_from_fd(slash_fd, parts[1:])
    finally:
        os.close(slash_fd)
    try:
        st_fd = os.fstat(fd)
        st_path = os.lstat(str(resolved))
        identity_ok = ((st_fd.st_dev, st_fd.st_ino)
                       == (st_path.st_dev, st_path.st_ino))
    except BaseException:
        # the path vanished (or stat failed) between walk and verification:
        # the fd must be closed on EVERY failure path, never leaked
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    if not identity_ok:
        try:
            os.close(fd)
        except OSError:
            pass
        raise OSError("root identity changed during pin")
    return fd


def init_image_root(force=False):
    """(Re-)pin the workspace root — the ONLY place a pin is established.

    The daemon calls this at startup (loop.py main): the trusted moment. A
    root swapped BEFORE startup would already mean a compromised machine, so
    pinning at startup closes the window a lazy first-use pin left open.
    Idempotent under a lock for SUCCESSFUL pins (concurrent callers share
    one pin; no duplicate fds). Pinning is component-safe + inode-verified
    (see _pin_directory).

    FAIL CLOSED: a missing/unopenable root caches (None, None) and image
    attachments stay disabled — there are no silent per-send retries; the
    next EXPLICIT init call retries (and force=True always re-pins).
    """
    global _image_root_cache
    with _image_root_lock:
        if (_image_root_cache is not None and _image_root_cache[1] is not None
                and not force):
            return _image_root_cache  # a successful pin exists: idempotent
        if force and _image_root_cache and _image_root_cache[1] is not None:
            # force re-pin: drop the old pin (callers must not be mid-walk
            # on a force init — it exists for startup/recovery/tests)
            try:
                os.close(_image_root_cache[1])
            except OSError:
                pass
            _image_root_cache = None
        try:
            resolved = Path(AGENT_CWD).resolve()
            fd = _pin_directory(resolved)
        except (OSError, RuntimeError, ValueError) as exc:
            log.warning("workspace root pin failed (%s); inline image "
                        "attachments are disabled until re-init", exc)
            _image_root_cache = (None, None)
            return _image_root_cache
        _image_root_cache = (resolved, fd)
        return _image_root_cache


def _image_root():
    """The pinned (path, fd) for the trusted workspace root — see
    init_image_root(). (None, None) when no successful pin exists (never
    initialized or pin failed): images are skipped, replies still send."""
    return _image_root_cache if _image_root_cache is not None else (None, None)


def _walk_from_fd(root_fd, parts):
    """openat-style walk from an ALREADY-OPEN directory fd: every component
    is opened relative to the previous fd with O_NOFOLLOW, so a symlink
    swapped in ANY position of the path fails the open instead of being
    followed. The root fd is never closed here (it may be pinned); the
    intermediate fds are closed on success and failure; the returned final
    fd belongs to the caller."""
    if not parts:
        raise ValueError("empty path")
    for part in parts:
        if (not isinstance(part, str) or not part
                or part in (".", "..")
                or "/" in part or "\\" in part or "\x00" in part
                or os.path.isabs(part) or os.path.splitdrive(part)[0]):
            raise ValueError("invalid path component")
    owned = []
    current = root_fd
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY,
                            dir_fd=current)
            owned.append(child)
            current = child
        final = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW, dir_fd=current)
        return final
    finally:
        for fd in owned:
            try:
                os.close(fd)
            except OSError:
                pass


def _read_inline_image(img):
    """Read one inline image at SEND time, re-checking every gate.

    dispatch validated the file when the reply was built, but the pending
    store can retry a send much later — in between, the file (or a symlink
    swapped in its place, at any depth — including the root itself) can
    change. So the send-time read repeats the gates against TRUSTED state:
    containment against the PINNED config-bound workspace root (never the
    entry's own fields), a component-safe O_NOFOLLOW openat walk from the
    pinned root fd, a regular-file + size check BEFORE any bulk read, a
    chunked read with a hard cap, and a magic-byte recheck that the bytes
    really are the claimed image type. Returns the bytes, or None when the
    image must be skipped (a bad image never sinks the reply).
    """
    path = str(img.get("path") or "")
    mime = str(img.get("mime") or "")
    maintype, _, subtype = mime.partition("/")
    if maintype != "image" or subtype not in _INLINE_IMAGE_SUBTYPES:
        log.warning("inline image %s: unsupported mime %r; skipping", path, mime)
        return None
    root, root_fd = _image_root()
    if root_fd is None:
        log.warning("inline image %s: workspace root unavailable; skipping",
                    path)
        return None
    try:
        p = Path(path)
        if not p.is_absolute() or not p.is_relative_to(root):
            log.warning("inline image %s: outside the trusted workspace root; "
                        "skipping", path)
            return None
        rel_parts = p.relative_to(root).parts
        if not rel_parts or ".." in rel_parts:
            log.warning("inline image %s: invalid relative path; skipping", path)
            return None
        fd = _walk_from_fd(root_fd, rel_parts)
    except (OSError, ValueError, RuntimeError) as exc:
        # ELOOP (swapped/looping symlinks), ENOTDIR, EISDIR, bad paths —
        # skip this image, keep delivering the reply
        log.warning("inline image %s: cannot open safely (%s); skipping",
                    path, exc)
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            log.warning("inline image %s: not a regular file; skipping", path)
            return None
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, _INLINE_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > _INLINE_IMAGE_MAX:
                log.warning("inline image %s: oversized (> %d bytes); skipping",
                            path, _INLINE_IMAGE_MAX)
                return None
            chunks.append(chunk)
        data = b"".join(chunks)
    except OSError as exc:
        log.warning("inline image %s: read failed (%s); skipping", path, exc)
        return None
    finally:
        os.close(fd)
    if magic_image_mime(data[:16]) != mime:
        log.warning("inline image %s: content is not a valid %s image; skipping",
                    path, subtype)
        return None
    return data


_INLINE_TEXT_MAX = 1024 * 1024
_ATTACHMENT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,255}$")


def _read_text_attachment(attachment):
    """Read a small UTF-8 text attachment through the pinned workspace fd."""
    path = str(attachment.get("path") or "")
    filename = str(attachment.get("filename") or "")
    if not _ATTACHMENT_NAME_RE.fullmatch(filename):
        log.warning("text attachment %s: unsafe filename; skipping", filename)
        return None
    root, root_fd = _image_root()
    if root_fd is None:
        log.warning("text attachment %s: workspace root unavailable; skipping", path)
        return None
    try:
        p = Path(path)
        if not p.is_absolute() or not p.is_relative_to(root):
            log.warning("text attachment %s: outside trusted workspace; skipping", path)
            return None
        rel_parts = p.relative_to(root).parts
        if not rel_parts or ".." in rel_parts:
            log.warning("text attachment %s: invalid relative path; skipping", path)
            return None
        fd = _walk_from_fd(root_fd, rel_parts)
    except (OSError, ValueError, RuntimeError) as exc:
        log.warning("text attachment %s: cannot open safely (%s); skipping", path, exc)
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            log.warning("text attachment %s: not a regular file; skipping", path)
            return None
        if st.st_size > _INLINE_TEXT_MAX:
            log.warning("text attachment %s: exceeds size limit; skipping", path)
            return None
        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, _INLINE_READ_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > _INLINE_TEXT_MAX:
                log.warning("text attachment %s: exceeds size limit; skipping", path)
                return None
            chunks.append(chunk)
        return b"".join(chunks)
    except OSError as exc:
        log.warning("text attachment %s: read failed (%s); skipping", path, exc)
        return None
    finally:
        os.close(fd)


def _add_inline_image_parts(container, images):
    attached = 0
    total = 0
    for img in images:
        if attached >= sanitize.IMAGES_MAX_COUNT:
            log.warning("inline image count budget (%d) reached; skipping the rest",
                        sanitize.IMAGES_MAX_COUNT)
            break
        data = _read_inline_image(img)
        if data is None:
            continue
        if total + len(data) > sanitize.IMAGES_MAX_TOTAL:
            log.warning("inline image %s exceeds the total budget (%d bytes); skipping",
                        img.get("path"), sanitize.IMAGES_MAX_TOTAL)
            continue
        total += len(data)
        attached += 1
        cid = str(img["cid"])
        maintype, _, subtype = str(img["mime"]).partition("/")
        part = MIMEBase(maintype, subtype)
        part.set_payload(data)
        encode_base64(part)
        part.add_header("Content-Disposition", f'inline; filename="{cid}"')
        part.add_header("Content-ID", f"<{cid}>")
        container.attach(part)


def _make_alternative(body, html):
    inner = EmailMessage()
    inner.set_content(body)
    if html:
        inner.add_alternative(html, subtype="html")
    return inner


def send_reply(svc, to_addr, subject, body, thread_id, in_reply_to, references,
               html=None, inline_images=None, label_ids=None, attachments=None):
    """Send an in-thread reply. With `html`, sends multipart/alternative
    (plain first, HTML second) so TUI-styled mail degrades gracefully.

    With `inline_images` — [{"cid", "path", "mime"}, ...] as produced by
    dispatch's image validation — the message becomes multipart/related:
    the alternative part plus one inline image part per entry, each with
    Content-ID: <cid> so the HTML can reference it as cid:<cid>. Every
    image is re-validated at send time against the CONFIG-BOUND workspace
    root (never the entry's own fields — see _read_inline_image), with
    count/total budgets re-enforced; entries that fail any gate are skipped
    with a warning: a bad or missing image must never lose the reply.
    Text attachments are read through the same pinned root and sent as UTF-8
    `text/plain` attachments. Invalid or missing files are skipped without
    losing the reply.
    """
    # folded headers from the original message may contain newlines, which
    # the email module rejects when re-setting them
    in_reply_to = _clean_header_value(in_reply_to)
    references = _clean_header_value(references)
    to_addr = _clean_header_value(to_addr)
    subject = _clean_header_value(subject)
    reply = EmailMessage()
    reply["To"] = to_addr
    if FROM_ADDRESS:
        reply["From"] = _clean_header_value(FROM_ADDRESS)
    reply["Subject"] = subject if subject.lower().startswith("re:") else f"Re: {subject}"
    reply["Date"] = formatdate(localtime=True)
    capability = None
    if AUTH_MODE in ("thread", "strict"):
        capability = authorizations.capability_for_thread(
            thread_id, COMMAND_TOKEN_RECORDS)
    reply["Message-ID"] = (authorizations.message_id(capability) if capability
                           else make_msgid())
    if in_reply_to:
        reply["In-Reply-To"] = in_reply_to
    refs = (references + " " + in_reply_to).strip() if in_reply_to else references
    if refs:
        reply["References"] = refs
    images = [img for img in (inline_images or [])
              if isinstance(img, dict)
              and _CID_SAFE_RE.fullmatch(str(img.get("cid") or ""))
              and img.get("path") and img.get("mime")]
    safe_attachments = []
    for attachment in attachments or []:
        if not isinstance(attachment, dict):
            continue
        filename = str(attachment.get("filename") or "")
        if attachment.get("mime") != "text/plain" or not _ATTACHMENT_NAME_RE.fullmatch(filename) \
                or not attachment.get("path"):
            log.warning("text attachment %s: unsupported type or filename; skipping", filename)
            continue
        safe_attachments.append(attachment)
    if safe_attachments:
        reply.make_mixed()
        if images:
            related = EmailMessage()
            related.make_related()
            related.attach(_make_alternative(body, html))
            reply.attach(related)
            _add_inline_image_parts(related, images)
        else:
            reply.attach(_make_alternative(body, html))
    elif images:
        # Inline images need a multipart/related envelope. Two EmailMessage
        # API traps: make_related() refuses to convert FROM alternative, and
        # add_attachment() always forces the top level to mixed. So build the
        # related envelope first (To/From/... stay on top), attach the
        # finished alternative inside it, and add each image as a bare
        # base64 MIMEBase part — plain attach(), no forced conversion.
        reply.make_related()
        inner = EmailMessage()
        inner.set_content(body)
        if html:
            inner.add_alternative(html, subtype="html")
        reply.attach(inner)
        # send-time budgets: the entry list is fixed at validation, but files
        # can grow (or entries be tampered with) before a retry — re-enforce
        # the count and cumulative-size caps here too
        attached = 0
        total = 0
        for img in images:
            if attached >= sanitize.IMAGES_MAX_COUNT:
                log.warning("inline image count budget (%d) reached; "
                            "skipping the rest", sanitize.IMAGES_MAX_COUNT)
                break
            data = _read_inline_image(img)
            if data is None:
                continue
            if total + len(data) > sanitize.IMAGES_MAX_TOTAL:
                log.warning("inline image %s exceeds the total budget "
                            "(%d bytes); skipping", img.get("path"),
                            sanitize.IMAGES_MAX_TOTAL)
                continue
            total += len(data)
            attached += 1
            cid = str(img["cid"])
            maintype, _, subtype = str(img["mime"]).partition("/")
            part = MIMEBase(maintype, subtype)
            part.set_payload(data)
            encode_base64(part)
            part.add_header("Content-Disposition", f'inline; filename="{cid}"')
            part.add_header("Content-ID", f"<{cid}>")
            reply.attach(part)
    else:
        reply.set_content(body)
        if html:
            reply.add_alternative(html, subtype="html")
    for attachment in safe_attachments:
        data = _read_text_attachment(attachment)
        if data is None:
            continue
        part = MIMEBase("text", "plain")
        part.set_payload(data)
        encode_base64(part)
        part.replace_header("Content-Type", 'text/plain; charset="utf-8"')
        part.add_header("Content-Disposition",
                        f'attachment; filename="{attachment["filename"]}"')
        reply.attach(part)
    raw = base64.urlsafe_b64encode(reply.as_bytes()).decode()
    send_body = {"raw": raw, "threadId": thread_id}
    if label_ids:
        send_body["labelIds"] = list(label_ids)
    return svc.users().messages().send(
        userId="me", body=send_body
    ).execute()