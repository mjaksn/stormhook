"""Notifications in Home Assistant: stormhook saying there that it is failing.

The third exception to "the only thing stormhook does is send a webhook", and as narrow
as the failure email, whose events it shows as persistent notifications. A source gone
stale has one until it is read whole again, and stormhook then dismisses it. A trigger
that expects a callback has one when a delivery to its target failed, or its callback
was missed or reported a failure: that one stays until a person dismisses it. It never
reports the weather for its own sake, and no trigger can choose it.

It asks through the Supervisor, with the token Home Assistant gives the app, so it
works only in the Home Assistant app. What Home Assistant does not take is tried again,
and no poll or delivery waits for it.

The token is never logged, and an error only by its type, since its text can quote the
request. A notification carries what the failure email would: no location, no target
URL, no callback token, no contact address.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import TYPE_CHECKING

import httpx2

from stormhook import mail

if TYPE_CHECKING:
    from stormhook.service import Source

# Home Assistant's own API, as the Supervisor passes it on to an app whose config.yaml
# has homeassistant_api. https://developers.home-assistant.io/docs/apps/communication
URL = "http://supervisor/core/api/services/persistent_notification/"
TITLE = "Stormhook Issue"
# Every source there can be a notification for, polled now or not.
SOURCES = ("nws.alerts", "nws.forecast", "spc.md", "spc.outlook")
# How often what is wrong is looked at, and how long to wait after Home Assistant did not
# take a notification.
LOOK_SECONDS = 5.0
RETRY_SECONDS = 30.0
# A stale source's notification is made again this often, since Home Assistant may not
# keep one across its own restart.
REPEAT_SECONDS = 600.0
TIMEOUT_SECONDS = 10.0

log = logging.getLogger("stormhook.notifications")

# Home Assistant shows a message as Markdown, and one can quote a receiver's own words.
_MARKDOWN = re.compile(r"([\\`*_\[\]<>#|&~])")


def source_id(source: str) -> str:
    """Return the id of the notification for ``source``, such as ``nws.alerts``."""
    return f"stormhook.{source}.problem"


def callback_id(trigger: str) -> str:
    """Return the id of the notification for the trigger with the id ``trigger``."""
    return f"stormhook.callback.{trigger}.problem"


def plain(text: str) -> str:
    """Return ``text`` so that Markdown shows it as it is written, and so it can be sent.

    A receiver's reason may hold what UTF-8 cannot, such as half of a character. That
    goes as a question mark, so that it cannot keep the notification from being made.
    """
    sendable = text.encode("utf-8", "replace").decode("utf-8")
    return _MARKDOWN.sub(r"\\\1", sendable)


_SOURCE_IDS = frozenset(source_id(source) for source in SOURCES)


class Notifier:
    """Keeps Home Assistant's notifications about stormhook as what is wrong now."""

    def __init__(
        self,
        token: str,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        monotonic: Callable[[], float] | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        """Ask with ``token``, the app's own. The rest is for tests."""
        # A client of its own, so the token can go nowhere else.
        self._client = httpx2.AsyncClient(
            transport=transport,
            timeout=TIMEOUT_SECONDS,
            trust_env=False,
            headers={"Authorization": f"Bearer {token}"},
        )
        self._monotonic = monotonic or time.monotonic
        self._sleep = sleep or asyncio.sleep
        # The sources polled now; the service says which.
        self.sources: Callable[[], Iterable[Source]] = tuple
        # By notification id: the message there should be, or None for none, and what
        # Home Assistant last took. An id in neither has not been judged yet.
        self._want: dict[str, str | None] = {}
        self._said: dict[str, str | None] = {}
        self._said_at: dict[str, float] = {}
        # Whether Home Assistant took the last one, or None before the first. False
        # also after one that could not be made at all, or a round that failed.
        self.working: bool | None = None
        # What was last logged as going wrong, so that the same thing is logged once.
        self._logged: tuple[str, str] | None = None

    def report(self, event: mail.Event) -> None:
        """Take one of the failure email's events, and note it if it is for here.

        Only one that says an automation is not confirmed to have run. A source's
        notification is made from what the source says now, not from its events, so
        that one from before a restart is dismissed too.
        """
        if event.unconfirmed is None:
            return
        notification = callback_id(event.unconfirmed)
        self._want[notification] = event.detail
        # Even in the same words as the last: the person may have dismissed that one.
        self._said.pop(notification, None)

    def _look(self) -> None:
        polled = {source.source: source for source in self.sources()}
        for name in SOURCES:
            notification, source = source_id(name), polled.get(name)
            if source is None:
                # Nothing reads it, so one left from when something did is over.
                self._want[notification] = None
            elif source.trouble is not None:
                self._want[notification] = source.trouble
            elif source.sound:
                self._want[notification] = None
            # Otherwise it is not known yet: not read since the start, and not stale.

    def _due(self) -> list[tuple[str, str | None]]:
        now = self._monotonic()
        due = []
        for notification, message in sorted(self._want.items()):
            changed = notification not in self._said or self._said[notification] != message
            again = (
                not changed
                and message is not None
                and notification in _SOURCE_IDS
                and now - self._said_at[notification] >= REPEAT_SECONDS
            )
            if changed or again:
                due.append((notification, message))
        return due

    async def _tell(self, notification: str, message: str | None) -> str | None:
        """Make or dismiss one; return why Home Assistant did not take it, or None."""
        if message is None:
            action, data = "dismiss", {"notification_id": notification}
        else:
            action = "create"
            data = {"message": plain(message), "title": TITLE, "notification_id": notification}
        try:
            answer = await self._client.post(URL + action, json=data)
        except httpx2.HTTPError as e:
            return type(e).__name__
        return None if answer.is_success else str(answer.status_code)

    def _failed(self, text: str, reason: str, level: int = logging.WARNING) -> None:
        """Note that something went wrong, and log it unless it is the last thing logged."""
        if (text, reason) != self._logged:
            log.log(level, text, reason)
        self._logged = (text, reason)
        self.working = False

    async def tick(self) -> bool:
        """Make Home Assistant's notifications match what is wrong now.

        Return whether every one that was due is made. The first that Home Assistant does
        not take ends the round, and everything still due is tried in the next. One that
        cannot be made at all is lost, and the round goes on to the others.
        """
        self._look()
        made = True
        for notification, message in self._due():
            try:
                refused = await self._tell(notification, message)
            except Exception as e:
                # Not Home Assistant's doing, so another try would fail the same way and
                # hold up every notification after this one. The type only: the text
                # could quote anything.
                self._failed(
                    "A notification for Home Assistant could not be made (%s); it is lost",
                    type(e).__name__,
                )
                self._said[notification] = message
                self._said_at[notification] = self._monotonic()
                made = False
                continue
            if refused is not None:
                self._failed(
                    "Home Assistant did not take a notification (%s); trying again", refused
                )
                # It may have taken it all the same, with only the answer lost. Unsaid, a
                # notification no longer wanted is dismissed and not left there.
                self._said.pop(notification, None)
                return False
            self._said[notification] = message
            self._said_at[notification] = self._monotonic()
            if made:
                if self.working is False:
                    log.info("Home Assistant takes notifications again")
                self.working = True
                self._logged = None
        return made

    async def run(self) -> None:
        """Keep the notifications as what is wrong, until cancelled.

        Nothing ends it but that: the service stops everything when one of its tasks
        ends, and a notification is not worth the polling.
        """
        while True:
            try:
                done = await self.tick()
            except Exception as e:
                # The type only: the text could quote anything.
                self._failed(
                    "Notifications for Home Assistant failed (%s)", type(e).__name__, logging.ERROR
                )
                done = False
            await self._sleep(LOOK_SECONDS if done else RETRY_SECONDS)

    async def aclose(self) -> None:
        """Release the client, and say what was never made.

        Only those about an automation: a stale source's is made again by the next
        start, from what is stale then.
        """
        unmade = sum(
            1
            for notification, message in self._due()
            if message is not None and notification not in _SOURCE_IDS
        )
        if unmade:
            log.warning(
                "Stopping with %d notification%s about an automation not made in Home Assistant",
                unmade,
                "" if unmade == 1 else "s",
            )
        await self._client.aclose()
