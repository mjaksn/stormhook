"""Writing and reading a file where either can be refused for a moment."""

import errno
import os
import threading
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
