"""Callbacks: a receiving automation saying it ran, and everything in it succeeded.

A delivery from a trigger that expects a callback carries a URL holding a token, and
with an MQTT broker set, a topic holding it. The automation's last action posts to the
one or publishes to the other. The token is the whole of the authentication, so
it is treated like a target URL: never logged, and never stored. It is derived from the
delivery's id with a key kept in its own owner-only file, so every try of one delivery
carries the same token, and a callback for a try whose answer was lost still counts.

What is waited for is kept in ``callbacks.json``, owner-only, so a restart neither
forgets a delivery that was answered nor turns away its callback. Each record is in one
of these states:

- ``sending``: tries are under way. There is no timer yet, so a delivery waiting to be
  tried again is not reported as missed.
- ``waiting``: a try was answered. The timeout counts from when that try was sent, which
  is the ``expires_at`` its payload carried.
- ``missed``: the timeout passed, and that was reported: to the failure email, and in
  the app to Home Assistant as a notification.
- ``failed``: every try failed, and that was reported the same way.
- ``confirmed``: the callback came while tries were still under way. The sender stops
  trying: sending again could run the automation twice. It is kept until the outbox is
  saved without its delivery, so a restart in between does not send it again.

A callback is late once its being missed has been reported, and is accepted as
late for :data:`LATE_WINDOW` after the last try's ``expires_at``. After that its token
is forgotten, and so is a token whose callback came.

Two clocks, each for its own quantity. The wall clock, as the sender reads it, gives
``sent_at`` and ``expires_at``, which are stored and sent. Within one run every
deadline, the timeout and the late window alike, is kept on the monotonic clock, so a
clock put right by NTP does not move it. A stored deadline is read against the wall
clock only once, when :meth:`Callbacks.start` turns it into a monotonic one; each
source's poller calls that at its first good poll, by the time the service trusts
(:class:`stormhook.clock.TrustedClock`), since a Raspberry Pi's clock can be far off
until NTP syncs. The failure email's times come from that clock too.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from collections.abc import Callable, Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import AwareDatetime, BaseModel, TypeAdapter, ValidationError

from stormhook import mail
from stormhook.clock import stamp
from stormhook.sources import nws_alerts
from stormhook.storage import write_atomic

if TYPE_CHECKING:
    from stormhook.history import History

KEY_FILE = "callback.key"
CALLBACKS_FILE = "callbacks.json"
KEY_BYTES = 32
# A callback's body, or its MQTT message, bigger than this is not one stormhook can read.
BODY_LIMIT = 16 * 1024
# How long after the timeout a late callback is still taken and reported.
LATE_WINDOW = timedelta(hours=24)
# The source of a record saved before records named one.
DEFAULT_SOURCE = nws_alerts.SOURCE
# A callback's token, as :func:`token_for` and :func:`new_token` make it. An MQTT topic
# is one of stormhook's only if it ends in this; the blueprints check a topic by the same.
TOKEN = re.compile(r"cb_[A-Za-z0-9_-]{43}")

log = logging.getLogger("stormhook.callbacks")

State = Literal["sending", "waiting", "missed", "failed", "confirmed"]
Said = Literal["succeeded", "failed"]


class CallbackKeyError(Exception):
    """``callback.key`` exists but cannot be used. Its text names the file, never a key."""


def _utcnow() -> datetime:
    return datetime.now(UTC)


def load_key(directory: Path) -> bytes:
    """Return the callback key, making it on the first start.

    A key file that exists but cannot be read, or does not hold a key, stops stormhook
    rather than being replaced: a new key would turn away every callback still due. A
    new key that cannot be saved is used for this run only, with a warning.
    """
    path = directory / KEY_FILE
    try:
        text = path.read_text(encoding="ascii")
    except FileNotFoundError:
        key = secrets.token_bytes(KEY_BYTES)
        try:
            write_atomic(path, key.hex() + "\n", private=True)
        except OSError as e:
            # As with the state file, a failing disk must not stop stormhook. The key
            # lasts this run; callbacks still due at a restart are then turned away.
            log.warning(
                "Could not save %s (%s); callbacks due at a restart will not be taken",
                KEY_FILE,
                type(e).__name__,
            )
        return key
    except (OSError, UnicodeDecodeError) as e:
        raise CallbackKeyError(f"{KEY_FILE} cannot be read ({type(e).__name__})") from None
    try:
        key = bytes.fromhex(text.strip())
    except ValueError:
        key = b""
    if len(key) != KEY_BYTES:
        raise CallbackKeyError(f"{KEY_FILE} does not hold a {KEY_BYTES}-byte key in hex")
    return key


def ways(
    token: str, expires_at: str, *, base_url: str | None, mqtt_topic: str | None
) -> dict[str, str | None] | None:
    """Return a payload's ``delivery.callback``: each way ``token`` can come back, or None.

    ``mqtt_topic`` is the one callbacks come under. A way that is not set up is null.
    """
    if base_url is None and mqtt_topic is None:
        return None
    return {
        "url": None if base_url is None else f"{base_url.rstrip('/')}/callbacks/{token}",
        "mqtt_topic": None if mqtt_topic is None else f"{mqtt_topic}/{token}",
        "expires_at": expires_at,
    }


def read_body(body: bytes) -> tuple[Said, str | None] | None:
    """Read what a callback says: a status and an optional reason. None if unreadable."""
    if len(body) > BODY_LIMIT:
        return None
    try:
        data: Any = json.loads(body)
    except ValueError, RecursionError:
        return None
    if not isinstance(data, dict):
        return None
    status, reason = data.get("status"), data.get("reason")
    if status not in ("succeeded", "failed") or not (reason is None or isinstance(reason, str)):
        return None
    return ("succeeded", None) if status == "succeeded" else ("failed", reason)


def token_for(key: bytes, delivery_id: str) -> str:
    """Return the callback token for one delivery: the same for every try of it."""
    mac = hmac.new(key, delivery_id.encode(), hashlib.sha256).digest()
    return "cb_" + base64.urlsafe_b64encode(mac).rstrip(b"=").decode("ascii")


def new_token() -> str:
    """Return a token in a delivery's shape that belongs to none: a test's, held in memory."""
    return "cb_" + secrets.token_urlsafe(32)


class Record(BaseModel):
    """One delivery whose callback is due, in the names the owner configured."""

    delivery: str
    trigger: str
    trigger_name: str
    transition: str
    # The item as the failure email names it: an alert's event and id, say.
    item: str
    target: str
    state: State
    # The latest try's: when the timeout ends, then when a late callback stops counting.
    # With its zone, since a time without one cannot be compared with the clock.
    expires_at: AwareDatetime
    # False when stormhook stopped while a try was under way and then lost the outbox
    # that would have sent it again, so it is not known whether the receiver answered.
    answered: bool = True
    # The source whose outbox holds the delivery: each source saves its own.
    source: str = DEFAULT_SOURCE

    def about(self) -> mail.About:
        """Name the delivery for the failure email."""
        return mail.About(self.trigger, self.trigger_name, self.transition, self.item, self.target)


_RECORDS = TypeAdapter(list[Record])


class Callbacks:
    """Hands out callback URLs, waits for the callbacks, and reports what did not come."""

    def __init__(
        self,
        directory: Path,
        key: bytes,
        *,
        base_url: str | None,
        mqtt_topic: str | None = None,
        mqtt_heard: Callable[[], bool] | None = None,
        timeout: float,
        report: Callable[[mail.Event], None] | None = None,
        clock: Callable[[], datetime] = _utcnow,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Load what was waited for before a restart. Nothing is timed until :meth:`start`.

        ``mqtt_topic`` is the topic callbacks come under, if an MQTT broker is set, and
        ``mqtt_heard`` says whether one published there would be taken: see
        :attr:`over_mqtt`.
        ``report`` takes each event the failure email is about; the service passes it
        on to the mailer and to Home Assistant's notifications, where there are any.
        ``clock`` is the wall
        clock the sender stamps its tries with. A restored record's callback is taken
        before :meth:`start`, but is not judged late until then.
        """
        self._path = directory / CALLBACKS_FILE
        self._key = key
        self._base_url = base_url
        self._mqtt_topic = mqtt_topic
        self._mqtt_heard = mqtt_heard
        self._timeout = timeout
        self.report = report
        self._clock = clock
        # The failure email's times; the service replaces it with the time it trusts.
        self.event_clock: Callable[[], datetime] = clock
        self._monotonic = monotonic
        self._records: dict[str, Record] = {r.delivery: r for r in self._load()}
        # Loaded, and not yet set against the outbox by start(): any of them may still
        # be sent again.
        self._restored = set(self._records)
        # When each delivery's latest try was sent, and its deadline: monotonic.
        self._sent: dict[str, float] = {}
        self._deadline: dict[str, float] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._saves: set[asyncio.Task[None]] = set()
        self._save_lock = asyncio.Lock()
        self._save_warned = False
        self.missed = 0
        # Told how each wait ended, for the settings UI's history; set by the service.
        self.history: History | None = None

    @property
    def records(self) -> list[Record]:
        """What is waited for, or still taken late, in no particular order."""
        return list(self._records.values())

    async def saved(self) -> bool:
        """Wait for the saves under way, and say whether a restart would know what this does."""
        async with self._save_lock:
            return not self._save_warned

    @property
    def over_mqtt(self) -> bool:
        """Whether a delivery sent now is given the MQTT topic to call back on.

        Not while there is a URL to call back and stormhook has not been able to listen
        to the broker for a while: the receiver prefers the topic, and a callback
        published where nobody listens is a callback lost. With no URL the topic is the
        only way, and the broker keeps what is published there until stormhook is back.
        """
        if self._mqtt_topic is None:
            return False
        return self._base_url is None or self._mqtt_heard is None or self._mqtt_heard()

    def payload(self, delivery: str, sent_at: datetime) -> dict[str, str | None] | None:
        """Return the payload's ``delivery.callback`` for a try sent at ``sent_at``.

        None with no way to call back, which the configuration refuses for a trigger
        that expects it.
        """
        return ways(
            token_for(self._key, delivery),
            stamp(sent_at + timedelta(seconds=self._timeout)),
            base_url=self._base_url,
            mqtt_topic=self._mqtt_topic if self.over_mqtt else None,
        )

    def confirmed(self, delivery: str) -> bool:
        """Whether the automation called back while tries were still under way."""
        record = self._records.get(delivery)
        return record is not None and record.state == "confirmed"

    def start(self, pending: Iterable[str], *, source: str = DEFAULT_SOURCE) -> None:
        """Time what ``source`` waited for before a restart, given its outbox's ids.

        Called once for each source, by a clock that can be trusted: its poller calls it
        at its first good poll, before anything is sent. Records kept for another
        source's outbox are left to that source's own call, or for a source with no
        poller to :meth:`start_unpolled`. A delivery still in the outbox is tried again
        with the same token, so its record goes back to ``sending``, however old and
        whatever state a stop between its save and the outbox's left it in, and a
        callback before the next try stops that try. One that is not in the outbox was
        answered before the restart: its timeout runs from its last try, and if that
        passed while stormhook was down, the failure email goes now. A record past the
        late window is dropped, after that email if it never went.

        A ``sending`` record whose delivery is not in the outbox means the outbox was
        lost (a changed location, or a state file that could not be read), since a
        record leaves ``sending`` before its delivery leaves the outbox. Its callback
        is still taken, and a miss is reported as not known to have been answered.
        """
        pending = set(pending)
        mine = [r for r in self._records.values() if r.source == source]
        self._restored.difference_update(r.delivery for r in mine)
        now = self.event_clock()
        mono = self._monotonic()
        for record in mine:
            if record.delivery in pending:
                if record.state != "confirmed":
                    record.state = "sending"
                continue
            deadline = mono + (record.expires_at - now).total_seconds()
            self._deadline[record.delivery] = deadline
            if record.state == "confirmed":
                self._remove(record.delivery)
                continue
            if record.state == "sending":
                record.state = "waiting"
                record.answered = False
            if mono > deadline + LATE_WINDOW.total_seconds():
                if record.state == "waiting":
                    # Missed while stormhook was down, too long ago to take a late
                    # callback, but the miss is still reported.
                    self._expire(record.delivery)
                self._remove(record.delivery)
            elif record.state == "waiting":
                self._time(record.delivery, max(0.0, deadline - mono))
            else:
                self._time_drop(record.delivery, deadline - mono)
        self._save_soon()

    def start_unpolled(self, source: str) -> None:
        """Time what ``source`` waited for before a restart, for a source with no poller.

        Its outbox is not read, so what was answered or reported is timed as by
        :meth:`start`, and a record still being sent, or confirmed, is left as it is,
        since its delivery may still be in that outbox: dropped, a confirmation would
        let a later run send the delivery again. Such a record's token still stops
        working at the end of its late window, counted from its ``expires_at``. Its
        source's poller resets that if it sends the delivery again.
        """
        held = [
            r.delivery
            for r in self._records.values()
            if r.source == source and r.state in {"sending", "confirmed"}
        ]
        self.start(held, source=source)
        now = self.event_clock()
        mono = self._monotonic()
        for delivery in held:
            left = (self._records[delivery].expires_at - now).total_seconds()
            self._deadline.setdefault(delivery, mono + left)

    def stop(self) -> None:
        """Stop the timers. What is waited for stays on disk for the next start."""
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()

    async def sending(
        self, delivery: str, about: mail.About, sent_at: datetime, *, source: str = DEFAULT_SOURCE
    ) -> None:
        """Record a try about to be sent at ``sent_at``. On disk before it goes.

        ``source`` is the source whose outbox holds the delivery.
        """
        record = self._records.get(delivery)
        if record is not None and record.state == "confirmed":
            return
        self._records[delivery] = Record(
            delivery=delivery,
            trigger=about.trigger,
            trigger_name=about.trigger_name,
            transition=about.transition,
            item=about.item,
            target=about.target,
            state="sending",
            expires_at=sent_at + timedelta(seconds=self._timeout),
            source=source,
        )
        self._sent[delivery] = sent = self._monotonic()
        self._deadline[delivery] = sent + self._timeout
        self._cancel(delivery)
        await self._save()

    async def answered(self, delivery: str) -> None:
        """Start the timeout for a try the receiver answered. On disk before it returns."""
        record = self._records.get(delivery)
        if record is None:
            return
        if record.state == "confirmed":
            # The callback came first; nothing is left to wait for. Kept until the
            # outbox lets the delivery go: see settled().
            return
        record.state = "waiting"
        mono = self._monotonic()
        deadline = self._deadline.setdefault(delivery, mono + self._timeout)
        self._time(delivery, max(0.0, deadline - mono))
        await self._save()

    async def gave_up(self, delivery: str, about: mail.About, outcome: str) -> None:
        """Report a delivery to a callback-expecting trigger's target that failed.

        A callback that came while it was tried says the automation ran, so then there
        is nothing to report. Otherwise its token is still taken, late, in case one of
        the tries arrived after all.
        """
        record = self._records.get(delivery)
        if record is not None and record.state == "confirmed":
            return
        if record is not None:
            record.state = "failed"
            mono = self._monotonic()
            # One kept for the outbox at a restart has no deadline until it is tried.
            left = (record.expires_at - self.event_clock()).total_seconds()
            deadline = self._deadline.setdefault(delivery, mono + left)
            self._time_drop(delivery, deadline - mono)
            await self._save()
        self._raise(mail.delivery_failed(about, outcome, at=self.event_clock()))

    def dropped(self, deliveries: Iterable[str]) -> None:
        """Forget deliveries the sender dropped, or that no longer expect a callback.

        A confirmed one stays until :meth:`settled`: forgotten first, a restart before
        the outbox is saved would send its delivery again.
        """
        changed = False
        for delivery in deliveries:
            record = self._records.get(delivery)
            if record is not None and record.state != "confirmed":
                self._remove(delivery)
                changed = True
        if changed:
            self._save_soon()

    def settled(self, pending: Iterable[str], *, source: str = DEFAULT_SOURCE) -> None:
        """Forget confirmations whose delivery is gone from ``source``'s outbox on disk.

        Each poller calls this after each save of its outbox that succeeded, with the
        ids that save wrote. Another source's confirmations wait for its own saves.
        """
        pending = set(pending)
        done = [
            r.delivery
            for r in self._records.values()
            if r.source == source and r.state == "confirmed" and r.delivery not in pending
        ]
        for delivery in done:
            self._remove(delivery)
        if done:
            self._save_soon()

    def known(self, token: str) -> bool:
        """Whether ``token`` is one a callback is still taken for."""
        return self._find(token) is not None

    async def receive(self, token: str, said: Said, reason: str | None) -> bool:
        """Take a callback. Return False for a token that is unknown or already used.

        The reason is the receiver's own text: it goes into the failure email, as plain
        text, and never into the log. It counts before this first waits, which is for the
        save: see :meth:`saved` for whether that got through.
        """
        record = self._find(token)
        if record is None:
            return False
        about = record.about()
        at = self.event_clock()
        late = record.state in {"missed", "failed"}
        log.info(
            "Callback for delivery %s: trigger %s's automation %s%s",
            record.delivery,
            record.trigger,
            "succeeded" if said == "succeeded" else "reported a failure",
            " (late)" if late else "",
        )
        if record.state == "sending" or record.delivery in self._restored:
            # Called back between tries, or before a restart's outbox is checked: the
            # sender sees this before its next one.
            record.state = "confirmed"
        else:
            self._remove(record.delivery)
        if said == "failed":
            self._raise(mail.callback_failed(about, reason, at=at, late=late))
        elif late:
            self._raise(mail.callback_late(about, at=at))
        if self.history is not None:
            self.history.settle(
                record.delivery,
                "Sent; the automation called back late"
                if said == "succeeded" and late
                else "Sent, and the automation called back"
                if said == "succeeded"
                else "Sent; the automation called back to say it failed",
                "sent" if said == "succeeded" else "failed",
            )
        await self._save()
        return True

    def _find(self, token: str) -> Record | None:
        if not token.isascii():
            # Never one of ours, and compare_digest refuses to compare it.
            return None
        found = None
        # Every record is compared, in constant time, so the time taken says nothing
        # about which token was close.
        for record in self._records.values():
            if hmac.compare_digest(token_for(self._key, record.delivery), token):
                found = record
        if found is None or found.state == "confirmed":
            return None
        deadline = self._deadline.get(found.delivery)
        if deadline is not None and self._monotonic() > deadline + LATE_WINDOW.total_seconds():
            return None
        return found

    def _remove(self, delivery: str) -> None:
        self._records.pop(delivery, None)
        self._sent.pop(delivery, None)
        self._deadline.pop(delivery, None)
        self._cancel(delivery)

    def _time(self, delivery: str, seconds: float) -> None:
        self._cancel(delivery)
        loop = asyncio.get_running_loop()
        self._timers[delivery] = loop.call_later(seconds, self._expire, delivery)

    def _time_drop(self, delivery: str, seconds: float) -> None:
        """Forget a missed or failed record once the late window after ``seconds`` ends."""
        self._cancel(delivery)
        loop = asyncio.get_running_loop()
        late = max(0.0, seconds + LATE_WINDOW.total_seconds())
        self._timers[delivery] = loop.call_later(late, self._drop_late, delivery)

    def _drop_late(self, delivery: str) -> None:
        self._timers.pop(delivery, None)
        record = self._records.get(delivery)
        if record is not None and record.state in {"missed", "failed"}:
            self._remove(delivery)
            self._save_soon()

    def _cancel(self, delivery: str) -> None:
        timer = self._timers.pop(delivery, None)
        if timer is not None:
            timer.cancel()

    def _expire(self, delivery: str) -> None:
        self._timers.pop(delivery, None)
        record = self._records.get(delivery)
        if record is None or record.state != "waiting":
            return
        record.state = "missed"
        self.missed += 1
        log.warning(
            "No callback for delivery %s in time: trigger %s reported %s to target %s, %s",
            record.delivery,
            record.trigger,
            record.transition,
            record.target,
            record.item,
        )
        self._raise(
            mail.callback_missed(record.about(), at=self.event_clock(), answered=record.answered)
        )
        if self.history is not None:
            self.history.settle(delivery, "Sent; no callback came in time", "failed")
        deadline = self._deadline.get(delivery)
        if deadline is not None:
            self._time_drop(delivery, deadline - self._monotonic())
        self._save_soon()

    def _raise(self, event: mail.Event) -> None:
        if self.report is not None:
            self.report(event)

    def _load(self) -> list[Record]:
        try:
            text = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as e:
            log.warning(
                "Could not read %s (%s); starting with no callbacks due",
                CALLBACKS_FILE,
                type(e).__name__,
            )
            return []
        try:
            data: Any = json.loads(text)
            return _RECORDS.validate_python(data.get("records", []))
        except (ValueError, AttributeError, ValidationError) as e:
            log.warning(
                "%s is not valid (%s); starting with no callbacks due",
                CALLBACKS_FILE,
                type(e).__name__,
            )
            return []

    def _save_soon(self) -> None:
        try:
            task = asyncio.get_running_loop().create_task(self._save())
        except RuntimeError:
            # No loop yet: the next save writes it.
            return
        self._saves.add(task)
        task.add_done_callback(self._saves.discard)

    async def _save(self) -> None:
        """Write what is waited for, owner-only. A failure is logged once, then borne.

        As with deliveries, a failing disk must not stop a callback from counting: the
        records stay in memory, and only a restart would forget them.

        Once begun, a save goes on even if whoever waits for it is cancelled. The write is
        in a thread, which nothing stops, so the next one has to wait for it all the same.
        """
        save = asyncio.create_task(self._write(), eager_start=True)
        if not save.done():
            self._saves.add(save)
            save.add_done_callback(self._saves.discard)
        await asyncio.shield(save)

    async def _write(self) -> None:
        async with self._save_lock:
            # Taken now, in turn, so a save never writes an older picture than the last.
            records = [r.model_dump(mode="json") for r in self._records.values()]
            text = json.dumps({"version": 1, "records": records}, indent=2) + "\n"
            try:
                await asyncio.to_thread(write_atomic, self._path, text, private=True)
            except OSError as e:
                if not self._save_warned:
                    log.warning(
                        "Could not save %s (%s); callbacks due are kept in memory only",
                        CALLBACKS_FILE,
                        type(e).__name__,
                    )
                    self._save_warned = True
            else:
                self._save_warned = False

    async def flush(self) -> None:
        """Wait for the saves already under way.

        Each poller calls this before it saves its outbox, so a record the sender
        dropped is off disk before its delivery is: a restart between the two then
        never takes a delivery that was never sent for one that was answered.
        """
        if self._saves:
            await asyncio.gather(*list(self._saves), return_exceptions=True)

    async def aclose(self) -> None:
        """Stop the timers and finish any save under way."""
        self.stop()
        if self._saves:
            await asyncio.gather(*self._saves, return_exceptions=True)
