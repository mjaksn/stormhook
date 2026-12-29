"""Polling the SPC convective outlooks for the configured point.

Every five minutes the Day 1, 2 and 3 categorical files are fetched, and for each hazard
a trigger reads, its Day 1 and 2 probability and intensity files, each asking only for a
copy newer than the last one seen (:mod:`stormhook.sources.spc_outlook`). Each forecast
period is tracked as an item per product, with the category or the percent at the
point. Which period is today's, tomorrow's or the day after's depends on the local date
at the point, so its time zone is looked up in the NWS API's ``/points`` once a day.
What the triggers report is delivered as :class:`stormhook.polled.PolledSource` does.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx2

from stormhook import polled
from stormhook.config import Settings, SpcCategoricalTrigger, SpcProbabilityTrigger, Trigger
from stormhook.delivery import DAYS_AHEAD
from stormhook.masked import Part, as_text, guarded
from stormhook.polled import DEADLINE_SECONDS, Compared, PolledSource, Unread
from stormhook.service import Service
from stormhook.sources import nws_forecast, spc_outlook
from stormhook.sources.nws_alerts import FetchError
from stormhook.sources.spc_outlook import (
    DAYS,
    FILES,
    HAZARD_DAYS,
    Hazard,
    Label,
    NotTogether,
    OutlookDay,
    OutlookItem,
)

STATE_FILE = "spc-outlook.json"
POINT_FILE = "spc-outlook.point"
# The files are cached for two minutes and issued a few times a day, at times that
# drift; the research round advises polling every five to ten minutes.
POLL_SECONDS = 5 * 60.0
LOOKUP_SECONDS = 24 * 60 * 60.0
NAME = "SPC outlooks"


def has_unfinished(data_dir: Path, settings: Settings) -> bool:
    """Whether the outlook's saved state holds something to finish: see polled."""
    return polled.has_unfinished(data_dir, settings, STATE_FILE, POINT_FILE)


@dataclass(frozen=True)
class OutlookRead:
    """What the last good poll of the outlook files brought.

    ``files`` were asked for and ``changed`` of them answered 200. For each categorical
    day, ``highest`` is the highest category anywhere in its file (None for no area).
    """

    files: int
    changed: int
    highest: Mapping[OutlookDay, Label | None]


# A day's files in the order its parts are listed, and what each is called.
_FILE_ORDER = ("cat", "torn", "cigtorn", "wind", "cigwind", "hail", "cighail")
_FILE_NAMES = {
    "cat": "categorical",
    "torn": "tornado",
    "wind": "wind",
    "hail": "hail",
}


def _label(day: OutlookDay, name: str) -> str:
    """Name one file's part, such as ``Day 1 tornado intensity``."""
    if name.startswith("cig"):
        return f"Day {day} {_FILE_NAMES[name[3:]]} intensity"
    return f"Day {day} {_FILE_NAMES[name]}"


def _file_order(key: tuple[OutlookDay, str]) -> tuple[int, int]:
    return key[0], _FILE_ORDER.index(key[1])


class SpcOutlookPoller(PolledSource):
    """Keeps the SPC outlook at the point, and the triggers' view of it, up to date."""

    source = spc_outlook.SOURCE
    name = NAME
    state_file = STATE_FILE
    point_file = POINT_FILE
    item_type = OutlookItem
    log = logging.getLogger("stormhook.spc_outlook")
    # Set at each good poll, and kept through a failed one; None until the first.
    last_read: OutlookRead | None = None
    # One part per file held, kept with the same reads; the files are national, so not masked.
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
        self._zone: ZoneInfo | None = None
        self._looked_up = 0.0
        self._lookup_warned = False
        # Per file: what to ask with next, and its last body; per product and day, the
        # period it last held.
        self._asked: dict[tuple[OutlookDay, str], tuple[str | None, str | None]] = {}
        self._bodies: dict[tuple[OutlookDay, str], Mapping[str, Any]] = {}
        self._latest: dict[tuple[OutlookDay, str], OutlookItem] = {}
        # Each file's last 200, as text and when it came.
        self._parts: dict[tuple[OutlookDay, str], Part] = {}
        # Per hazard: when it was last read whole (monotonic), and what went wrong since.
        # Fresh counts from the start for a hazard not yet read; read only once it is.
        self._hazard_fresh: dict[Hazard, float] = {}
        self._hazard_read_at: dict[Hazard, float] = {}
        self._hazard_reason: dict[Hazard, str] = {}
        # The hazards whose files could not be read whole at the last poll.
        self._unread: set[str] = set()
        super().__init__(
            settings,
            data_dir,
            service=service,
            interval=interval,
            client=client,
            delivery_client=delivery_client,
            sleep=sleep,
        )
        self._started_at = self._monotonic()

    def reads(self, trigger: Trigger) -> bool:
        """Whether ``trigger`` is an outlook trigger, categorical or a hazard's."""
        return isinstance(trigger, SpcCategoricalTrigger | SpcProbabilityTrigger)

    def hazards(self) -> list[Hazard]:
        """Return the hazards to fetch: those an enabled trigger reads, or one started."""
        wanted: set[str] = {
            condition.product
            for t in self._settings.config.triggers
            if isinstance(t, SpcProbabilityTrigger) and t.enabled
            for condition in t.conditions
        }
        for memo in self.sent.values():
            wanted.update(i.split("/", 1)[0] for i in memo.items)
        return [h for h in spc_outlook.HAZARDS if h in wanted]

    def _hazard_failed(self, hazard: Hazard, reason: str) -> None:
        if self._hazard_reason.get(hazard) != reason:
            self.log.warning("Could not read the SPC %s outlook: %s", hazard, reason)
        self._hazard_reason[hazard] = reason
        self._hazard_fresh.setdefault(hazard, self._started_at)

    def _hazard_read(self, hazard: Hazard) -> None:
        if hazard in self._hazard_reason:
            self.log.info("The SPC %s outlook is read again", hazard)
            del self._hazard_reason[hazard]
        self._hazard_fresh[hazard] = self._hazard_read_at[hazard] = self._monotonic()

    @property
    def zone(self) -> ZoneInfo | None:
        """The point's time zone, once looked up."""
        return self._zone

    @property
    def stale(self) -> bool:
        """Whether the outlook, or any hazard a trigger reads, has gone unread too long.

        A hazard whose files keep failing, or keep disagreeing on the issue, would
        otherwise freeze at its last figures while every poll looked good.
        """
        return super().stale or (not self.retired and bool(self._stale_hazards()))

    def fresh_at(self, trigger: Trigger) -> float:
        """Return when the files ``trigger`` reads were last read, a hazard's on their own.

        A hazard's can fail while the categorical outlook is read, and the other way
        round only when the whole poll fails. A trigger on several hazards is as fresh
        as the one read longest ago.
        """
        fresh = super().fresh_at(trigger)
        if isinstance(trigger, SpcProbabilityTrigger):
            for condition in trigger.conditions:
                fresh = min(fresh, self._hazard_fresh.get(condition.product, self._started_at))
        return fresh

    def doubtful(self, trigger: Trigger, today: date | None) -> bool:
        """Whether a file ``trigger`` reads is unread, or none covers one of its days yet.

        Each night, from local midnight until SPC's next issue, no file has the new
        tomorrow, or the day after it, for a condition on that day. A point in no risk
        area still has a period, so quiet weather is not taken for that. One condition
        in doubt is enough: the trigger could have started for it.
        """
        if isinstance(trigger, SpcCategoricalTrigger):
            watched = {("categorical", c.day) for c in trigger.conditions}
        elif isinstance(trigger, SpcProbabilityTrigger):
            watched = {(c.product, c.day) for c in trigger.conditions}
            if any(product not in self._hazard_read_at for product, _ in watched):
                return True
        else:
            return False
        if today is None:
            return True
        held = {(i.product, i.local_date) for i in self.items.values()}
        return any(
            (product, today + timedelta(days=DAYS_AHEAD[day])) not in held
            for product, day in watched
        )

    def _stale_hazards(self) -> list[Hazard]:
        limit = 60.0 * self.staleness_minutes
        now = self._monotonic()
        return [
            h for h in self.hazards() if now - self._hazard_fresh.get(h, self._started_at) > limit
        ]

    def unread(self) -> Unread | None:
        """Name the hazards gone unread, while the outlook itself is still fetched."""
        hazards = self._stale_hazards()
        if super().stale or not hazards:
            return None
        names = hazards[0] if len(hazards) == 1 else f"{', '.join(hazards[:-1])} and {hazards[-1]}"
        return Unread(
            frozenset(hazards),
            f"the {names} probabilities have not been read",
            "no hazard's probabilities are overdue any more",
        )

    def _read_whole(self) -> bool:
        """Whether every hazard's files have been read since the start."""
        return all(hazard in self._hazard_read_at for hazard in self.hazards())

    def last_good(self) -> datetime | None:
        """Return the last read of all that is now stale, the earliest of them.

        The categorical files are read at every good poll, so a hazard that has gone
        stale says when it was last read, or None if not since the start.
        """
        last = self.last_success
        if last is None or self.retired:
            return last
        limit = 60.0 * self.staleness_minutes
        now = self._monotonic()
        for hazard in self.hazards():
            if now - self._hazard_fresh.get(hazard, self._started_at) <= limit:
                continue
            read_at = self._hazard_read_at.get(hazard)
            if read_at is None:
                return None
            last = min(last, self.trusted_now() - timedelta(seconds=now - read_at))
        return last

    @property
    def staleness_minutes(self) -> int:
        """The configured limit for SPC outlooks."""
        return self._settings.config.staleness.spc_outlook_minutes

    def today(self, now: datetime) -> date | None:
        """Return the local date at the point, once its time zone is known."""
        return None if self._zone is None else now.astimezone(self._zone).date()

    async def fetch(self) -> datetime | None:
        """Look the time zone up if due, then fetch each file if it has changed.

        A categorical file that fails fails the poll, and nothing is changed. A hazard
        whose files fail, or disagree on the issue, is retried at the next poll. Its
        four files are fetched before any is read, so a fetch that fails leaves both of
        its days as held. They are then read Day 1 first: files that cannot be read, or
        disagree, for Day 1 leave both days as held, and for Day 2 leave Day 1 with its
        new figures. The hazard makes the source stale only once it has gone longer
        than the limit without a good read.
        """
        if self._zone is None or self._monotonic() - self._looked_up > LOOKUP_SECONDS:
            try:
                grid = await nws_forecast.fetch_point(
                    self.client,
                    latitude=self.latitude,
                    longitude=self.longitude,
                    contact=self.contact,
                    deadline=DEADLINE_SECONDS,
                )
            except FetchError as e:
                if self._zone is None:
                    raise
                # A time zone is already known, and seldom changes: the outlook goes on
                # with it, and the lookup is tried again at the next poll.
                if not self._lookup_warned:
                    self.log.warning(
                        "Could not look the point's time zone up again (%s); keeping the one known",
                        e,
                    )
                self._lookup_warned = True
            else:
                self._zone = grid.zone
                self._looked_up = self._monotonic()
                self._lookup_warned = False
        served: datetime | None = None
        hazards = self.hazards()
        # A hazard no longer fetched is forgotten: its files and readings are dropped,
        # so nothing is compared with figures that no longer move. Its periods stay
        # tracked until they end at 12Z, as any period no file lists any more does.
        keep = {"cat"} | {n for h in hazards for n in (FILES[h], f"cig{FILES[h]}")}
        asked = {k: v for k, v in self._asked.items() if k[1] in keep}
        bodies = {k: v for k, v in self._bodies.items() if k[1] in keep}
        parts = {k: v for k, v in self._parts.items() if k[1] in keep}
        latest = {k: v for k, v in self._latest.items() if k[1] in ("categorical", *hazards)}
        changed: set[tuple[OutlookDay, str]] = set()
        asked_now: set[tuple[OutlookDay, str]] = set()
        unread: set[str] = set()

        async def get(day: OutlookDay, name: str) -> None:
            nonlocal served
            etag, modified = asked.get((day, name), (None, None))
            asked_now.add((day, name))
            fetched = await spc_outlook.fetch(
                self.client,
                day,
                name,
                etag=etag,
                last_modified=modified,
                deadline=DEADLINE_SECONDS,
            )
            served = served or fetched.served
            if fetched.body is not None:
                bodies[(day, name)] = fetched.body
                part = guarded(
                    self.log,
                    lambda: Part(_label(day, name), self.trusted_now(), as_text(fetched.body)),
                )
                if part is not None:
                    parts[(day, name)] = part
                asked[(day, name)] = (fetched.etag, fetched.last_modified)
                changed.add((day, name))

        # The categorical files first, and all of them: one that fails fails the poll.
        for day in DAYS:
            await get(day, "cat")
        try:
            for day in DAYS:
                if (day, "cat") in changed:
                    latest[(day, "categorical")] = spc_outlook.parse(
                        bodies[(day, "cat")], day, latitude=self.latitude, longitude=self.longitude
                    )
        except ValueError as e:
            raise FetchError(str(e)) from None
        # Each hazard on its own: one that fails keeps what it held for each day not
        # read before the failure, which is both days when a fetch fails, since all are
        # fetched before any is read. It is reported stale only once it has gone too
        # long without a good read (see stale).
        for hazard in hazards:
            name = FILES[hazard]
            try:
                for day in HAZARD_DAYS:
                    await get(day, name)
                    await get(day, f"cig{name}")
                for day in HAZARD_DAYS:
                    pair = ((day, name), (day, f"cig{name}"))
                    if any(p in changed for p in pair):
                        latest[(day, hazard)] = spc_outlook.parse_probability(
                            bodies[pair[0]],
                            bodies[pair[1]],
                            hazard,
                            day,
                            latitude=self.latitude,
                            longitude=self.longitude,
                        )
            except NotTogether as e:
                # One written and the other not yet: all are asked for in full next
                # time, and that day keeps what it held until then, as does Day 2 when
                # it is Day 1's that disagree.
                for day in HAZARD_DAYS:
                    asked.pop((day, name), None)
                    asked.pop((day, f"cig{name}"), None)
                self._hazard_failed(hazard, str(e))
                unread.add(hazard)
            except (FetchError, ValueError, KeyError) as e:
                for day in HAZARD_DAYS:
                    asked.pop((day, name), None)
                    asked.pop((day, f"cig{name}"), None)
                self._hazard_failed(hazard, str(e) or type(e).__name__)
                unread.add(hazard)
            else:
                self._hazard_read(hazard)
        self._asked, self._bodies, self._latest = asked, bodies, latest
        self._parts = parts
        self.last_bodies = tuple(parts[k] for k in sorted(parts, key=_file_order))
        self._unread = unread
        self.last_read = OutlookRead(
            files=len(asked_now),
            changed=len(changed),
            highest={d: spc_outlook.highest(bodies[(d, "cat")]) for d in DAYS},
        )
        return served

    def compare(self, now: datetime) -> Compared:
        """Compare the latest copy of each file with the periods held."""
        current = spc_outlook.newest(list(self._latest.values()))
        result = spc_outlook.diff(self.items, current, now=now, ended=self.ended)
        # Every period not over counts as listed: one leaves the files when a newer
        # day takes its place, not because it was withdrawn, so what is queued for it
        # is not held back (see Sender.settle). Except a hazard's whose files could
        # not be read: a start saved before a restart waits until they are, rather
        # than going out on figures that may be old. One already being tried again is
        # not held.
        listed = {k for k, v in result.tracked.items() if v.product not in self._unread}
        return Compared(result.changes, result.tracked, result.ended, listed)
