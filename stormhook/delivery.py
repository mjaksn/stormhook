"""Sending what triggers report to their targets.

A transition a trigger reports becomes a :class:`Delivery`. The poller saves it in the
alert state file before it is first sent, so a restart sends it again with the same
``delivery.id`` rather than forgetting it: delivery is at least once, and the id is
the receiver's way to recognise a repeat. The sender keeps the deliveries for one
trigger and item in order and lets each pair go at its own pace, so one target that
does not answer holds up nothing else.

A target URL is a secret, and a Home Assistant webhook id is the whole of its key. It
is looked up when a request is made and is never stored with a delivery, logged, or
quoted from an exception.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx2
from pydantic import BaseModel, ConfigDict, Field

from stormhook.config import NwsAlertsTrigger, Settings, Transition
from stormhook.sources.nws_alerts import AlertItem
from stormhook.tracking import Change, EndReason

SCHEMA = "stormhook.delivery/1"
# Three attempts over about two minutes: at once, then after each of these waits.
BACKOFF_SECONDS = (30.0, 90.0)
ATTEMPTS = len(BACKOFF_SECONDS) + 1
TIMEOUT_SECONDS = 10.0
# The whole request, beyond any one read, so a receiver that answers a byte at a time
# cannot hold an item's later deliveries back for ever.
DEADLINE_SECONDS = 20.0
# Statuses worth asking again. Any other 4xx is a configuration error that a retry
# will not fix: a 404 or 405 from Home Assistant is a wrong URL or method.
RETRY_STATUSES = frozenset({408, 429})

log = logging.getLogger("stormhook.delivery")

# httpx2 logs every request's URL at INFO, and a target's URL is its key.
for _name in ("httpx2", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.WARNING)

# A trigger's memory of what it has started: item id to the target it went to.
Sent = dict[str, dict[str, str]]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def new_id() -> str:
    """Return a fresh delivery id: random, so it says nothing about the alert."""
    return "dlv_" + secrets.token_urlsafe(15)


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Delivery(BaseModel):
    """One transition for one trigger, kept until its target has answered or refused.

    ``target`` is the target's id. ``attempts`` counts the requests made so far,
    across restarts as far as the state file was saved.
    """

    model_config = ConfigDict(frozen=True)

    id: str
    trigger: str
    target: str
    transition: Transition
    item: AlertItem
    end_reason: EndReason | None = None
    attempts: int = Field(default=0, ge=0)

    @property
    def lane(self) -> tuple[str, str]:
        """What this delivery keeps its order within: its trigger and its item."""
        return self.trigger, self.item.id


def body(delivery: Delivery, trigger_name: str, sent_at: datetime) -> dict[str, Any]:
    """Return the JSON payload for one attempt at ``delivery``.

    Every time is UTC with a ``Z``; the item's own times are converted from the
    offsets the NWS gives them. The configured location is not in it.
    """
    item = delivery.item.model_dump(mode="json")
    for name in ("issued_at", "expires_at", "ends_at"):
        value = getattr(delivery.item, name)
        item[name] = None if value is None else _stamp(value)
    if delivery.transition == "ended":
        item["end_reason"] = delivery.end_reason
    return {
        "schema": SCHEMA,
        "delivery": {
            "id": delivery.id,
            "attempt": delivery.attempts,
            "sent_at": _stamp(sent_at),
            "test": False,
            "callback": None,
        },
        "trigger": {"id": delivery.trigger, "name": trigger_name},
        "transition": delivery.transition,
        "item": item,
    }


def _matches(trigger: NwsAlertsTrigger, item: AlertItem) -> bool:
    return item.event.casefold() in {e.casefold() for e in trigger.events}


def held(triggers: Iterable[object]) -> list[NwsAlertsTrigger]:
    """Return the enabled alert triggers that expect a callback.

    Nothing is delivered for them until callbacks are built: sent without one, the
    automation would skip its confirmation, and a failure would go unreported.
    """
    return [
        t for t in triggers if isinstance(t, NwsAlertsTrigger) and t.enabled and t.expect_callback
    ]


def plan(
    changes: Iterable[Change],
    tracked: Mapping[str, AlertItem],
    sent: Sent,
    triggers: Iterable[object],
) -> tuple[list[Delivery], Sent]:
    """Turn one poll's changes into deliveries, and update each trigger's memory.

    A trigger starts for an item when the item first matches it while it delivers,
    and that includes an item already in force when the trigger is added, enabled or
    pointed at another target: it catches up with ``started`` rather than staying
    silent until the next alert. It ends for an item only when the item ends, and
    only if it started for it, so no ``ended`` goes out with no ``started`` before
    it. A trigger that is disabled, removed or held forgets its items, and so starts
    them again if it comes back. Only the transitions a trigger reports are
    delivered; its memory follows the others too.
    """
    changes = list(changes)
    active = [
        t
        for t in triggers
        if isinstance(t, NwsAlertsTrigger) and t.enabled and not t.expect_callback
    ]
    memory: Sent = {t.id: dict(sent.get(t.id, {})) for t in active}
    out: list[Delivery] = []

    def add(
        trigger: NwsAlertsTrigger,
        transition: Transition,
        item: AlertItem,
        reason: EndReason | None = None,
    ) -> None:
        if transition in trigger.report:
            out.append(
                Delivery(
                    id=new_id(),
                    trigger=trigger.id,
                    target=trigger.target,
                    transition=transition,
                    item=item,
                    end_reason=reason,
                )
            )

    for trigger in active:
        mine = memory[trigger.id]
        for change in changes:
            item = change.item
            if change.transition == "ended":
                if mine.pop(item.id, None) == trigger.target:
                    add(trigger, "ended", item, change.end_reason)
            elif not _matches(trigger, item):
                # Updated into an event this trigger does not watch: it lets go of
                # the item quietly, since the alert itself has not ended.
                mine.pop(item.id, None)
            elif mine.get(item.id) == trigger.target:
                add(trigger, "updated", item)
            else:
                mine[item.id] = trigger.target
                add(trigger, "started", item)
        # Items in force that this trigger has not started: a new, re-enabled or
        # retargeted trigger, or one whose events now include them.
        for item in tracked.values():
            if _matches(trigger, item) and mine.get(item.id) != trigger.target:
                mine[item.id] = trigger.target
                add(trigger, "started", item)
        # Anything it remembers that is no longer tracked has ended without an
        # ``ended`` it could send, as when the state was emptied.
        for key in [k for k in mine if k not in tracked]:
            del mine[key]
    return out, {k: v for k, v in memory.items() if v}


class Sender:
    """Sends deliveries to their targets, in order within a trigger and item."""

    def __init__(
        self,
        settings: Settings,
        *,
        save: Callable[[], Awaitable[None]],
        client: httpx2.AsyncClient | None = None,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        deadline: float = DEADLINE_SECONDS,
    ) -> None:
        """Set up with nothing pending. ``save`` writes the pending list to disk."""
        self._settings = settings
        self._save = save
        # Its own client, never the one that carries the contact address to the NWS.
        self._client = client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._clock = clock
        self._sleep = sleep
        self._deadline = deadline
        # Released to be sent, oldest first. Added deliveries wait in _staged until
        # wake() releases them, which the poller does only after saving them, so no
        # stray wake can send one before it is on disk.
        self._pending: list[Delivery] = []
        self._staged: list[Delivery] = []
        self._busy: set[tuple[str, str]] = set()
        self._lanes: set[asyncio.Task[None]] = set()
        self._wake = asyncio.Event()
        self.failed = 0

    @property
    def pending(self) -> list[Delivery]:
        """The deliveries not yet answered or refused, oldest first."""
        return self._pending + self._staged

    @property
    def idle(self) -> bool:
        """Whether nothing is pending and no request or save is under way."""
        return not self._pending and not self._staged and not self._busy

    def add(self, deliveries: Iterable[Delivery]) -> None:
        """Queue deliveries. They go out only after the next :meth:`wake`."""
        self._staged.extend(deliveries)

    def drop(self, lanes: set[tuple[str, str]]) -> list[Delivery]:
        """Remove queued deliveries in ``lanes`` before they are released; return them."""
        dropped = [d for d in self._staged if d.lane in lanes]
        self._staged = [d for d in self._staged if d.lane not in lanes]
        return dropped

    def wake(self) -> None:
        """Release whatever is queued, and start sending it."""
        self._pending.extend(self._staged)
        self._staged.clear()
        self._wake.set()

    async def run(self) -> None:
        """Send until cancelled, starting a lane for each trigger and item queued."""
        try:
            while True:
                await self._wake.wait()
                self._wake.clear()
                for delivery in self._pending:
                    lane = delivery.lane
                    if lane not in self._busy:
                        self._busy.add(lane)
                        task = asyncio.create_task(self._lane(lane))
                        self._lanes.add(task)
                        task.add_done_callback(self._lanes.discard)
        finally:
            for task in list(self._lanes):
                task.cancel()
            await asyncio.gather(*self._lanes, return_exceptions=True)

    async def aclose(self) -> None:
        """Release the HTTP client."""
        await self._client.aclose()

    async def _lane(self, lane: tuple[str, str]) -> None:
        try:
            while True:
                head = next((d for d in self._pending if d.lane == lane), None)
                if head is None:
                    return
                try:
                    await self._deliver(head)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    # A bug must not leave the lane stuck behind one delivery. The
                    # type only: the text could quote the URL.
                    log.error("Delivery %s failed (%s); not retried", head.id, type(e).__name__)
                    self.failed += 1
                    await self._done(head)
        finally:
            self._busy.discard(lane)

    async def _deliver(self, delivery: Delivery) -> None:
        trigger = next(
            (t for t in self._settings.config.triggers if t.id == delivery.trigger), None
        )
        # Saved before a restart, perhaps under another configuration: what the trigger
        # is now decides, so a disabled or held one sends nothing.
        why = (
            "is no longer configured"
            if trigger is None
            else "is disabled"
            if not trigger.enabled
            else "now expects a callback"
            if trigger.expect_callback
            else None
        )
        if trigger is None or why is not None:
            log.warning("Dropped delivery %s: trigger %s %s", delivery.id, delivery.trigger, why)
            await self._done(delivery)
            return
        url = self._settings.target_url(delivery.target)
        if url is None:
            log.warning(
                "Delivery %s for trigger %s failed: target %s has no URL",
                delivery.id,
                delivery.trigger,
                delivery.target,
            )
            self.failed += 1
            await self._done(delivery)
            return
        # The limit is checked after each try, so a delivery a restart interrupted
        # gets one more however many were counted before it.
        waits = iter(BACKOFF_SECONDS)
        while True:
            delivery = self._replace(delivery, delivery.attempts + 1)
            outcome, retry = await self._attempt(url, delivery, trigger.name)
            if outcome is None:
                log.info(
                    "Delivered %s: trigger %s reported %s to target %s, %s",
                    delivery.id,
                    delivery.trigger,
                    delivery.transition,
                    delivery.target,
                    delivery.item.id,
                )
                await self._done(delivery)
                return
            if not retry or delivery.attempts >= ATTEMPTS:
                log.warning(
                    "Delivery %s for trigger %s to target %s failed (%s)%s",
                    delivery.id,
                    delivery.trigger,
                    delivery.target,
                    outcome,
                    f" after {delivery.attempts} attempts" if retry else "; not retried",
                )
                self.failed += 1
                await self._done(delivery)
                return
            await self._sleep(next(waits, BACKOFF_SECONDS[-1]))

    async def _attempt(
        self, url: str, delivery: Delivery, trigger_name: str
    ) -> tuple[str | None, bool]:
        """Make one request. Return what went wrong, if anything, and whether to retry."""
        try:
            async with asyncio.timeout(self._deadline):
                response = await self._client.post(
                    url, json=body(delivery, trigger_name, self._clock())
                )
        except TimeoutError:
            return "no answer in time", True
        except httpx2.TransportError as e:
            # Refused, timed out, reset: the request itself failed.
            return type(e).__name__, True
        except httpx2.HTTPError as e:
            # A URL httpx2 will not use, say. Asking again changes nothing.
            return type(e).__name__, False
        status = response.status_code
        if 200 <= status < 300:
            return None, False
        return f"HTTP {status}", status >= 500 or status in RETRY_STATUSES

    def _replace(self, delivery: Delivery, attempts: int) -> Delivery:
        updated = delivery.model_copy(update={"attempts": attempts})
        self._pending = [updated if d.id == delivery.id else d for d in self._pending]
        return updated

    async def _done(self, delivery: Delivery) -> None:
        self._pending = [d for d in self._pending if d.id != delivery.id]
        await self._save()
