"""Polling NWS alerts for the configured point and delivering what triggers report.

Each transition a trigger reports is queued as a delivery, saved in the state file with
the alerts, and then sent by :class:`stormhook.delivery.Sender`. What is queued is
logged, naming the trigger, its target and the alert, and never the location or any
target's URL. :class:`stormhook.callbacks.Callbacks` waits for the callbacks of the
triggers that expect one. If email is set up, the alerts going stale and coming back,
and what goes wrong with a delivery or a callback, are reported to the owner by
:class:`stormhook.mail.Mailer`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
from pydantic import TypeAdapter, ValidationError

from stormhook import mail
from stormhook.callbacks import Callbacks, load_key
from stormhook.config import Settings
from stormhook.delivery import Delivery, Sender, Sent, plan
from stormhook.sources import nws_alerts
from stormhook.sources.nws_alerts import AlertItem, FetchError
from stormhook.storage import write_atomic
from stormhook.tracking import Change, Ended, diff

STATE_FILE = "nws-alerts.json"
# The point the state was kept for, beside it. Owner-only like secrets.toml, which
# holds the same coordinates; the state file itself never does.
POINT_FILE = "nws-alerts.point"
STATE_VERSION = 1
# The API's own advice: alerts no more often than every 30 seconds.
POLL_SECONDS = 30.0
TIMEOUT_SECONDS = 20.0
# The whole request, beyond any one read; longer than a read's own timeout so a
# plain stall is reported as that, and shorter than the interval.
DEADLINE_SECONDS = 25.0
# How far the wall clock may be from the API's before the API's is used instead. The
# alerts are cached for seconds, so a Date this old is never the cache's doing.
CLOCK_TOLERANCE = timedelta(minutes=5)
# How close the two must come before the system clock is trusted again.
CLOCK_AGREES = timedelta(minutes=1)
# How often staleness is checked besides after each poll, so a poll that hangs still
# gets the alerts reported stale.
WATCH_SECONDS = 30.0

log = logging.getLogger("stormhook.nws_alerts")

_SENT: TypeAdapter[Sent] = TypeAdapter(Sent)

# httpx2 logs every request's URL at INFO, and this URL holds the location.
for _name in ("httpx2", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.WARNING)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("a time without a zone")
    return parsed


class AlertsPoller:
    """Keeps the alerts at the point, and the triggers' view of them, up to date."""

    def __init__(
        self,
        settings: Settings,
        data_dir: Path,
        *,
        client: httpx2.AsyncClient | None = None,
        delivery_client: httpx2.AsyncClient | None = None,
        clock: Callable[[], datetime] = _utcnow,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        interval: float = POLL_SECONDS,
        mailer: mail.Mailer | None = None,
        callback_key: bytes | None = None,
    ) -> None:
        """Set up from loaded settings, which must hold a location and a contact.

        ``client`` fetches the alerts and ``delivery_client`` calls the targets; they
        are kept apart so the contact address can only ever go to the NWS. ``mailer``
        sends the failure email, if email is set up. ``callback_key`` is the key
        callback tokens are made with; without one it is read from ``data_dir``, or
        made there, and :class:`stormhook.callbacks.CallbackKeyError` says it cannot be.
        """
        location, contact = settings.secrets.location, settings.secrets.contact
        if location is None or contact is None:
            raise ValueError("polling needs a location and a contact address")
        self._settings = settings
        self._latitude, self._longitude = location.latitude, location.longitude
        self._contact = contact.email
        self._state_path = data_dir / STATE_FILE
        self._point_path = data_dir / POINT_FILE
        self._client = client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._clock = clock
        self._monotonic = monotonic
        self._interval = interval
        self.mailer = mailer
        self.watch_seconds = WATCH_SECONDS
        # While the system clock is off: the API's time at the last answer, and the
        # monotonic clock then. Kept so the failure email, sent when no answer is
        # coming, still tells the time by the clock the alerts are judged by; carried
        # forward on the monotonic clock, since NTP may put the system clock right
        # before another answer says so.
        self._anchor: tuple[datetime, float] | None = None
        if mailer is not None:
            mailer.clock = self.trusted_now
        self._timer: asyncio.TimerHandle | None = None
        # The last good fetch before the alerts went stale, for the all-clear.
        self._stale_after: datetime | None = None
        # When alerts were last known fresh: the start, then each good fetch. On the
        # monotonic clock, since the wall clock steps when NTP first syncs, and a
        # Raspberry Pi has no clock of its own to start from.
        self._fresh_at = monotonic()
        # When the last request ended, which the wait before the next counts from.
        self._answered = self._fresh_at
        self._clock_off = False
        # The time alerts were last judged by: it does not step back by a little.
        self._judged: datetime | None = None
        self._failures = 0
        self._last_reason: str | None = None
        self._stale = False
        self._unsaved = False
        self._save_warned = False
        self._skipped: list[str] = []
        self._extra: list[str] = []
        self.missing: dict[str, int] = {}
        self.returning: set[str] = set()
        self.last_success: datetime | None = None
        self._point = f"{location.latitude:.4f},{location.longitude:.4f}"
        self._point_recorded = True
        self._point_warned = False
        self._save_lock = asyncio.Lock()
        self.callbacks = Callbacks(
            data_dir,
            callback_key if callback_key is not None else load_key(data_dir),
            base_url=settings.config.callbacks.base_url,
            timeout=settings.config.callbacks.timeout_seconds,
            report=mailer.report if mailer is not None else None,
            # Deadlines are stamped and read by the time alerts are judged by, since a
            # Pi's clock can be far off until NTP syncs.
            clock=self.trusted_now,
            monotonic=monotonic,
        )
        self.callbacks.event_clock = self.trusted_now
        self._callbacks_started = False
        self.sender = Sender(
            settings,
            save=self._save,
            client=delivery_client,
            clock=self.trusted_now,
            sleep=sleep,
            callbacks=self.callbacks,
        )
        self.items: dict[str, AlertItem] = {}
        self.ended: dict[str, Ended] = {}
        self.waiting: dict[str, AlertItem] = {}
        # What each trigger has started, by item id: see stormhook.delivery.plan.
        self.sent: Sent = {}
        self.items, self.ended, self.waiting, outbox, self.sent = self._load()
        # Not sent before the first good poll, which judges the alerts by a clock that
        # can be trusted and settles what is held: see Sender.settle.
        self.sender.add(outbox)

    async def poll_once(self) -> list[Change]:
        """Fetch once, record what changed, and queue what the triggers report.

        A failed fetch raises :class:`FetchError` and changes nothing. Only good
        responses count towards an alert ending; :func:`stormhook.tracking.diff` has
        the rule.

        Alerts are judged by the wall clock, unless it is more than
        :data:`CLOCK_TOLERANCE` from the time the API gives, as a Raspberry Pi's is
        until NTP first syncs; then by the API's, until the two agree within
        :data:`CLOCK_AGREES`. The time judged by never steps back by
        :data:`CLOCK_TOLERANCE` or less. Both are kept only while the poller runs.
        """
        served: list[datetime] = []
        try:
            body = await nws_alerts.fetch(
                self._client,
                latitude=self._latitude,
                longitude=self._longitude,
                contact=self._contact,
                deadline=DEADLINE_SECONDS,
                served=served,
            )
        finally:
            self._answered = self._monotonic()
        now = self._now(served[0] if served else None)
        skipped: list[str] = []
        extra: list[str] = []
        listing: list[str] = []
        over: dict[str, AlertItem] = {}
        current = nws_alerts.parse(
            body,
            now=now,
            # Recently ended alerts too, so an update naming one keeps its identity
            # across New Year and meets the hold-back for alerts that have ended. Only
            # those still remembered: tracking has forgotten the rest, and a version
            # parse still counted would keep a message that nothing then holds back.
            known={
                **{k: e.item for k, e in self.ended.items() if e.until > now},
                **self.items,
            },
            skipped=skipped,
            extra=extra,
            over=over,
            listing=listing,
        )
        # Each once per new pattern, not every 30 seconds while it lasts, and not
        # again because the feed listed the same things in another order.
        skipped.sort()
        extra.sort()
        if skipped and skipped != self._skipped:
            log.warning(
                "Left out %d alert(s) that could not be read (%s)",
                len(skipped),
                ", ".join(sorted(set(skipped))),
            )
        if extra and extra != self._extra:
            log.warning(
                "Left out %d further VTEC event(s) listed inside other alerts (%s)",
                len(extra),
                ", ".join(extra),
            )
        self._skipped, self._extra = skipped, extra
        # A tracked event another alert lists with an end still to come is still in
        # force, so it cannot end, whatever older message of its own is also listed.
        listed = set(self.items).intersection(listing)
        result = diff(
            self.items,
            current,
            now=now,
            missing=self.missing,
            complete=not skipped,
            listed=listed,
            ended=self.ended,
            returning=self.returning,
            over=over,
            waiting=self.waiting,
        )
        for key in sorted(result.returning - self.returning):
            log.info(
                "Holding back %s: it has ended, and is listed with the same or an older message",
                key,
            )
        # Marked before reporting, so a failure from here on still leaves the change
        # to be saved by a later poll rather than lost from the file. What has ended
        # counts too: a renewed memory that was never saved would lapse at a restart.
        # So does a later message an end is waiting on, which a restart would forget.
        if result.changes or result.ended != self.ended or result.waiting != self.waiting:
            self._unsaved = True
        self.items, self.missing, self.ended = result.tracked, result.missing, result.ended
        self.returning, self.waiting = result.returning, result.waiting
        self.last_success = now
        self._fresh_at = self._monotonic()
        triggers = self._settings.config.triggers
        deliveries, sent = plan(result.changes, self.items, self.sent, triggers)
        if deliveries or sent != self.sent:
            self._unsaved = True
        self.sent = sent
        self.sender.add(deliveries)
        if not self._callbacks_started:
            # What was waited for before a restart, timed by the clock just checked
            # against the API's, and before anything is sent. Once only, and never in
            # the way of sending: a fault here must not hold deliveries back.
            self._callbacks_started = True
            try:
                self.callbacks.start(d.id for d in self.sender.pending)
            except Exception as e:
                log.error(
                    "Could not time the callbacks due from before the restart (%s)",
                    type(e).__name__,
                )
        self._settle(set(current) | listed)
        self._report(deliveries)
        if self._unsaved:
            await self._save()
        # After the save, so a delivery is on disk before its first request; but
        # whether or not the save worked, since a failing disk must not silence a
        # warning. A restart before a later save succeeds may then send it again.
        self.sender.wake()
        if not self._point_recorded and not self._unsaved:
            # Recorded only once the state for this point is on disk, so the point
            # file never names this point beside state kept for another one.
            try:
                await asyncio.to_thread(self._record_point)
            except OSError as e:
                self._point_failed(e)
        return result.changes

    @property
    def stale(self) -> bool:
        """Whether no fetch has succeeded for longer than the configured limit.

        Worked out when asked, not when a poll ends, so a poll that never returns
        (a fetch or a write that hangs) still turns stale. Measured on the monotonic
        clock, so a step of the wall clock neither fakes staleness nor hides it.
        """
        limit = 60.0 * self._settings.config.staleness.nws_alerts_minutes
        return self._monotonic() - self._fresh_at > limit

    async def run(self) -> None:
        """Poll, and send what the triggers report, until cancelled.

        No single failure stops polling. Each request is made the interval after the
        last one ended, so the time a good poll spends saving its state does not widen
        the gap between requests. The failure email runs beside it, if set up, and
        staleness is also checked on a timer, so a poll that hangs is still reported.
        """
        # Any one ending stops them all. Not a TaskGroup: that would report the end as
        # an ExceptionGroup, and the log line for it names only the exception's type.
        tasks = {
            asyncio.create_task(self.sender.run(), name="deliveries"),
            asyncio.create_task(self._poll(), name="polls"),
        }
        if self.mailer is not None:
            tasks.add(asyncio.create_task(self.mailer.run(), name="email"))
        loop = asyncio.get_running_loop()
        self._timer = loop.call_later(self.watch_seconds, self._watch, loop)
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self._timer.cancel()
            self.callbacks.stop()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _watch(self, loop: asyncio.AbstractEventLoop) -> None:
        # A timer rather than a task: rescheduled first, so a check that fails does
        # not end it, and with nothing to await, so it keeps its pace whatever a poll
        # is waiting on.
        self._timer = loop.call_later(self.watch_seconds, self._watch, loop)
        try:
            self._check_staleness()
        except Exception as e:
            log.error("Checking NWS alerts for staleness failed (%s)", type(e).__name__)

    async def _poll(self) -> None:
        while True:
            try:
                await self.poll_once()
            except FetchError as e:
                self._failed(f"Could not fetch NWS alerts: {e}")
            except Exception as e:
                # Polling must outlive a bug as well as an odd response. The type
                # only: the text of an unexpected exception could quote anything.
                self._failed(f"Polling NWS alerts failed ({type(e).__name__})")
            else:
                self._succeeded()
            self._check_staleness()
            waited = self._monotonic() - self._answered
            await asyncio.sleep(max(0.0, self._interval - waited))

    async def aclose(self) -> None:
        """Release the HTTP clients, and finish saving what callbacks are due."""
        try:
            await self._client.aclose()
        finally:
            try:
                await self.sender.aclose()
            finally:
                await self.callbacks.aclose()

    async def _save(self) -> None:
        """Write the state file, deliveries included, and say once if it fails.

        Both a poll and a finished delivery save, so one waits for the other, and
        the text is taken only once it is this save's turn. The write and its fsyncs
        happen off the event loop, so a slow SD card cannot stall /health.
        """
        # A callback record the sender dropped goes off disk before its delivery does;
        # a confirmed one only after: see Callbacks.settled.
        await self.callbacks.flush()
        async with self._save_lock:
            try:
                outbox = [d.id for d in self.sender.pending]
                await asyncio.to_thread(self._write, self._state_text())
                self._unsaved = False
                self._save_warned = False
                # Only now may a confirmation whose delivery has gone be forgotten.
                self.callbacks.settled(outbox)
            except OSError as e:
                # Polling and delivering go on, and the save is retried on every poll
                # until it succeeds; until then a restart would report these changes
                # again.
                self._unsaved = True
                if not self._save_warned:
                    log.warning("Could not save %s (%s)", STATE_FILE, type(e).__name__)
                self._save_warned = True

    def trusted_now(self) -> datetime:
        """Return the time now by the clock the alerts are judged by.

        The system clock, or while it is off the NWS API's time as of the last answer,
        carried forward on the monotonic clock.
        """
        if self._anchor is None:
            return self._clock()
        api, then = self._anchor
        return api + timedelta(seconds=self._monotonic() - then)

    def _now(self, api: datetime | None) -> datetime:
        wall = self._clock()
        off = abs(api - wall) if api is not None else None
        # Trusted again only once the two agree well within the tolerance, so a clock
        # near it is not trusted and distrusted by turns as latency varies.
        if off is not None and off > CLOCK_TOLERANCE and not self._clock_off:
            log.warning(
                "The system clock is %d minutes off the NWS API's; judging alerts by"
                " the API's time",
                round(off.total_seconds() / 60),
            )
            self._clock_off = True
        elif off is not None and off <= CLOCK_AGREES and self._clock_off:
            log.info("The system clock agrees with the NWS API again")
            self._clock_off = False
        if api is not None:
            self._anchor = (api, self._monotonic()) if self._clock_off else None
            now = api if self._clock_off else wall
        else:
            # No Date to check by: while the system clock is known to be off, the API's
            # last time carried forward, not the clock it was found to be off from.
            now = self.trusted_now()
        # Nor does the time step back by a little when one clock is traded for the
        # other: an alert ended a minute ago would be in force again, and start again.
        # A larger step back is a clock put right, and is followed.
        last = self._judged
        if last is not None and timedelta(0) < last - now <= CLOCK_TOLERANCE:
            now = last
        self._judged = now
        return now

    def _settle(self, listed: set[str]) -> None:
        """Drop what is queued for alerts that came and went unannounced; log it."""
        dropped = self.sender.settle(self.items, listed)
        if dropped:
            self._unsaved = True
        for trigger, item, target in sorted({d.lane for d in dropped}):
            lane = [d for d in dropped if d.lane == (trigger, item, target)]
            changed = any(d.end_reason == "trigger_changed" for d in lane)
            log.warning(
                "Dropped %d delivery(ies) for trigger %s, %s to target %s: %s before its"
                " start could be sent",
                len(lane),
                trigger,
                item,
                target,
                "the trigger stopped reporting it there" if changed else "it ended",
            )

    def _report(self, deliveries: list[Delivery]) -> None:
        for d in deliveries:
            log.info(
                "Trigger %s reports %s to target %s: %s %s%s (delivery %s)",
                d.trigger,
                d.transition,
                d.target,
                d.item.event,
                d.item.id,
                f" ({d.end_reason})" if d.end_reason else "",
                d.id,
            )

    def _failed(self, message: str) -> None:
        self._failures += 1
        # Once per cause: a run of the same failure is one line, but a new cause
        # during it is not hidden behind the first.
        if message != self._last_reason:
            log.warning("%s", message)
        self._last_reason = message

    def _succeeded(self) -> None:
        if self._failures:
            # Not "fetched": a failure counted here may have come after a good fetch.
            log.info(
                "Polling NWS alerts works again after %d failed attempt%s",
                self._failures,
                "" if self._failures == 1 else "s",
            )
        self._failures = 0
        self._last_reason = None

    def _check_staleness(self) -> None:
        stale = self.stale
        minutes = self._settings.config.staleness.nws_alerts_minutes
        event = None
        if stale and not self._stale:
            log.warning("NWS alerts are stale: no successful fetch for over %d minutes", minutes)
            event = mail.stale("NWS alerts", minutes, at=self.trusted_now())
            self._stale_after = self.last_success
        elif self._stale and not stale:
            log.info("NWS alerts are current again")
            event = mail.current("NWS alerts", at=self.trusted_now(), last=self._stale_after)
        self._stale = stale
        if event is not None and self.mailer is not None:
            self.mailer.report(event)

    def _same_point(self) -> bool:
        recorded = None
        try:
            recorded = self._point_path.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            # Unreadable or undecodable is not a move: keep the state rather than
            # report every alert in force as started again, or fail to start. The
            # cost is a move made while the file cannot be read, which is not seen:
            # the alerts tracked for the old point then end here, as expired or gone.
            log.warning(
                "Could not read %s (%s); keeping the NWS alert state",
                POINT_FILE,
                type(e).__name__,
            )
            # Rewritten from the configured point after the next save, so a later
            # change of location is noticed.
            self._point_recorded = False
            return True
        if recorded == self._point:
            return True
        # Another point, or none recorded: alerts tracked for it would otherwise end
        # as gone here. Empty the state first and record the point after, so a crash
        # between the two only clears it again at the next start. If either write
        # fails, polls retry it: the point is recorded only after a state save.
        self._point_recorded = False
        try:
            if self._state_path.exists():
                log.warning(
                    "%s %s; tracking NWS alerts from nothing",
                    STATE_FILE,
                    "has no recorded location"
                    if recorded is None
                    else "was kept for another location",
                )
                self._write(self._state_text())
            self._record_point()
        except OSError as e:
            self._unsaved = self._state_path.exists()
            self._point_failed(e)
        return False

    def _record_point(self) -> None:
        write_atomic(self._point_path, self._point + "\n", private=True)
        self._point_recorded = True
        self._point_warned = False

    def _point_failed(self, error: OSError) -> None:
        if not self._point_warned:
            log.warning(
                "Could not record the location for %s (%s)", STATE_FILE, type(error).__name__
            )
        self._point_warned = True

    def _load(
        self,
    ) -> tuple[dict[str, AlertItem], dict[str, Ended], dict[str, AlertItem], list[Delivery], Sent]:
        # Another point's deliveries go with its alerts: they are about places that
        # are no longer home.
        if not self._same_point():
            return {}, {}, {}, [], {}
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, {}, {}, [], {}
        except (OSError, ValueError, RecursionError) as e:
            # RecursionError for JSON nested deeper than the decoder will go.
            data = e
        try:
            if isinstance(data, Exception):
                raise data
            if data.get("version") != STATE_VERSION:
                raise ValueError("unknown version")
            items = {k: AlertItem.model_validate(v) for k, v in data["items"].items()}
            return (
                items,
                {
                    k: Ended(AlertItem.model_validate(v["item"]), _parse_time(v["until"]))
                    for k, v in data.get("ended", {}).items()
                },
                # Only for items still tracked: it is what their end is waiting on.
                {
                    k: AlertItem.model_validate(v)
                    for k, v in data.get("waiting", {}).items()
                    if k in items
                },
                # Both absent from a file written before deliveries were made.
                [Delivery.model_validate(d) for d in data.get("outbox", [])],
                _SENT.validate_python(data.get("sent", {})),
            )
        except (
            OSError,
            ValueError,
            RecursionError,
            KeyError,
            TypeError,
            AttributeError,
            ValidationError,
        ) as e:
            # Starting empty means alerts in force now will be reported as started
            # again, which is better than not reporting them at all.
            log.warning(
                "Could not read %s (%s); tracking NWS alerts from nothing",
                STATE_FILE,
                type(e).__name__,
            )
            return {}, {}, {}, [], {}

    def _state_text(self) -> str:
        state = {
            "version": STATE_VERSION,
            "items": {k: v.model_dump(mode="json") for k, v in self.items.items()},
            "ended": {
                k: {"item": v.item.model_dump(mode="json"), "until": v.until.isoformat()}
                for k, v in self.ended.items()
            },
            "waiting": {k: v.model_dump(mode="json") for k, v in self.waiting.items()},
            # Target ids, never URLs: a URL is looked up when a request is made.
            "outbox": [d.model_dump(mode="json") for d in self.sender.pending],
            "sent": _SENT.dump_python(self.sent, mode="json"),
        }
        return json.dumps(state, indent=2) + "\n"

    def _write(self, text: str) -> None:
        # Private: the items name the counties around the location.
        write_atomic(self._state_path, text, private=True)
