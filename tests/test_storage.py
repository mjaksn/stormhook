"""Writing and reading a file where either can be refused for a moment."""

import errno
import os
import threading
import time
from pathlib import Path

import pytest

from stormhook import storage


def temporary_files(directory: Path) -> list[str]:
    return [p.name for p in directory.iterdir() if p.name.endswith(".tmp")]


@pytest.mark.skipif(os.name != "nt", reason="only Windows refuses to rename onto an open file")
def test_a_file_something_else_holds_open_for_a_moment_is_still_replaced(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("old\n", encoding="utf-8")
    # Another handle on the file, as a virus scanner or a reader of our own has.
    held = path.open("rb")
    release = threading.Timer(0.02, held.close)
    release.start()
    try:
        storage.write_atomic(path, "new\n", private=True)
    finally:
        release.join()
        held.close()
    assert path.read_text(encoding="utf-8") == "new\n"
    assert temporary_files(tmp_path) == []


def test_a_rename_refused_for_good_is_given_up_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    path.write_text("old\n", encoding="utf-8")
    tries: list[Path] = []

    def refuse(src: Path, dst: Path) -> None:
        tries.append(dst)
        raise PermissionError(errno.EACCES, "Access is denied")

    monkeypatch.setattr(storage, "RETRY_REFUSED", True)
    monkeypatch.setattr(storage, "REFUSED_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(PermissionError):
        storage.write_atomic(path, "new\n", private=True)
    assert len(tries) > 1
    assert path.read_text(encoding="utf-8") == "old\n"
    assert temporary_files(tmp_path) == []


def test_a_refused_rename_is_not_tried_again_where_a_rename_ignores_open_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    tries: list[Path] = []

    def refuse(src: Path, dst: Path) -> None:
        tries.append(dst)
        raise PermissionError(errno.EACCES, "Permission denied")

    # As on POSIX, where a refusal is a real one: the directory cannot be written.
    monkeypatch.setattr(storage, "RETRY_REFUSED", False)
    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(PermissionError):
        storage.write_atomic(path, "new\n", private=True)
    assert len(tries) == 1
    assert temporary_files(tmp_path) == []


def test_a_rename_that_fails_another_way_is_not_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    tries: list[Path] = []

    def full(src: Path, dst: Path) -> None:
        tries.append(dst)
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(storage, "RETRY_REFUSED", True)
    monkeypatch.setattr(os, "replace", full)
    with pytest.raises(OSError, match="No space left"):
        storage.write_atomic(path, "new\n", private=True)
    assert len(tries) == 1
    assert temporary_files(tmp_path) == []


def test_a_read_refused_for_good_is_given_up_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries: list[Path] = []

    def refuse(self: Path) -> bytes:
        tries.append(self)
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(storage, "RETRY_REFUSED", True)
    monkeypatch.setattr(storage, "REFUSED_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(Path, "read_bytes", refuse)
    with pytest.raises(PermissionError):
        storage.read_bytes(tmp_path / "state.json")
    assert len(tries) > 1


def test_a_refused_read_is_not_tried_again_where_a_rename_ignores_open_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries: list[Path] = []

    def refuse(self: Path) -> bytes:
        tries.append(self)
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(storage, "RETRY_REFUSED", False)
    monkeypatch.setattr(Path, "read_bytes", refuse)
    with pytest.raises(PermissionError):
        storage.read_bytes(tmp_path / "state.json")
    assert len(tries) == 1


def test_a_missing_file_is_not_waited_for(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tries: list[Path] = []
    real = Path.read_bytes

    def counting(self: Path) -> bytes:
        tries.append(self)
        return real(self)

    monkeypatch.setattr(storage, "RETRY_REFUSED", True)
    monkeypatch.setattr(Path, "read_bytes", counting)
    with pytest.raises(FileNotFoundError):
        storage.read_bytes(tmp_path / "state.json")
    assert len(tries) == 1


def test_a_read_refused_for_a_moment_is_tried_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tries: list[Path] = []

    def refuse_twice(self: Path) -> bytes:
        tries.append(self)
        if len(tries) < 3:
            raise PermissionError(errno.EACCES, "Permission denied")
        return b"x"

    monkeypatch.setattr(storage, "RETRY_REFUSED", True)
    monkeypatch.setattr(Path, "read_bytes", refuse_twice)
    assert storage.read_bytes(tmp_path / "state.json") == b"x"
    assert len(tries) == 3


def test_a_temporary_file_that_cannot_be_removed_at_once_is_still_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    path.write_text("old\n", encoding="utf-8")
    real = Path.unlink
    refused: list[Path] = []

    def refuse(src: Path, dst: Path) -> None:
        raise PermissionError(errno.EACCES, "the rename")

    def refuse_once(self: Path, missing_ok: bool = False) -> None:
        if not refused:
            refused.append(self)
            raise PermissionError(errno.EACCES, "the removal")
        real(self, missing_ok=missing_ok)

    monkeypatch.setattr(storage, "RETRY_REFUSED", True)
    monkeypatch.setattr(storage, "REFUSED_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(os, "replace", refuse)
    monkeypatch.setattr(Path, "unlink", refuse_once)
    with pytest.raises(PermissionError, match="the rename"):
        storage.write_atomic(path, "new\n", private=True)
    assert len(refused) == 1
    assert temporary_files(tmp_path) == []
    assert path.read_text(encoding="utf-8") == "old\n"


def test_a_temporary_file_that_cannot_be_removed_does_not_hide_why_the_write_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"

    def refuse(src: Path, dst: Path) -> None:
        raise PermissionError(errno.EACCES, "the rename")

    def never(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(errno.EACCES, "the removal")

    monkeypatch.setattr(storage, "RETRY_REFUSED", True)
    monkeypatch.setattr(storage, "REFUSED_WAIT_SECONDS", 0.02)
    monkeypatch.setattr(os, "replace", refuse)
    monkeypatch.setattr(Path, "unlink", never)
    with pytest.raises(PermissionError, match="the rename"):
        storage.write_atomic(path, "new\n", private=True)


def leftover(directory: Path, name: str, age: float) -> Path:
    """Make a file as a write would have left it, last written ``age`` seconds ago."""
    path = directory / name
    path.write_text("what the target would have held\n", encoding="utf-8")
    then = time.time() - age
    os.utime(path, (then, then))
    return path


def test_temporary_files_an_earlier_write_left_are_removed(tmp_path: Path) -> None:
    old = [
        leftover(tmp_path, ".secrets.toml.0123456789abcdef.tmp", 3600),
        leftover(tmp_path, ".nws-alerts.json.fedcba9876543210.tmp", 61),
        # Written before a power cut, by a clock that started again an hour behind.
        leftover(tmp_path, ".config.toml.0123456789abcdef.tmp", -3600),
    ]
    assert storage.remove_stale(tmp_path) == (3, 0)
    assert not any(path.exists() for path in old)


def test_a_temporary_file_that_may_still_be_in_use_is_kept(tmp_path: Path) -> None:
    kept = [
        # Another process may be about to rename it into place.
        leftover(tmp_path, ".secrets.toml.0123456789abcdef.tmp", 5),
        # The same, by a clock put back a few seconds since.
        leftover(tmp_path, ".config.toml.0123456789abcdef.tmp", -5),
    ]
    assert storage.remove_stale(tmp_path) == (0, 0)
    assert all(path.exists() for path in kept)


def test_only_what_a_write_names_its_temporary_file_is_removed(tmp_path: Path) -> None:
    kept = [
        leftover(tmp_path, "secrets.toml", 3600),
        leftover(tmp_path, ".secrets.toml.tmp", 3600),
        leftover(tmp_path, "secrets.toml.0123456789abcdef.tmp", 3600),
        leftover(tmp_path, ".secrets.toml.0123456789ABCDEF.tmp", 3600),
        leftover(tmp_path, ".secrets.toml.0123456789abcde.tmp", 3600),
        leftover(tmp_path, ".secrets.toml.0123456789abcdef.tmp.bak", 3600),
    ]
    folder = tmp_path / ".state.json.0123456789abcdef.tmp"
    folder.mkdir()
    inside = leftover(folder, ".secrets.toml.0123456789abcdef.tmp", 3600)
    assert storage.remove_stale(tmp_path) == (0, 0)
    assert all(path.exists() for path in [*kept, folder, inside])


def test_a_leftover_that_cannot_be_removed_is_counted_not_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stuck = leftover(tmp_path, ".secrets.toml.0123456789abcdef.tmp", 3600)

    def never(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError(errno.EACCES, "Permission denied")

    monkeypatch.setattr(storage, "RETRY_REFUSED", False)
    monkeypatch.setattr(Path, "unlink", never)
    assert storage.remove_stale(tmp_path) == (0, 1)
    assert stuck.exists()
