"""Polling NWS alerts for the configured point and reporting what would fire.

Nothing is delivered yet: a transition a trigger would report is logged, naming the
trigger, its target and the alert, and never the location or any target's URL.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx2
from pydantic import ValidationError

from stormhook.config import NwsAlertsTrigger, Settings
from stormhook.sources import nws_alerts
from stormhook.sources.nws_alerts import AlertItem, FetchError
from stormhook.storage import write_atomic
from stormhook.tracking import Change, Ended, diff

STATE_FILE = "nws-alerts.json"
STATE_VERSION = 1
# The API's own advice: alerts no more often than every 30 seconds.
POLL_SECONDS = 30.0
TIMEOUT_SECONDS = 20.0
# The whole request, beyond any one read; longer than a read's own timeout so a
# plain stall is reported as that, and shorter than the interval.
DEADLINE_SECONDS = 25.0

log = logging.getLogger("stormhook.nws_alerts")

# httpx2 logs every request's URL at INFO, and this URL holds the location.
for _name in ("httpx2", "httpcore2"):
    logging.getLogger(_name).setLevel(logging.WARNING)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _has_point(data: object) -> bool:
    try:
        bytes.fromhex(data["point"]["salt"])  # type: ignore[index]
        return True
    except (TypeError, KeyError, ValueError):
        return False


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
        clock: Callable[[], datetime] = _utcnow,
        interval: float = POLL_SECONDS,
    ) -> None:
        """Set up from loaded settings, which must hold a location and a contact."""
        location, contact = settings.secrets.location, settings.secrets.contact
        if location is None or contact is None:
            raise ValueError("polling needs a location and a contact address")
        self._settings = settings
        self._latitude, self._longitude = location.latitude, location.longitude
        self._contact = contact.email
        self._state_path = data_dir / STATE_FILE
        self._client = client or httpx2.AsyncClient(timeout=TIMEOUT_SECONDS)
        self._clock = clock
        self._interval = interval
        self._started_at = clock()
        self._failures = 0
        self._last_reason: str | None = None
        self._stale = False
        self._unsaved = False
        self._skipped: list[str] = []
        self._extra: list[str] = []
        self.missing: set[str] = set()
        self.returning: set[str] = set()
        self.last_success: datetime | None = None
        self._point: dict[str, str] = {}
        self.items, self.ended = self._load()

    async def poll_once(self) -> list[Change]:
        """Fetch once, record what changed and log what would fire.

        A failed fetch raises :class:`FetchError` and changes nothing. Only good
        responses count towards an alert ending; :func:`stormhook.tracking.diff` has
        the rule.
        """
        body = await nws_alerts.fetch(
            self._client,
            latitude=self._latitude,
            longitude=self._longitude,
            contact=self._contact,
            deadline=DEADLINE_SECONDS,
        )
        now = self._clock()
        skipped: list[str] = []
        extra: list[str] = []
        over: dict[str, AlertItem] = {}
        current = nws_alerts.parse(
            body, now=now, known=self.items, skipped=skipped, extra=extra, over=over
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
        # A tracked event now listed only inside another alert is still in force; like
        # an unreadable alert, it means this response cannot end anything as gone.
        tracked_bases = {key.rsplit(".", 1)[0] for key in self.items}
        complete = not skipped and not tracked_bases.intersection(extra)
        result = diff(
            self.items,
            current,
            now=now,
            missing=self.missing,
            complete=complete,
            ended=self.ended,
            returning=self.returning,
            over=over,
        )
        for key in sorted(result.returning - self.returning):
            log.info("Holding back %s: it ended, and is listed again unchanged", key)
        self.items, self.missing, self.ended = result.tracked, result.missing, result.ended
        self.returning = result.returning
        self.last_success = now
        for change in result.changes:
            self._report(change)
        if result.changes or self._unsaved:
            try:
                # The text is taken here, the write and its fsyncs happen off the
                # event loop, so a slow SD card cannot stall /health.
                await asyncio.to_thread(self._write, self._state_text())
                self._unsaved = False
            except OSError as e:
                # Reporting goes on, and the save is retried on every poll until it
                # succeeds; until then a restart would report these changes again.
                if not self._unsaved:
                    log.warning("Could not save %s (%s)", STATE_FILE, type(e).__name__)
                self._unsaved = True
        return result.changes

    async def run(self) -> None:
        """Poll until cancelled. No single failure stops the loop."""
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
            await asyncio.sleep(self._interval)

    async def aclose(self) -> None:
        """Release the HTTP client."""
        await self._client.aclose()

    def _report(self, change: Change) -> None:
        item = change.item
        for trigger in self._settings.config.triggers:
            if (
                isinstance(trigger, NwsAlertsTrigger)
                and trigger.enabled
                and change.transition in trigger.report
                and item.event.casefold() in {e.casefold() for e in trigger.events}
            ):
                log.info(
                    "Trigger %s would report %s to target %s: %s %s%s",
                    trigger.id,
                    change.transition,
                    trigger.target,
                    item.event,
                    item.id,
                    f" ({change.end_reason})" if change.end_reason else "",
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
            log.info(
                "Fetched NWS alerts again after %d failed attempt%s",
                self._failures,
                "" if self._failures == 1 else "s",
            )
        self._failures = 0
        self._last_reason = None

    def _check_staleness(self) -> None:
        limit = timedelta(minutes=self._settings.config.staleness.nws_alerts_minutes)
        stale = self._clock() - (self.last_success or self._started_at) > limit
        if stale and not self._stale:
            log.warning(
                "NWS alerts are stale: no successful fetch for over %d minutes",
                self._settings.config.staleness.nws_alerts_minutes,
            )
        elif self._stale and not stale:
            log.info("NWS alerts are current again")
        self._stale = stale

    def _fingerprint(self, salt: bytes) -> str:
        # Which point the state was written for, without the coordinates: salted and
        # slow, since the few billion four-decimal points in a country could
        # otherwise be tried one by one against a plain hash.
        point = f"{self._latitude:.4f},{self._longitude:.4f}".encode()
        return hashlib.scrypt(point, salt=salt, n=2**14, r=8, p=1).hex()

    def _load(self) -> tuple[dict[str, AlertItem], dict[str, Ended]]:
        try:
            data = json.loads(self._state_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = None
        except (OSError, ValueError) as e:
            data = e
        salt = bytes.fromhex(data["point"]["salt"]) if _has_point(data) else os.urandom(16)
        self._point = {"salt": salt.hex(), "fingerprint": self._fingerprint(salt)}
        if data is None:
            return {}, {}
        try:
            if isinstance(data, Exception):
                raise data
            if data.get("version") != STATE_VERSION:
                raise ValueError("unknown version")
            if data.get("point") != self._point:
                # Alerts tracked at another point would otherwise end as gone here.
                log.warning(
                    "%s was written for another location; tracking NWS alerts from nothing",
                    STATE_FILE,
                )
                return {}, {}
            return (
                {k: AlertItem.model_validate(v) for k, v in data["items"].items()},
                {
                    k: Ended(AlertItem.model_validate(v["item"]), _parse_time(v["until"]))
                    for k, v in data.get("ended", {}).items()
                },
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ValidationError) as e:
            # Starting empty means alerts in force now will be reported as started
            # again, which is better than not reporting them at all.
            log.warning(
                "Could not read %s (%s); tracking NWS alerts from nothing",
                STATE_FILE,
                type(e).__name__,
            )
            return {}, {}

    def _state_text(self) -> str:
        state = {
            "version": STATE_VERSION,
            "point": self._point,
            "items": {k: v.model_dump(mode="json") for k, v in self.items.items()},
            "ended": {
                k: {"item": v.item.model_dump(mode="json"), "until": v.until.isoformat()}
                for k, v in self.ended.items()
            },
        }
        return json.dumps(state, indent=2) + "\n"

    def _write(self, text: str) -> None:
        # Private: the items name the counties around the location.
        write_atomic(self._state_path, text, private=True)
