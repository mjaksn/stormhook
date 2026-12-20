"""Polling the NWS forecast for the configured point and delivering what triggers report.

The point is looked up in ``/points`` at the first poll, again once a day, and again
whenever its gridpoint answers that it has moved; the gridpoint forecast is then fetched
every 15 minutes, asking only for a version newer than the last one seen. The lows and
highs in it are tracked as items (:mod:`stormhook.sources.nws_forecast`), and each
transition a forecast trigger reports is queued as a delivery, saved in the state file
with the items, and sent by :class:`stormhook.delivery.Sender`, exactly as for alerts.

The poller runs as one source of a :class:`stormhook.service.Service`, beside the
alerts, while an enabled trigger reads the forecast, or until it has finished what its
state file holds for a trigger that no longer does. Neither the ``/points`` URL nor the
gridpoint's is ever logged: the one holds the coordinates, the other names the home's
grid cell. The gridpoint's is written to one place, the point file, which is owner-only
and already holds the coordinates, so that a restart can tell a forecast held for
another cell.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path

import httpx2
from pydantic import AwareDatetime, TypeAdapter, ValidationError

from stormhook import mail
from stormhook.config import NwsForecastTrigger, Settings
from stormhook.delivery import Delivery, Sender, Sent, plan
from stormhook.service import Service, run_together
from stormhook.sources import nws_forecast
from stormhook.sources.nws_forecast import FetchError, ForecastItem, Grid, GridMoved
from stormhook.storage import write_atomic

STATE_FILE = "nws-forecast.json"
# The point the state was kept for, beside it, owner-only like nws-alerts.point. Its
# second line names the grid cell whose forecast the state holds.
POINT_FILE = "nws-forecast.point"
STATE_VERSION = 1
# The gridpoint is cached for an hour and updated a few times a day; asking every 15
# minutes, with If-Modified-Since, sees an update soon after it is served.
POLL_SECONDS = 15 * 60.0
# The point's grid cell and time zone change about twice a year.
LOOKUP_SECONDS = 24 * 60 * 60.0
TIMEOUT_SECONDS = 20.0
DEADLINE_SECONDS = 25.0
WATCH_SECONDS = 60.0
# What the staleness email and the log call this source.
NAME = "NWS forecasts"

log = logging.getLogger("stormhook.nws_forecast")

_SENT: TypeAdapter[Sent] = TypeAdapter(Sent)
_ENDED: TypeAdapter[AwareDatetime] = TypeAdapter(AwareDatetime)
_NEWEST: TypeAdapter[AwareDatetime | None] = TypeAdapter(AwareDatetime | None)

# httpx2 logs every request's URL at INFO, and both of these place the home.
for _name in ("httpx2", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.WARNING)


def has_unfinished(data_dir: Path, settings: Settings) -> bool:
    """Whether the saved state has deliveries to make or items a trigger started.

    Then the forecast is polled even with no enabled trigger reading it, so that a
    trigger disabled or removed while stormhook was stopped still ends what it started,
    and what was queued still goes. State kept for another location or for none, or a
    state file that cannot be read, counts as nothing to finish. A point file that
    cannot be read does not: loading keeps the state then, as it is no move.
    """
    location = settings.secrets.location
    if location is None:
        return False
    point = f"{location.latitude:.4f},{location.longitude:.4f}"
    try:
        recorded, _ = _recorded((data_dir / POINT_FILE).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    except OSError, ValueError:
        recorded = point
    if recorded != point:
        return False
    try:
        data = json.loads((data_dir / STATE_FILE).read_text(encoding="utf-8"))
        return bool(data.get("outbox")) or bool(data.get("sent"))
    except OSError, ValueError, RecursionError, AttributeError:
        return False


def _recorded(text: str) -> tuple[str, str | None]:
    """Return the point a point file names, and the grid cell if it names one."""
    lines = text.strip().splitlines()
    point = lines[0].strip() if lines else ""
    cell = lines[1].strip() if len(lines) > 1 else ""
    return point, cell or None


class ForecastPoller:
    """Keeps the forecast's lows and highs, and the triggers' view of them, up to date."""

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
        """Set up from loaded settings, which must hold a location and a contact.

        The poller joins ``service``, whose clock, callbacks and failure email it uses.
        ``client`` fetches the forecast and ``delivery_client`` calls the targets; they
        are kept apart so the contact address can only ever go to the NWS.
        """
        location, contact = settings.secrets.location, settings.secrets.contact
        if location is None or contact is None:
            raise ValueError("polling needs a location and a contact address")
        self.service = service
        self.source = nws_forecast.SOURCE
        self._settings = settings
        self._latitude, self._longitude = location.latitude, location.longitude
        self._contact = contact.email
        self._state_path = data_dir / STATE_FILE
        self._point_path = data_dir / POINT_FILE
        self._client = client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._monotonic = monotonic = service.monotonic
        self._interval = interval
        self.mailer = service.mailer
        self.callbacks = service.callbacks
        self.trusted_now = service.clock.now
        self.watch_seconds = WATCH_SECONDS
        self._timer: asyncio.TimerHandle | None = None
        self._grid: Grid | None = None
        # The cell whose forecast is held, to tell another cell's from an older copy
        # of the same one's. It places the home, so it is kept only in the point file.
        self._cell: str | None = None
        self._lookup_warned = False
        self._looked_up = 0.0
        self._last_modified: str | None = None
        self._stale_after: datetime | None = None
        self._fresh_at = monotonic()
        self._answered = self._fresh_at
        self._failures = 0
        self._last_reason: str | None = None
        self._stale = False
        self._unsaved = False
        self._save_warned = False
        self._skipped: list[str] = []
        self.last_success: datetime | None = None
        self._point = f"{location.latitude:.4f},{location.longitude:.4f}"
        self._point_recorded = True
        self._point_warned = False
        self._save_lock = asyncio.Lock()
        self._callbacks_started = False
        # Set once no trigger reads the forecast and nothing is left to finish: see
        # _poll.
        self.retired = False
        self.sender = Sender(
            settings,
            save=self._save,
            client=delivery_client,
            clock=self.trusted_now,
            sleep=sleep,
            callbacks=self.callbacks,
        )
        self.items: dict[str, ForecastItem] = {}
        # Items that have ended, by id, and until when a later forecast of them is
        # not started again: see nws_forecast.diff.
        self.ended: dict[str, datetime] = {}
        self.sent: Sent = {}
        self._newest: datetime | None = None
        # The newest forecast taken, so an older copy a cache serves is not taken for a
        # newer one: see poll_once. It is kept in the state file and not worked out
        # from the items, since one kept from before the cell moved carries the other
        # cell's time, which may be the later: see _load.
        self.items, self.ended, outbox, self.sent, self._newest = self._load()
        # Not sent before the first good poll: see Sender.settle.
        self.sender.add(outbox)
        service.sources.append(self)

    async def poll_once(self) -> list[nws_forecast.Change]:
        """Fetch once, record what changed, and queue what the triggers report.

        A failed fetch raises :class:`FetchError` and changes nothing, and so does a
        forecast with no low or high an enabled trigger reads. A 304 is a good fetch
        with no new forecast: items whose range has passed still end, and a trigger
        still starts for one its window has reached.
        """
        try:
            grid = self._grid
            if grid is None or self._monotonic() - self._looked_up > LOOKUP_SECONDS:
                grid = await self._look_up(grid)
            try:
                fetched = await nws_forecast.fetch_grid(
                    self._client,
                    grid.url,
                    contact=self._contact,
                    last_modified=self._last_modified,
                    deadline=DEADLINE_SECONDS,
                )
            except GridMoved:
                # Looked up again at the next poll.
                self._grid = None
                raise
        finally:
            self._answered = self._monotonic()
        now = self.service.clock.judge(fetched.served)
        current = None
        if fetched.body is not None:
            skipped: list[str] = []
            current = nws_forecast.parse(fetched.body, zone=grid.zone, skipped=skipped)
            self._refuse_empty(current)
            updated = max(
                (i.forecast_updated_at for i in current.values() if i.forecast_updated_at),
                default=None,
            )
            if self._newest is not None and updated is not None and updated < self._newest:
                # A copy older than the forecast held, from a cache that is behind:
                # taken as no news, so values do not flip back and then forward again.
                log.info("Ignored a copy of the NWS forecast older than the one held")
                current = None
                skipped = self._skipped
            elif updated is not None:
                if updated != self._newest:
                    self._unsaved = True
                self._newest = updated
            skipped.sort()
            if skipped and skipped != self._skipped:
                log.warning(
                    "Left out %d forecast value(s) that could not be read (%s)",
                    len(skipped),
                    ", ".join(sorted(set(skipped))),
                )
            self._skipped = skipped
            if current is not None:
                self._last_modified = fetched.last_modified
                if self._cell != grid.url:
                    # Recorded only now, with the state that holds its forecast.
                    self._cell = grid.url
                    self._point_recorded = False
        result = nws_forecast.diff(self.items, current, now=now, ended=self.ended)
        if result.changes or result.tracked != self.items or result.ended != self.ended:
            self._unsaved = True
        self.items, self.ended = result.tracked, result.ended
        self.last_success = now
        self._fresh_at = self._monotonic()
        deliveries, sent = plan(
            result.changes,
            self.items,
            self.sent,
            self._settings.config.triggers,
            source=nws_forecast.SOURCE,
            now=now,
            temperature_unit=self._settings.config.units.temperature,
        )
        if deliveries or sent != self.sent:
            self._unsaved = True
        self.sent = sent
        self.sender.add(deliveries)
        if not self._callbacks_started:
            self._callbacks_started = True
            try:
                self.service.start_callbacks(
                    nws_forecast.SOURCE, (d.id for d in self.sender.pending)
                )
            except Exception as e:
                log.error(
                    "Could not time the forecast callbacks due from before the restart (%s)",
                    type(e).__name__,
                )
        listed = set(self.items) if current is None else set(current) & set(self.items)
        self._settle(listed)
        self._report(deliveries)
        if self._unsaved:
            await self._save()
        self.sender.wake()
        if not self._point_recorded and not self._unsaved:
            try:
                await asyncio.to_thread(self._record_point)
            except OSError as e:
                self._point_failed(e)
        return result.changes

    async def _look_up(self, known: Grid | None) -> Grid:
        """Look the point up, and start afresh on its forecast if the cell is another.

        A lookup that fails while a gridpoint is ``known`` returns that one, since the
        daily lookup only checks for a move that happens about twice a year, and is
        tried again at the next poll. With none known, the failure is the poll's.
        """
        try:
            grid = await nws_forecast.fetch_point(
                self._client,
                latitude=self._latitude,
                longitude=self._longitude,
                contact=self._contact,
                deadline=DEADLINE_SECONDS,
            )
        except FetchError as e:
            if known is None:
                raise
            if not self._lookup_warned:
                # The text of a FetchError is built here and quotes no URL.
                log.warning(
                    "Could not look the point up again (%s); reading the gridpoint already known",
                    e,
                )
            self._lookup_warned = True
            return known
        self._lookup_warned = False
        self._looked_up = self._monotonic()
        # A new cell's forecast is a new document.
        self._last_modified = None
        if self._cell is not None and grid.url != self._cell:
            # And it may be older than the one held, which is another office's: it is
            # not a copy from a cache that is behind. The cell held is the point
            # file's, so this holds for one that moved while stormhook was stopped.
            self._newest = None
        self._grid = grid
        return grid

    def _refuse_empty(self, current: dict[str, ForecastItem]) -> None:
        """Raise for a forecast with no low or high that an enabled trigger reads.

        The gridpoint always carries a week of each. One with none is damage, and
        taken as a good fetch it would look exactly like mild weather.
        """
        read = {
            t.metric
            for t in self._settings.config.triggers
            if isinstance(t, NwsForecastTrigger) and t.enabled
        }
        missing = sorted(read - {i.metric for i in current.values()})
        if missing:
            raise FetchError(f"no {' or '.join(missing)} could be read from the forecast")

    @property
    def needed(self) -> bool:
        """Whether an enabled trigger reads the forecast, or something is left to finish."""
        reads = any(
            t.source == nws_forecast.SOURCE and t.enabled for t in self._settings.config.triggers
        )
        return reads or bool(self.sent) or bool(self.sender.pending)

    @property
    def stale(self) -> bool:
        """Whether no fetch has succeeded for longer than the configured limit.

        Never once the poller has retired: a source nothing reads is not watched.
        """
        if self.retired:
            return False
        limit = 60.0 * self._settings.config.staleness.nws_forecast_minutes
        return self._monotonic() - self._fresh_at > limit

    async def run(self) -> None:
        """Poll, and send what the triggers report, until cancelled."""
        tasks = {
            asyncio.create_task(self.sender.run(), name="forecast deliveries"),
            asyncio.create_task(self._poll(), name="forecast polls"),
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
            log.error("Checking %s for staleness failed (%s)", NAME, type(e).__name__)

    async def _poll(self) -> None:
        while True:
            try:
                await self.poll_once()
            except FetchError as e:
                self._failed(f"Could not fetch the NWS forecast: {e}")
            except Exception as e:
                # The type only: the text of an unexpected exception could quote a URL.
                self._failed(f"Polling the NWS forecast failed ({type(e).__name__})")
            else:
                self._succeeded()
            self._check_staleness()
            if not self.needed and self.sender.idle and not self._unsaved:
                # Polled only to finish what a trigger since disabled or removed had
                # started, and that is done and saved: until it is saved, each poll
                # tries again, or the next start would send it all again. Not
                # returning, which would stop the service: waiting, with the sender
                # still running.
                log.info("No trigger reads the NWS forecast any more; it is no longer polled")
                self.retired = True
                self._check_staleness()
                await asyncio.Event().wait()
            waited = self._monotonic() - self._answered
            await asyncio.sleep(max(0.0, self._interval - waited))

    async def aclose(self) -> None:
        """Release the HTTP clients."""
        try:
            await self._client.aclose()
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
                self.callbacks.settled(outbox, source=nws_forecast.SOURCE)
            except OSError as e:
                self._unsaved = True
                if not self._save_warned:
                    log.warning("Could not save %s (%s)", STATE_FILE, type(e).__name__)
                self._save_warned = True

    def _settle(self, listed: set[str]) -> None:
        dropped = self.sender.settle(self.items, listed)
        if dropped:
            self._unsaved = True
        for trigger, item, target in sorted({d.lane for d in dropped}):
            lane = [d for d in dropped if d.lane == (trigger, item, target)]
            log.warning(
                "Dropped %d delivery(ies) for trigger %s, %s to target %s: it ended before"
                " its start could be sent",
                len(lane),
                trigger,
                item,
                target,
            )

    def _report(self, deliveries: list[Delivery]) -> None:
        for d in deliveries:
            log.info(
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
            log.warning("%s", message)
        self._last_reason = message

    def _succeeded(self) -> None:
        if self._failures:
            log.info(
                "Polling the NWS forecast works again after %d failed attempt%s",
                self._failures,
                "" if self._failures == 1 else "s",
            )
        self._failures = 0
        self._last_reason = None

    def _check_staleness(self) -> None:
        if self.retired:
            # Nothing reads it, so neither its going stale nor its coming back is news.
            self._stale = False
            return
        stale = self.stale
        minutes = self._settings.config.staleness.nws_forecast_minutes
        event = None
        if stale and not self._stale:
            log.warning("%s are stale: no successful fetch for over %d minutes", NAME, minutes)
            event = mail.stale(NAME, minutes, at=self.trusted_now())
            self._stale_after = self.last_success
        elif self._stale and not stale:
            log.info("%s are current again", NAME)
            event = mail.current(NAME, at=self.trusted_now(), last=self._stale_after)
        self._stale = stale
        if event is not None and self.mailer is not None:
            self.mailer.report(event)

    def _same_point(self) -> bool:
        recorded = None
        try:
            recorded, self._cell = _recorded(self._point_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as e:
            # Unreadable is not a move: keep the state, as the alerts do.
            log.warning(
                "Could not read %s (%s); keeping the NWS forecast state",
                POINT_FILE,
                type(e).__name__,
            )
            self._point_recorded = False
            return True
        if recorded == self._point:
            return True
        # Another point, or none recorded: its lows and highs are not this one's, and
        # nor is its cell.
        self._point_recorded = False
        self._cell = None
        try:
            if self._state_path.exists():
                log.warning(
                    "%s %s; tracking the NWS forecast from nothing",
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
        cell = f"{self._cell}\n" if self._cell else ""
        write_atomic(self._point_path, f"{self._point}\n{cell}", private=True)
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
    ) -> tuple[dict[str, ForecastItem], dict[str, datetime], list[Delivery], Sent, datetime | None]:
        if not self._same_point():
            return {}, {}, [], {}, None
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}, {}, [], {}, None
        except (OSError, ValueError, RecursionError) as e:
            data = e
        try:
            if isinstance(data, Exception):
                raise data
            if data.get("version") != STATE_VERSION:
                raise ValueError("unknown version")
            items = {k: ForecastItem.model_validate(v) for k, v in data["items"].items()}
            return (
                items,
                {k: _ENDED.validate_python(v) for k, v in data.get("ended", {}).items()},
                [Delivery.model_validate(d) for d in data.get("outbox", [])],
                _SENT.validate_python(data.get("sent", {})),
                # A file from before the time was kept names none, and the newest of
                # its items stands in. One that names it as null is believed: no
                # forecast has been taken from the cell the point file names.
                _NEWEST.validate_python(data["newest"])
                if "newest" in data
                else max(
                    (i.forecast_updated_at for i in items.values() if i.forecast_updated_at),
                    default=None,
                ),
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
            # Starting empty means lows and highs past a threshold now are reported
            # as started again, which is better than not reporting them at all.
            log.warning(
                "Could not read %s (%s); tracking the NWS forecast from nothing",
                STATE_FILE,
                type(e).__name__,
            )
            return {}, {}, [], {}, None

    def _state_text(self) -> str:
        state = {
            "version": STATE_VERSION,
            "items": {k: v.model_dump(mode="json") for k, v in self.items.items()},
            "ended": {k: v.isoformat() for k, v in self.ended.items()},
            # Target ids, never URLs.
            "outbox": [d.model_dump(mode="json") for d in self.sender.pending],
            "sent": _SENT.dump_python(self.sent, mode="json"),
            # When the newest forecast taken was updated: see __init__.
            "newest": None if self._newest is None else self._newest.isoformat(),
        }
        return json.dumps(state, indent=2) + "\n"

    def _write(self, text: str) -> None:
        # Private, like the alert state: it is weather at the home.
        write_atomic(self._state_path, text, private=True)
