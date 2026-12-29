"""Filesystem helpers for private state files."""
import os
import tempfile
from pathlib import Path


def ensure_private_dir(path, mode=0o700):
    """Create or tighten a private directory, failing on any chmod error."""
    path = Path(path)
    if path.is_symlink():
        raise OSError(f"private directory must not be a symlink: {path}")
    path.mkdir(parents=True, exist_ok=True, mode=mode)
    os.chmod(path, mode)
    return path


def ensure_private_file(path, mode=0o600):
    """Tighten an existing private file without following a symlink."""
    path = Path(path)
    if path.is_symlink():
        raise OSError(f"private file must not be a symlink: {path}")
    if not path.exists():
        raise FileNotFoundError(path)
    os.chmod(path, mode)
    return path


def touch_private(path, mode=0o600):
    """Create or open a private file without truncating it or following symlinks."""
    path = Path(path)
    if path.is_symlink():
        raise OSError(f"private file must not be a symlink: {path}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    flags |= getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(str(path), flags, mode)
    with os.fdopen(fd, "ab") as handle:
        os.fchmod(handle.fileno(), mode)
    return path


def write_private(path, data):
    """Atomically write text/bytes to *path* with mode 0600 from creation.

    A same-directory temporary file avoids both a umask window and a partially
    written destination. Any write, replace, or chmod failure is allowed to
    propagate so callers cannot silently continue with exposed state.
    """
    path = Path(path)
    if isinstance(data, str):
        data = data.encode()
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
