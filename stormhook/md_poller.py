"""Polling SPC mesoscale discussions for the configured point.

Every two minutes the NWS API's list of recent discussions is fetched, and the text of
each one not yet read, issued in the last twelve hours, is fetched once and checked
against the point (:mod:`stormhook.sources.spc_md`). A discussion that covers the point
is an item until its window closes; what the triggers report is delivered as
:class:`stormhook.polled.PolledSource` does.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx2
from pydantic import AwareDatetime, TypeAdapter

from stormhook import polled
from stormhook.config import Settings, SpcMdTrigger, Trigger
from stormhook.masked import Part, as_text, guarded
from stormhook.polled import DEADLINE_SECONDS, Compared, PolledSource, Unread
from stormhook.service import Service
from stormhook.sources import spc_md
from stormhook.sources.nws_alerts import FetchError
from stormhook.sources.spc_md import DiscussionItem

STATE_FILE = "spc-md.json"
POINT_FILE = "spc-md.point"
# Discussions are short-lived, often an hour or two, and the default staleness limit
# is 30 minutes.
POLL_SECONDS = 2 * 60.0
# Older ones have closed: a discussion's window is a few hours at most.
LOOK_BACK = timedelta(hours=12)
# Texts fetched at once: enough that a slow one holds up little, few enough to stay a
# polite client of the NWS API.
TEXT_FETCHES = 4
NAME = "SPC mesoscale discussions"

_WHEN: TypeAdapter[AwareDatetime] = TypeAdapter(AwareDatetime)


def has_unfinished(data_dir: Path, settings: Settings) -> bool:
    """Whether the discussions' saved state holds something to finish: see polled."""
    return polled.has_unfinished(data_dir, settings, STATE_FILE, POINT_FILE)


@dataclass(frozen=True)
class MdRead:
    """What the last good poll of the discussions brought.

    ``listed`` is the length of the list, ``recent`` those within the look-back,
    ``read`` the products whose text has been read.
    """

    listed: int
    recent: int
    read: int


class SpcMdPoller(PolledSource):
    """Keeps the discussions covering the point, and the triggers' view, up to date."""

    source = spc_md.SOURCE
    name = NAME
    state_file = STATE_FILE
    point_file = POINT_FILE
    item_type = DiscussionItem
    log = logging.getLogger("stormhook.spc_md")
    # Set at each good poll, and kept through a failed one; None until the first.
    last_read: MdRead | None = None
    # The list, then each recent discussion's text read, in number order; not masked.
    last_bodies: tuple[Part, ...] = ()

    def __init__(
        self,
        settings: Settings,
        data_dir: Path,
        *,
        service: Service,
        client: httpx2.AsyncClient | None = None,
        delivery_client: httpx2.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        interval: float = POLL_SECONDS,
    ) -> None:
        """Set up as :class:`stormhook.polled.PolledSource` does."""
        # Per product id: when it was issued, its discussion's key, and the discussion
        # if it covers the point or None if it does not, so each text is read once in
        # a run.
        self._read: dict[str, tuple[datetime, str, DiscussionItem | None]] = {}
        # Each read product's text and when it was read, by product.
        self._texts: dict[str, Part] = {}
        # Products whose text could not be fetched, logged once until it can be: since
        # when (monotonic), and the last good poll then, for the staleness email.
        self._failing: dict[str, tuple[float, datetime | None]] = {}
        # Products whose text was fetched and could not be read, kept the same way.
        # They are not fetched again, and count while they are recent enough to fetch:
        # one may cover the point.
        self._unreadable: dict[str, tuple[float, datetime | None]] = {}
        self._recent: set[str] = set()
        # Per discussion key, when the newest product read for it was issued, whether
        # it covers the point or not. Saved, so after a restart an older product read
        # before the newest one's text is fetched again does not decide: see compare.
        self._winners: dict[str, datetime] = {}
        super().__init__(
            settings,
            data_dir,
            service=service,
            interval=interval,
            client=client,
            delivery_client=delivery_client,
            sleep=sleep,
        )

    def reads(self, trigger: Trigger) -> bool:
        """Whether ``trigger`` is a mesoscale discussion trigger."""
        return isinstance(trigger, SpcMdTrigger)

    @property
    def stale(self) -> bool:
        """Whether the list, or a text listed in it, has gone unread too long.

        A text that keeps failing, or cannot be read, while the list answers would
        otherwise leave every poll looking good, with a discussion missed.
        """
        if super().stale:
            return True
        return not self.retired and bool(self._long_failing())

    def fresh_at(self, trigger: Trigger) -> float:
        """Return the last good poll, or since when a recent text has gone unread."""
        unread = [*self._failing.values(), *self._overdue_unreadable().values()]
        return min([super().fresh_at(trigger), *(since for since, _ in unread)])

    def doubtful(self, trigger: Trigger, today: date | None) -> bool:
        """Whether a recent text has not been read: its discussion may cover the point."""
        return bool(self._failing or self._overdue_unreadable())

    def unread(self) -> Unread | None:
        """Say that texts went unfetched or unread, while the list itself is fetched.

        The texts are one part, whichever of the two it is: a text that failed and then
        could not be read is the same text still unread, and is not reported twice.
        """
        if super().stale or not self._long_failing():
            return None
        how = " or ".join(
            word
            for word, held in (("fetched", self._failing), ("read", self._overdue_unreadable()))
            if self._long(held.values())
        )
        return Unread(
            frozenset({"texts"}),
            f"the text of one or more discussions could not be {how}",
            "no recent discussion's text is overdue any more",
        )

    def _read_whole(self) -> bool:
        """Whether no recent discussion's text is unfetched or unread now."""
        return not (self._failing or self._overdue_unreadable())

    def last_good(self) -> datetime | None:
        """Return the last good poll before what is now stale began failing."""
        last = self.last_success
        for _, then in self._long_failing():
            if then is None or last is None:
                return None
            last = min(last, then)
        return last

    def _long_failing(self) -> list[tuple[float, datetime | None]]:
        return self._long([*self._failing.values(), *self._overdue_unreadable().values()])

    def _long(
        self, since: Iterable[tuple[float, datetime | None]]
    ) -> list[tuple[float, datetime | None]]:
        limit = 60.0 * self.staleness_minutes
        now = self._monotonic()
        return [f for f in since if now - f[0] > limit]

    def _overdue_unreadable(self) -> dict[str, tuple[float, datetime | None]]:
        # Only those recent enough to be fetched, as for a failing one: see fetch.
        return {k: v for k, v in self._unreadable.items() if k in self._recent}

    @property
    def staleness_minutes(self) -> int:
        """The configured limit for discussions."""
        return self._settings.config.staleness.spc_md_minutes

    async def fetch(self) -> datetime | None:
        """Fetch the list, then the text of each recent discussion not yet read.

        A list that fails fails the poll. Texts are fetched a few at a time, so a slow
        one holds up only its own slot and not every request queued behind it. A text
        that fails to fetch is logged once and tried again at the next poll, without
        holding up the rest, until it has failed for longer than the staleness limit;
        one that cannot be read is logged once and not fetched again this run, and it
        counts towards staleness the same way while it is recent enough to fetch.
        """
        listed, served, list_body = await spc_md.fetch_list(
            self.client, contact=self.contact, deadline=DEADLINE_SECONDS
        )
        # Counted back from now, by the server's time where it gave one, so that in a
        # quiet spell the last product listed does not stay recent for days. And never
        # from before the newest product, whatever a clock that is behind says.
        cutoff = max([served or self.trusted_now(), *(e.issued for e in listed)]) - LOOK_BACK
        # By product, so one listed twice is fetched once.
        wanted = {
            entry.product: entry
            for entry in listed
            if entry.product not in self._read
            and entry.product not in self._unreadable
            and entry.issued >= cutoff
        }
        slots = asyncio.Semaphore(TEXT_FETCHES)
        # Every fetch finishes before the first unexpected error is raised, so none is
        # left running to change what compare reads.
        outcomes = await asyncio.gather(
            *(self._fetch_text(entry, slots) for entry in wanted.values()),
            return_exceptions=True,
        )
        for outcome in outcomes:
            if isinstance(outcome, BaseException):
                raise outcome
        # Forget what has left the list, so the cache does not grow for ever.
        keep = {entry.product for entry in listed}
        self._read = {k: v for k, v in self._read.items() if k in keep}
        self._unreadable = {k: v for k, v in self._unreadable.items() if k in keep}
        # Nor is a product too old to be fetched counted as failing, which would keep
        # the source stale until it left the list.
        self._recent = recent = {e.product for e in listed if e.issued >= cutoff}
        self._failing = {k: v for k, v in self._failing.items() if k in recent}
        # A discussion keeps its winner while a product read for it is still listed.
        # Dropped sooner, compare would find it missing, put it back and save the state
        # again at every poll.
        held = {key for _, key, _ in self._read.values()}
        self._winners = {k: v for k, v in self._winners.items() if v >= cutoff or k in held}
        self.last_read = MdRead(
            listed=len(listed),
            recent=len(self._recent),
            read=len(self._read),
        )
        self._texts = {k: v for k, v in self._texts.items() if k in keep}
        newest: dict[str, tuple[datetime, Part]] = {}
        for product, (issued, key, _) in self._read.items():
            kept = product in self._recent and product in self._texts
            if kept and (key not in newest or issued > newest[key][0]):
                newest[key] = (issued, self._texts[product])
        shown = guarded(
            self.log,
            lambda: (
                Part("Discussion list", self.trusted_now(), as_text(list_body)),
                *(newest[key][1] for key in sorted(newest)),
            ),
        )
        if shown is not None:
            self.last_bodies = shown
        return served

    def extra_state(self) -> dict[str, Any]:
        """Return the newest product's issue time per discussion, for the state file."""
        return {"winners": {k: v.isoformat() for k, v in self._winners.items()}}

    def restore(self, data: Mapping[str, Any]) -> None:
        """Take back the newest product's issue time per discussion."""
        self._winners = {k: _WHEN.validate_python(v) for k, v in data.get("winners", {}).items()}

    async def _fetch_text(self, entry: spc_md.Listed, slots: asyncio.Semaphore) -> None:
        """Fetch and read one discussion's text, once a slot is free."""
        async with slots:
            try:
                text = await spc_md.fetch_text(
                    self.client, entry.product, contact=self.contact, deadline=DEADLINE_SECONDS
                )
            except FetchError as e:
                if entry.product not in self._failing:
                    self.log.warning("Could not fetch an SPC mesoscale discussion (%s)", e)
                    self._failing[entry.product] = (self._monotonic(), self.last_success)
                return
        failing = self._failing.pop(entry.product, None)
        try:
            key, item = spc_md.read(
                text, entry.issued, latitude=self.latitude, longitude=self.longitude
            )
            self._read[entry.product] = (entry.issued, key, item)
            part = guarded(
                self.log,
                lambda: Part(f"MD {key.rsplit('-', 1)[1]}", self.trusted_now(), as_text(text)),
            )
            if part is not None:
                self._texts[entry.product] = part
        except ValueError as e:
            self.log.warning("Could not read an SPC mesoscale discussion (%s)", e)
            # One that had been failing has gone unread since it first failed, not
            # since now: counted afresh, a stale source would read as current.
            self._unreadable[entry.product] = failing or (self._monotonic(), self.last_success)

    def compare(self, now: datetime) -> Compared:
        """Compare the discussions covering the point with those held.

        Where a discussion was corrected, the newest product under its key decides,
        even across a restart: a product older than the newest one read for its key
        before, whose text may not be fetched again yet, is not taken. So a correction
        is not set back to the original, nor a discussion a correction moved off the
        point started again from it.

        Only a discussion whose newest product was read in this run counts as listed. One
        kept from before a restart whose text has not been read again may have been
        corrected off the point meanwhile, so a start saved for it waits (see
        Sender.settle).
        """
        newest: dict[str, tuple[datetime, DiscussionItem | None]] = {}
        for issued, key, item in sorted(self._read.values(), key=lambda read: read[0]):
            newest[key] = (issued, item)
        current: dict[str, DiscussionItem] = {}
        withdrawn: set[str] = set()
        newer: set[str] = set()
        confirmed: set[str] = set()
        for key, (issued, item) in newest.items():
            won = self._winners.get(key)
            if won is not None and won > issued:
                if key in self.items:
                    current[key] = self.items[key]
                continue
            if won != issued:
                self._winners[key] = issued
                self._unsaved = True
                newer.add(key)
            if item is None:
                withdrawn.add(key)
            else:
                current[key] = item
                confirmed.add(key)
        result = spc_md.diff(
            self.items, current, now=now, ended=self.ended, withdrawn=withdrawn, newer=newer
        )
        listed = confirmed & set(result.tracked)
        return Compared(result.changes, result.tracked, result.ended, listed)


__all__ = ["NAME", "POINT_FILE", "STATE_FILE", "FetchError", "SpcMdPoller", "has_unfinished"]
