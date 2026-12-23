"""Writing stormhook's own files: whole, atomically, and private when they need to be.

And reading them where a read can be refused for a moment, and clearing away what a
write that was cut short left behind.
"""

import contextlib
import os
import re
import secrets
import time
from collections.abc import Callable
from pathlib import Path

# Windows refuses to rename onto a file while anything else has it open: a virus
# scanner reading what was just written, or a reader of stormhook's own. It also
# refuses to open a file for the moment a rename is replacing it. Either lasts
# milliseconds, so there both are tried again for a short while. POSIX renames
# whatever is open and reads through a rename, so a refusal there is a real one and
# is raised at once.
RETRY_REFUSED = os.name == "nt"
REFUSED_WAIT_SECONDS = 0.5
_REFUSED_PAUSE_SECONDS = 0.005

# What write_atomic names its temporary file: the target's name between a dot and
# sixteen hex digits. Nothing else is ever taken for one.
_TEMPORARY = re.compile(r"\..+\.[0-9a-f]{16}\.tmp")
# A temporary file written within this long of now may be another process's write, on
# its way to its rename. One further off is left over, in the future as well as the
# past: a Raspberry Pi with no clock battery starts with its clock behind, so what a
# power cut left can be dated after the start that finds it.
STALE_AFTER_SECONDS = 60.0


def write_atomic(path: Path, text: str, *, private: bool) -> None:
    """Replace ``path`` with ``text`` so a reader sees the old file or the new, never half.

    A private file is readable by its owner only. The temporary file is created that
    way from the start, so the content is never readable by anyone else, even between
    creating and renaming.
    """
    temp = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        _replace(temp, path)
    except BaseException:
        # What went wrong above is what to report, whatever becomes of the removal.
        with contextlib.suppress(OSError):
            _patiently(temp.unlink)
        raise
    _sync_directory(path.parent)


def remove_stale(directory: Path) -> tuple[int, int]:
    """Remove the temporary files that earlier writes left in ``directory``.

    A write cut short, by a power cut or a kill, leaves its temporary file behind, and
    so does one whose file could not be removed after a failed rename. Each holds what
    its target was about to: for ``secrets.toml``, every secret.

    Returns how many were removed and how many could not be. Only regular files in
    ``directory`` itself that are named as write_atomic names them are looked at. An
    ``OSError`` from listing the directory is raised.
    """
    with os.scandir(directory) as entries:
        found = [
            Path(entry.path)
            for entry in entries
            if _TEMPORARY.fullmatch(entry.name) and entry.is_file(follow_symlinks=False)
        ]
    now = time.time()
    removed = stuck = 0
    for path in found:
        try:
            if abs(now - path.lstat().st_mtime) < STALE_AFTER_SECONDS:
                continue
            _patiently(path.unlink)
        except FileNotFoundError:
            continue
        except OSError:
            stuck += 1
        else:
            removed += 1
    return removed, stuck


def read_bytes(path: Path) -> bytes:
    """Read ``path`` whole, waiting out a refusal that lasts only a moment.

    A missing file is not waited for: it is raised at once, as any other error is.
    """
    return _patiently(path.read_bytes)


def _replace(temp: Path, path: Path) -> None:
    _patiently(lambda: os.replace(temp, path))


def _patiently[T](action: Callable[[], T]) -> T:
    if not RETRY_REFUSED:
        return action()
    deadline = time.monotonic() + REFUSED_WAIT_SECONDS
    while True:
        try:
            return action()
        except PermissionError:
            if time.monotonic() >= deadline:
                raise
        time.sleep(_REFUSED_PAUSE_SECONDS)


def _sync_directory(directory: Path) -> None:
    # The rename lives in the directory, so until the directory itself is synced a
    # power cut can bring the old file back. Windows cannot open a directory this
    # way, and its rename is journalled by NTFS.
    if os.name != "posix":
        return
    # The file is already in place, so nothing here is a failed write. Some
    # filesystems (SMB, some FUSE and bind mounts) refuse to sync a directory, and
    # one that is not readable cannot be opened for it; either way the rename stands.
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)
