"""Writing stormhook's own files: whole, atomically, and private when they need to be."""

import contextlib
import os
import secrets
from pathlib import Path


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
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            temp.unlink()
        raise
