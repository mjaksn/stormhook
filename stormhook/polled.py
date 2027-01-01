"""What the pollers for the sources besides NWS alerts share.

A source's items are compared at each good fetch (:meth:`PolledSource.fetch` and
:meth:`PolledSource.compare`), each transition a trigger reports is planned
(:func:`stormhook.delivery.plan`), saved in the source's state file with its items, and
sent by its own :class:`stormhook.delivery.Sender`. The state file is owner-only and
kept for one point, recorded beside it, as the alerts' is. The poller watches its own
staleness, reports it by the service's failure email, and is polled only while an
enabled trigger reads the source, or until it has finished what its state file holds for
a trigger that no longer does; then it stops fetching and no longer counts as stale.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, ClassVar

import httpx2
from pydantic import AwareDatetime, BaseModel, TypeAdapter, ValidationError

from stormhook import mail
from stormhook.config import Settings, Trigger
from stormhook.delivery import AnyChange, Delivery, Sender, Sent, dropped_why, plan
from stormhook.service import Service, run_together
from stormhook.sources.nws_alerts import FetchError
from stormhook.storage import write_atomic

STATE_VERSION = 1
TIMEOUT_SECONDS = 20.0
DEADLINE_SECONDS = 25.0
WATCH_SECONDS = 60.0

_SENT: TypeAdapter[Sent] = TypeAdapter(Sent)
_ENDED: TypeAdapter[AwareDatetime] = TypeAdapter(AwareDatetime)

# httpx2 logs every request's URL at INFO, and some of these place the home.
for _name in ("httpx2", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.WARNING)


def point_of(settings: Settings) -> str | None:
    """Return the configured point as the point files record it, or None if unset."""
    location = settings.secrets.location
    if location is None:
        return None
    return f"{location.latitude:.4f},{location.longitude:.4f}"


def recorded_point(text: str) -> tuple[str, str | None]:
    """Return the point a point file names, and its second line if it has one.

    The second line is a note a source keeps beside the point, as the forecast keeps
    the grid cell whose forecast it holds.
    """
    lines = text.strip().splitlines()
    point = lines[0].strip() if lines else ""
    note = lines[1].strip() if len(lines) > 1 else ""
    return point, note or None


def recorded_mark(text: str) -> str | None:
    """Return the mark a point file's third line holds, if it has one.

    It is random, minted each time the note changes, so the state saved beside the
    note can say which note it was saved for without naming anything about the point.
    """
    lines = text.strip().splitlines()
    mark = lines[2].strip() if len(lines) > 2 else ""
    return mark or None


def has_unfinished(data_dir: Path, settings: Settings, state_file: str, point_file: str) -> bool:
    """Whether a source's saved state has deliveries to make or items a trigger started.

    Then the source is polled even with no enabled trigger reading it, so that a
    trigger disabled or removed while stormhook was stopped still ends what it started,
    and what was queued still goes. State kept for another location or for none, or a
    state file that cannot be read, counts as nothing to finish. A point file that
    cannot be read does not: loading keeps the state then, as it is no move.
    """
    point = point_of(settings)
    if point is None:
        return False
    try:
        recorded, _ = recorded_point((data_dir / point_file).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except OSError, ValueError:
        recorded = point
    if recorded != point:
        return False
    try:
        data = json.loads((data_dir / state_file).read_text(encoding="utf-8"))
        return bool(data.get("outbox")) or bool(data.get("sent"))
    except OSError, ValueError, RecursionError, AttributeError:
        return False


def saved_owed(path: Path) -> set[str]:
    """Return the ids of the targets a source's saved state still has something for.

    See :attr:`stormhook.service.Service.owed`. A file that is missing or cannot be read
    has nothing for any: polling would start from nothing too.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        started = {
            was["target"]
            for memo in data.get("sent", {}).values()
            for was in memo["items"].values()
        }
        return started | {delivery["target"] for delivery in data.get("outbox", [])}
    except OSError, ValueError, RecursionError, LookupError, TypeError, AttributeError:
        return set()


@dataclass(frozen=True)
class Unread:
    """What a source has not read though its fetches succeed: see PolledSource.unread.

    ``parts`` names what is unread, to tell when more of it is. ``clause`` says so
    for the log and the email ("the tornado probabilities have not been read").
    ``settled`` is the all-clear's opening, and claims no read ("no hazard's
    probabilities are overdue any more"): a part also stops being overdue when it is
    no longer wanted.
    """

    parts: frozenset[str]
    clause: str
    settled: str


# What has gone unread when it is the source as a whole that was not fetched.
_WHOLE = frozenset({""})


@dataclass(frozen=True)
class Compared:
    """One good fetch compared with what was tracked."""

    changes: Iterable[AnyChange]
    tracked: Mapping[str, Any]
    ended: dict[str, datetime]
    # The ids the response itself shows in force: see Sender.settle.
    listed: set[str]


class PolledSource(ABC):
    """A source's poller: fetch, compare, plan, save and send, until cancelled."""

    # Set by each source.
    source: ClassVar[str]
    name: ClassVar[str]
    state_file: ClassVar[str]
    point_file: ClassVar[str]
    item_type: ClassVar[type[BaseModel]]
    log: ClassVar[logging.Logger]

    def __init__(
        self,
        settings: Settings,
        data_dir: Path,
        *,
        service: Service,
        interval: float,
        client: httpx2.AsyncClient | None = None,
        delivery_client: httpx2.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """Set up from loaded settings, which must hold a location and a contact.

        The poller joins ``service``, whose clock, callbacks and failure email it uses.
        ``client`` fetches the source and ``delivery_client`` calls the targets; they
        are kept apart so the contact address can only ever go to the NWS.
        """
        location, contact = settings.secrets.location, settings.secrets.contact
        if location is None or contact is None:
            raise ValueError("polling needs a location and a contact address")
        self.service = service
        self._settings = settings
        self.latitude, self.longitude = location.latitude, location.longitude
        self.contact = contact.email
        self._state_path = data_dir / self.state_file
        self._point_path = data_dir / self.point_file
        self.client = client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._monotonic = monotonic = service.monotonic
        self._interval = interval
        self.mailer = service.mailer
        self.callbacks = service.callbacks
        self.trusted_now = service.clock.now
        self.watch_seconds = WATCH_SECONDS
        self._timer: asyncio.TimerHandle | None = None
        self._stale_after: datetime | None = None
        self._fresh_at = monotonic()
        self.answered = self._fresh_at
        self._failures = 0
        self._last_reason: str | None = None
        self._stale = False
        # What to tell the owner while the source is stale: see Source.trouble.
        self.trouble: str | None = None
        # What was unread at the last check while the source was stale, and how the
        # all-clear opens if a named part has been reported: see _check_staleness.
        self._stale_parts: frozenset[str] = frozenset()
        self._stale_settled: str | None = None
        self._unsaved = False
        self._save_warned = False
        self.last_success: datetime | None = None
        self._point = point_of(settings) or ""
        # A second line some sources keep in the point file: see keep_with_point.
        self.point_note: str | None = None
        # The point file's mark for its note: see recorded_mark.
        self.point_mark: str | None = None
        self._point_recorded = True
        self._point_warned = False
        self._save_lock = asyncio.Lock()
        self._callbacks_started = False
        # Set once no trigger reads the source and nothing is left to finish.
        self.retired = False
        self.sender = Sender(
            settings,
            save=self._save,
            client=delivery_client,
            clock=self.trusted_now,
            sleep=sleep,
            callbacks=self.callbacks,
            history=service.history,
        )
        self.items: dict[str, Any] = {}
        # Items that have ended, by id, and until when they are not started again.
        self.ended: dict[str, datetime] = {}
        self.sent: Sent = {}
        # The triggers whose having something started, or nothing, the last good poll
        # showed, each with when what it reads was read by then: see current.
        self._shown: dict[str, float] = {}
        self.items, self.ended, outbox, self.sent = self._load()
        # Not sent before the first good poll: see Sender.settle.
        self.sender.add(outbox)
        service.sources.append(self)

    @abstractmethod
    async def fetch(self) -> datetime | None:
        """Fetch what has changed, and return the time the server gave, if any.

        Raises :class:`FetchError` for a failed fetch, which changes nothing.
        """

    @abstractmethod
    def compare(self, now: datetime) -> Compared:
        """Compare what the last :meth:`fetch` brought with :attr:`items`."""

    def today(self, now: datetime) -> date | None:
        """Return the local date at the point, for triggers on a day, if known."""
        return None

    @property
    def staleness_minutes(self) -> int:
        """How long the source may go without a good fetch before it is stale."""
        raise NotImplementedError

    async def poll_once(self) -> list[AnyChange]:
        """Fetch once, record what changed, and queue what the triggers report."""
        try:
            served = await self.fetch()
        finally:
            self.answered = self._monotonic()
        now = self.service.clock.judge(served)
        result = self.compare(now)
        changes = list(result.changes)
        if changes or result.tracked != self.items or result.ended != self.ended:
            self._unsaved = True
        self.items, self.ended = dict(result.tracked), result.ended
        self.last_success = now
        self._fresh_at = self._monotonic()
        deliveries, sent = plan(
            changes,
            self.items,
            self.sent,
            self._settings.config.triggers,
            source=self.source,
            now=now,
            temperature_unit=self._settings.config.units.temperature,
            today=self.today(now),
        )
        if deliveries or sent != self.sent:
            self._unsaved = True
        self.sent = sent
        self._shown = {
            t.id: self.fresh_at(t)
            for t in self._settings.config.triggers
            if self.reads(t) and (t.id in sent or not self.doubtful(t, self.today(now)))
        }
        self.sender.add(deliveries)
        if not self._callbacks_started:
            self._callbacks_started = True
            try:
                self.service.start_callbacks(self.source, (d.id for d in self.sender.pending))
            except Exception as e:
                self.log.error(
                    "Could not time the %s callbacks due from before the restart (%s)",
                    self.name,
                    type(e).__name__,
                )
        self._settle(result.listed & set(self.items))
        self._report(deliveries)
        if self._unsaved:
            await self._save()
        self.sender.wake()
        if not self._point_recorded and not self._unsaved:
            try:
                await asyncio.to_thread(self._record_point)
            except OSError as e:
                self._point_failed(e)
        return changes

    def reads(self, trigger: Trigger) -> bool:
        """Whether ``trigger`` is one this poller serves: by default, any on its source."""
        return trigger.source == self.source

    @property
    def needed(self) -> bool:
        """Whether an enabled trigger reads the source, or something is left to finish."""
        reads = any(t.enabled and self.reads(t) for t in self._settings.config.triggers)
        return reads or bool(self.sent) or bool(self.sender.pending)

    @property
    def stale(self) -> bool:
        """Whether no fetch has succeeded for longer than the configured limit.

        Never once the poller has retired: a source nothing reads is not watched.
        Measured on the monotonic clock.
        """
        if self.retired:
            return False
        return self._monotonic() - self._fresh_at > 60.0 * self.staleness_minutes

    @property
    def sound(self) -> bool:
        """Whether the source is known to be fine: read whole, not stale, or read by nothing."""
        return self.retired or (
            self.last_good() is not None and not self.stale and self._read_whole()
        )

    def _read_whole(self) -> bool:
        """Whether every part the source reads has been read since the start.

        A part that has not may be as unread as before a restart, though it is not yet
        past the limit again, so what was said of it then is not known to be over.
        """
        return True

    def current(self, trigger: Trigger) -> bool:
        """Whether what ``trigger`` has started, or that it has nothing, is known now.

        It is what the last good poll showed, judged as one with :attr:`items` and
        :attr:`sent`: a poll under way has read some of its files and judged none. So it
        goes stale by when that was read, whatever has been read since.
        """
        read = self._shown.get(trigger.id)
        if read is None:
            return False
        return self._monotonic() - read <= 60.0 * self.staleness_minutes

    def fresh_at(self, trigger: Trigger) -> float:
        """Return since when, on the monotonic clock, what ``trigger`` reads is ageing.

        By default the last good poll. Asked as a poll is judged.
        """
        return self._fresh_at

    def doubtful(self, trigger: Trigger, today: date | None) -> bool:
        """Whether the last fetch left out something ``trigger`` could have started for.

        By default nothing. Asked as a poll is judged; ``today`` is the local date.
        """
        return False

    async def run(self) -> None:
        """Poll, and send what the triggers report, until cancelled."""
        tasks = {
            asyncio.create_task(self.sender.run(), name=f"{self.source} deliveries"),
            asyncio.create_task(self._poll(), name=f"{self.source} polls"),
        }
        loop = asyncio.get_running_loop()
        self._timer = loop.call_later(self.watch_seconds, self._watch, loop)

        def stop_timer() -> None:
            if self._timer is not None:
                self._timer.cancel()

        await run_together(tasks, stop_timer)

    def _watch(self, loop: asyncio.AbstractEventLoop) -> None:
        self._timer = loop.call_later(self.watch_seconds, self._watch, loop)
        try:
            self._check_staleness()
        except Exception as e:
            self.log.error("Checking %s for staleness failed (%s)", self.name, type(e).__name__)

    async def _poll(self) -> None:
        # Before the first poll sends again what was saved: a callback the broker kept
        # may say that it arrived.
        await self.service.kept_callbacks(self.source)
        while True:
            try:
                await self.poll_once()
            except FetchError as e:
                self._failed(f"Could not fetch {self.name}: {e}")
            except Exception as e:
                # The type only: the text of an unexpected exception could quote a URL.
                self._failed(f"Polling {self.name} failed ({type(e).__name__})")
            else:
                self._succeeded()
            self._check_staleness()
            if not self.needed and self.sender.idle and not self._unsaved:
                # Polled only to finish what a trigger since disabled or removed had
                # started, and that is done and saved: until it is saved, each poll
                # tries again, or the next start would send it all again. Not
                # returning, which would stop the service: waiting, with the sender
                # still running.
                self.log.info("No trigger reads %s any more; no longer polled", self.name)
                self.retired = True
                self._check_staleness()
                await asyncio.Event().wait()
            waited = self._monotonic() - self.answered
            await asyncio.sleep(max(0.0, self._interval - waited))

    async def aclose(self) -> None:
        """Release the HTTP clients."""
        try:
            await self.client.aclose()
        finally:
            await self.sender.aclose()

    async def _save(self) -> None:
        """Write the state file, deliveries included, and say once if it fails."""
        await self.callbacks.flush()
        async with self._save_lock:
            try:
                outbox = [d.id for d in self.sender.pending]
                await asyncio.to_thread(self._write, self._state_text())
                self._unsaved = False
                self._save_warned = False
                self.callbacks.settled(outbox, source=self.source)
            except OSError as e:
                self._unsaved = True
                if not self._save_warned:
                    self.log.warning("Could not save %s (%s)", self.state_file, type(e).__name__)
                self._save_warned = True

    def _settle(self, listed: set[str]) -> None:
        days = {
            (trigger, item, before): opened.day
            for trigger, memo in self.sent.items()
            for item, opened in memo.items.items()
            if opened.day is not None
            for before in opened.days_before
        }
        dropped = self.sender.settle(self.items, listed, days)
        if dropped:
            self._unsaved = True
        for trigger, item, target in sorted({d.lane for d in dropped}):
            lane = [d for d in dropped if d.lane == (trigger, item, target)]
            self.log.warning(
                "Dropped %d delivery(ies) for trigger %s, %s to target %s: %s before its"
                " start could be sent",
                len(lane),
                trigger,
                item,
                target,
                dropped_why(lane),
            )

    def _report(self, deliveries: list[Delivery]) -> None:
        for d in deliveries:
            self.log.info(
                "Trigger %s reports %s to target %s: %s%s (delivery %s)",
                d.trigger,
                d.transition,
                d.target,
                d.item.describe(),
                f" ({d.end_reason})" if d.end_reason else "",
                d.id,
            )

    def _failed(self, message: str) -> None:
        self._failures += 1
        if message != self._last_reason:
            self.log.warning("%s", message)
        self._last_reason = message

    def _succeeded(self) -> None:
        if self._failures:
            self.log.info(
                "Polling %s works again after %d failed attempt%s",
                self.name,
                self._failures,
                "" if self._failures == 1 else "s",
            )
        self._failures = 0
        self._last_reason = None

    def last_good(self) -> datetime | None:
        """Return when the source last read whole, for the email when it goes stale.

        The last good poll, or None if there has been none since the start.
        """
        return self.last_success

    def unread(self) -> Unread | None:
        """Say what has gone unread now, for a source stale though its fetches succeed.

        None when it is the source as a whole that has not been fetched.
        """
        return None

    def _check_staleness(self) -> None:
        if self.retired:
            # Nothing reads it, so neither its going stale nor its coming back is news.
            self._stale = False
            self.trouble = None
            return
        stale = self.stale
        minutes = self.staleness_minutes
        event = None
        if stale:
            # Asked at every check, not once: more may go unread while the source is
            # stale, and an email naming less than is unread would understate it. It is
            # said again when something is named that was not at the last check: another
            # part, the source as a whole, one of them a second time, or a part still
            # unread once the source is fetched again. One part of several being read
            # again is not news while the source is still stale.
            unread = self.unread()
            parts = _WHOLE if unread is None else unread.parts
            if not self._stale:
                self._stale_after = self.last_good()
                self._stale_parts = frozenset()
                self._stale_settled = None
            if unread is not None:
                self._stale_settled = unread.settled
            more = not parts <= self._stale_parts
            self._stale_parts = parts
            clause = None if unread is None else unread.clause
            # What is wrong now, which names less once one part of several is read again.
            self.trouble = mail.stale(
                self.name, minutes, at=self.trusted_now(), unread=clause
            ).detail
            if more:
                self.log.warning(
                    "%s are stale: %s for over %d minutes",
                    self.name,
                    clause or "no successful fetch",
                    minutes,
                )
                event = mail.stale(self.name, minutes, at=self.trusted_now(), unread=clause)
        elif self._stale:
            self.trouble = None
            self.log.info("%s are current again", self.name)
            event = mail.current(
                self.name,
                at=self.trusted_now(),
                last=self._stale_after,
                settled=self._stale_settled,
            )
        self._stale = stale
        if event is not None and self.mailer is not None:
            self.mailer.report(event)

    def _same_point(self) -> bool:
        recorded = None
        try:
            text = self._point_path.read_text(encoding="utf-8")
            recorded, self.point_note = recorded_point(text)
            self.point_mark = recorded_mark(text)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            # Unreadable is not a move: keep the state, as the alerts do.
            self.log.warning(
                "Could not read %s (%s); keeping the %s state",
                self.point_file,
                type(e).__name__,
                self.name,
            )
            self._point_recorded = False
            return True
        if recorded == self._point:
            return True
        # Another point, or none recorded: its items are not this one's, and nor is
        # what was kept beside it.
        self._point_recorded = False
        self.point_note = None
        self.point_mark = None
        try:
            if self._state_path.exists():
                self.log.warning(
                    "%s %s; tracking %s from nothing",
                    self.state_file,
                    "has no recorded location"
                    if recorded is None
                    else "was kept for another location",
                    self.name,
                )
                self._write(self._state_text())
            self._record_point()
        except OSError as e:
            self._unsaved = self._state_path.exists()
            self._point_failed(e)
        return False

    def keep_with_point(self, note: str) -> None:
        """Keep ``note`` on the point file's second line, written after the next save.

        The point file is owner-only and already holds the coordinates, so it is the
        one place for something that places the home as closely. A new note gets a new
        mark, and the state is saved with that mark before the point file is written,
        even when nothing else in it changed.
        """
        if note != self.point_note:
            self.point_note = note
            self.point_mark = secrets.token_hex(8)
            self._point_recorded = False
            self._unsaved = True

    def _record_point(self) -> None:
        note = f"{self.point_note}\n" if self.point_note else ""
        if self.point_note and self.point_mark:
            note += f"{self.point_mark}\n"
        write_atomic(self._point_path, f"{self._point}\n{note}", private=True)
        self._point_recorded = True
        self._point_warned = False

    def _point_failed(self, error: OSError) -> None:
        if not self._point_warned:
            self.log.warning(
                "Could not record the location for %s (%s)", self.state_file, type(error).__name__
            )
        self._point_warned = True

    def _load(self) -> tuple[dict[str, Any], dict[str, datetime], list[Delivery], Sent]:
        if not self._same_point():
            return {}, {}, [], {}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, {}, [], {}
        except (OSError, ValueError, RecursionError) as e:
            data = e
        try:
            if isinstance(data, Exception):
                raise data
            if data.get("version") != STATE_VERSION:
                raise ValueError("unknown version")
            loaded = (
                {k: self.item_type.model_validate(v) for k, v in data["items"].items()},
                {k: _ENDED.validate_python(v) for k, v in data.get("ended", {}).items()},
                [Delivery.model_validate(d) for d in data.get("outbox", [])],
                _SENT.validate_python(data.get("sent", {})),
            )
            self.restore(data)
            return loaded
        except (
            OSError,
            ValueError,
            RecursionError,
            KeyError,
            TypeError,
            AttributeError,
            ValidationError,
        ) as e:
            # Starting empty means items a trigger matches now are reported as
            # started again, which is better than not reporting them at all.
            self.log.warning(
                "Could not read %s (%s); tracking %s from nothing",
                self.state_file,
                type(e).__name__,
                self.name,
            )
            return {}, {}, [], {}

    def _state_text(self) -> str:
        state = {
            "version": STATE_VERSION,
            "items": {k: v.model_dump(mode="json") for k, v in self.items.items()},
            "ended": {k: v.isoformat() for k, v in self.ended.items()},
            # Target ids, never URLs.
            "outbox": [d.model_dump(mode="json") for d in self.sender.pending],
            "sent": _SENT.dump_python(self.sent, mode="json"),
            **self.extra_state(),
        }
        return json.dumps(state, indent=2) + "\n"

    def extra_state(self) -> dict[str, Any]:
        """Return what a source keeps in its state file besides the shared fields."""
        return {}

    def restore(self, data: Mapping[str, Any]) -> None:
        """Take back what :meth:`extra_state` saved; raise if it cannot be read."""
        return None

    def _write(self, text: str) -> None:
        # Private, like the alert state: it is weather at the home.
        write_atomic(self._state_path, text, private=True)
