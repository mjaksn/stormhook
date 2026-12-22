"""The delivery history: what was sent where, and how it went, for the settings UI.

Each delivery's outcome is kept, newest first, up to :data:`LIMIT` of them, in
``history.json`` in the data directory, so a restart (which every save in the UI but a
password's causes) does not empty it. The file is owner-only: an entry names the item,
and an alert's names the counties around the location. It never holds a target URL, a
callback token or a payload.

A write that fails is logged and the history carries on in memory; it is a record for
a person to read, and nothing stormhook decides depends on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import AwareDatetime, BaseModel, TypeAdapter, ValidationError

from stormhook.storage import write_atomic

if TYPE_CHECKING:
    from stormhook.delivery import Delivery

FILE = "history.json"
LIMIT = 200
SAVE_DELAY_SECONDS = 1.0

log = logging.getLogger("stormhook.history")


Result = Literal["sent", "failed", "skipped"]


class Entry(BaseModel):
    """One delivery, or one test, and how it ended."""

    at: AwareDatetime
    trigger: str
    trigger_name: str
    target: str
    transition: str
    about: str
    outcome: str
    # Sent and answered; failed after its tries; or not sent, and rightly so, such as
    # a start for weather that ended before it could go.
    result: Result
    test: bool = False
    # The delivery's id, so its callback can say how the wait ended.
    delivery: str | None = None
    # Whether its callback, or the end of the wait for one, has said how it ended.
    settled: bool = False


_ENTRIES = TypeAdapter(list[Entry])


def _utcnow() -> datetime:
    return datetime.now(UTC)


class History:
    """The newest :data:`LIMIT` outcomes, kept on disk and in memory."""

    def __init__(self, data_dir: Path, *, clock: Callable[[], datetime] = _utcnow) -> None:
        """Read what was kept before, if anything."""
        self._path = data_dir / FILE
        self._clock = clock
        self._entries: deque[Entry] = deque(self._load(), maxlen=LIMIT)
        self._saving: asyncio.Task[None] | None = None
        self._write: asyncio.Task[None] | None = None
        self._dirty = False
        # How waits ended for deliveries with no entry yet: a callback can come before
        # the target's answer, which is when the entry is made. Newest last, bounded.
        self._early: dict[str, tuple[str, Result]] = {}
        # One write at a time, so an older one cannot land after a newer one.
        self._writing = asyncio.Lock()

    @property
    def entries(self) -> list[Entry]:
        """Every entry kept, newest first."""
        return list(self._entries)

    def delivery(self, delivery: Delivery, outcome: str, result: Result) -> None:
        """Record how ``delivery`` ended, or how its callback already said it did.

        A delivery sent again after a restart, as when saving its removal from the
        outbox failed, moves its entry to the front with the new outcome rather than
        adding a second one, unless its callback already gave the outcome.
        """
        early = self._early.pop(delivery.id, None)
        if early is not None:
            outcome, result = early
        for entry in self._entries:
            if entry.delivery == delivery.id:
                if not entry.settled:
                    # Moved to the front with its new time, so the newest stay first
                    # and the oldest go first when the history is full.
                    self._entries.remove(entry)
                    self.add(
                        entry.model_copy(
                            update={
                                "at": self._clock(),
                                "outcome": outcome,
                                "result": result,
                                "settled": early is not None,
                            }
                        )
                    )
                return
        self.add(
            Entry(
                at=self._clock(),
                trigger=delivery.trigger,
                trigger_name=delivery.trigger_name or delivery.trigger,
                target=delivery.target,
                transition=delivery.transition,
                about=delivery.item.describe(),
                outcome=outcome,
                result=result,
                delivery=delivery.id,
                settled=early is not None,
            )
        )

    def settle(self, delivery: str, outcome: str, result: Result) -> None:
        """Say how a delivery's wait for its callback ended, on its entry."""
        for index, entry in enumerate(self._entries):
            if entry.delivery == delivery:
                self._entries[index] = entry.model_copy(
                    update={"outcome": outcome, "result": result, "settled": True}
                )
                self._touched()
                return
        # Its entry is made when the target answers, which may not have happened yet.
        self._early[delivery] = (outcome, result)
        while len(self._early) > LIMIT:
            del self._early[next(iter(self._early))]

    def add(self, entry: Entry) -> None:
        """Record ``entry`` as the newest, and save soon."""
        self._entries.appendleft(entry)
        self._touched()

    def _touched(self) -> None:
        self._dirty = True
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._saving is None or self._saving.done():
            self._saving = loop.create_task(self._save_later())

    async def _save_later(self) -> None:
        # Gathers the outcomes of an outage, when everything fails at once, into one write.
        await asyncio.sleep(SAVE_DELAY_SECONDS)
        # Shielded, so cancelling the delay at shutdown never abandons a write midway:
        # its thread would go on, and could land after the final one.
        self._write = asyncio.ensure_future(self.flush())
        await asyncio.shield(self._write)

    async def flush(self) -> None:
        """Write what is not saved yet."""
        async with self._writing:
            # Again while entries came in during the write, whose own save saw it under
            # way and scheduled none.
            while self._dirty:
                self._dirty = False
                text = _ENTRIES.dump_json(list(self._entries), indent=1).decode("utf-8") + "\n"
                try:
                    await asyncio.to_thread(write_atomic, self._path, text, private=True)
                except OSError as e:
                    # Still unsaved, so the next write, or the one at shutdown, tries
                    # again.
                    self._dirty = True
                    log.warning("Could not save %s (%s)", FILE, type(e).__name__)
                    return

    async def aclose(self) -> None:
        """Save what is left, before the process stops or starts again.

        A write under way finishes first: cancelling its task would not stop the thread.
        """
        task = self._saving
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        if self._write is not None and not self._write.done():
            await self._write
        await self.flush()

    def _load(self) -> list[Entry]:
        try:
            data = self._path.read_bytes()
        except FileNotFoundError:
            return []
        except OSError as e:
            log.warning("Could not read %s (%s); starting it again", FILE, type(e).__name__)
            return []
        try:
            return _ENTRIES.validate_json(data)[:LIMIT]
        except ValidationError:
            log.warning("%s is not readable; starting it again", FILE)
            return []
