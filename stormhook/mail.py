"""The failure email: stormhook telling its owner that stormhook itself is failing.

It is one of the three exceptions to "the only thing stormhook does is send a webhook",
and a narrow one: it reports a source gone stale, a delivery to a callback-expecting trigger's
target that could not be made, and a callback that was missed, reported a failure or
came late. It never reports the weather for its own sake: at most it names the item a
delivery was about, and never an SPC outlook's risk or a forecast's temperature. No
trigger can choose it. Events are gathered for a minute after the first, so an outage is
one email and not one per failure.

Nothing here logs an address, and nothing goes into an email that would place the
owner: no location, no target URL, no callback token, no contact address. Exceptions
are logged by type only, since their text can quote the server's reply.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import smtplib
import socket
import ssl
import threading
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import format_datetime, make_msgid

from stormhook import __version__
from stormhook.config import EmailAccount, SmtpServer

# How long after the first event others may join it in one email.
GATHER_SECONDS = 60.0
# Three tries: at once, then after a minute and after five more.
RETRY_SECONDS = (60.0, 300.0)
# Each socket operation, and the whole of one try, which a slow server could otherwise
# stretch one operation at a time. A try is cut off at its deadline, not abandoned.
SOCKET_TIMEOUT_SECONDS = 30.0
DEADLINE_SECONDS = 120.0
# A receiver's reason for a failed callback is kept to this many characters.
REASON_LIMIT = 500

log = logging.getLogger("stormhook.mail")

# Sends one message through a server with an account; blocking.
type SendEmail = Callable[[EmailMessage, SmtpServer, EmailAccount], None]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _stamp(value: datetime) -> str:
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M UTC")


@dataclass(frozen=True)
class Event:
    """One thing to tell the owner: when it happened, a short title and the detail.

    ``unconfirmed`` is the id of the trigger whose automation the event says is not
    confirmed to have run, and None for every other event. Home Assistant gets a
    notification for such a one (:mod:`stormhook.notifications`).
    """

    at: datetime
    title: str
    detail: str
    unconfirmed: str | None = None


def stale(source: str, minutes: int, *, at: datetime, unread: str | None = None) -> Event:
    """Report a source not fetched and read whole for longer than its limit.

    ``unread`` says what went unread when the source's fetches succeeded and only a
    part of it could not be read, as a clause: "the tornado probabilities have not
    been read". Without it, the source as a whole was not fetched.
    """
    lead = (
        f"No successful fetch of {source} for over {minutes} minutes."
        if unread is None
        else f"{unread[:1].upper()}{unread[1:]} for over {minutes} minutes."
    )
    return Event(
        at,
        f"{source} are stale",
        f"{lead} Until they are current again, weather they cover may go unreported.",
    )


def current(
    source: str, *, at: datetime, last: datetime | None, settled: str | None = None
) -> Event:
    """Report a stale source current again.

    ``last`` is the fetch that succeeded before it went stale, or None if none had
    since the start. Saying how long it was blind matters when the email that said it
    was stale could not be sent, as in an outage that took both down. ``settled`` opens
    the email where :func:`stale` was given what went unread, as a clause that claims
    no read: "no hazard's probabilities are overdue any more". ``last`` is then when
    everything was last read. Without it, the source as a whole had not been fetched,
    and the email says it was fetched again.
    """
    minutes = 0 if last is None else max(0, round((at - last).total_seconds() / 60))
    if settled is not None:
        gap = (
            "Not everything had been read since stormhook started."
            if last is None
            else f"Everything was last read at {_stamp(last)}, {minutes} minutes earlier."
        )
        lead = f"{settled[:1].upper()}{settled[1:]}"
        return Event(at, f"{source} are current again", f"{lead}. {gap}")
    if last is None:
        gap = "No fetch had succeeded since stormhook started."
    else:
        gap = (
            f"The last successful fetch before that was at {_stamp(last)},"
            f" {minutes} minutes earlier."
        )
    return Event(
        at, f"{source} are current again", f"{source} were fetched successfully again. {gap}"
    )


@dataclass(frozen=True)
class About:
    """Which delivery an event is about, in the names the owner configured."""

    trigger: str
    trigger_name: str
    transition: str
    item: str
    target: str

    @property
    def named(self) -> str:
        """The trigger's name on one line, since a subject cannot hold a line break."""
        return " ".join(self.trigger_name.split()) or self.trigger

    def describe(self) -> str:
        """Say which delivery this is, in one sentence."""
        return (
            f"Trigger {self.named} reported {self.transition}"
            f" for {self.item} to target {self.target}."
        )


def delivery_failed(sent: About, outcome: str, *, at: datetime) -> Event:
    """Report a delivery to a callback-expecting trigger's target that failed."""
    return Event(
        at,
        f"a delivery for trigger {sent.named} failed",
        # A failed request may still have reached the receiver: a timeout or a
        # proxy's error status can come after it was passed on.
        f"{sent.describe()} The delivery failed ({outcome}), so it is not known whether"
        " the automation ran.",
        unconfirmed=sent.trigger,
    )


def callback_missed(sent: About, *, at: datetime, answered: bool = True) -> Event:
    """Report a delivery whose callback did not come within the timeout.

    ``answered`` is False when stormhook stopped while a try was under way and lost
    track of whether the receiver answered it.
    """
    heard = (
        "The receiver answered"
        if answered
        else "stormhook stopped while this was being sent, so it is not known whether"
        " the receiver answered"
    )
    return Event(
        at,
        f"no callback for trigger {sent.named}",
        # The callback itself may be what was lost.
        f"{sent.describe()} {heard}, but no callback came in time, so it is not"
        " confirmed that the automation finished successfully.",
        unconfirmed=sent.trigger,
    )


def callback_failed(sent: About, reason: str | None, *, at: datetime, late: bool = False) -> Event:
    """Report an automation that called back to say it failed, in time or late."""
    said = f' It said: "{_reason(reason)}"' if reason else ""
    return Event(
        at,
        f"trigger {sent.named}'s automation failed",
        f"{sent.describe()} The automation called back{' late' if late else ''} to say"
        f" it failed.{said}",
        unconfirmed=sent.trigger,
    )


def callback_late(sent: About, *, at: datetime) -> Event:
    """Report a callback saying success that came after its failure email."""
    return Event(
        at,
        f"trigger {sent.named}'s automation ran after all",
        f"{sent.describe()} The callback came late, after the failure email, and says"
        " the automation succeeded.",
    )


def _reason(reason: str) -> str:
    # Plain text from the receiver: cut, and kept to one line. It may hold what no
    # email can, such as half of a character, which goes as a question mark: left in,
    # it would cost every report gathered with it.
    sendable = reason[:REASON_LIMIT].encode("utf-8", "replace").decode("utf-8")
    return " ".join(sendable.split())


def compose(
    events: Sequence[Event], account: EmailAccount, *, now: datetime, test: bool = False
) -> EmailMessage:
    """Return the email reporting ``events``, oldest first, as plain text."""
    message = EmailMessage()
    if test:
        message["Subject"] = "stormhook: test email"
        body = [
            "This is a test of stormhook's failure email. It works: this is where"
            " stormhook will say when it is failing.",
        ]
    else:
        ordered = sorted(events, key=lambda e: e.at)
        message["Subject"] = (
            f"stormhook: {ordered[0].title}"
            if len(ordered) == 1
            else f"stormhook: {len(ordered)} reports, {ordered[0].title} first"
        )
        body = [f"{_stamp(e.at)}: {e.title}.\n{e.detail}" for e in ordered]
    body.append(
        f"Sent by stormhook {__version__}. It emails only about its own health, never"
        " about the weather."
    )
    message["From"] = account.from_
    message["To"] = account.to
    message["Date"] = format_datetime(now.astimezone(UTC))
    # The sending domain, not this machine's name, which make_msgid would use.
    message["Message-ID"] = make_msgid(domain=account.from_.rpartition("@")[2])
    message.set_content("\n\n".join(body) + "\n")
    return message


def send(
    message: EmailMessage,
    server: SmtpServer,
    account: EmailAccount,
    *,
    deadline: float = DEADLINE_SECONDS,
) -> None:
    """Send ``message`` through the configured server. Blocking: run it in a thread.

    ``starttls`` refuses a server that does not offer it rather than going on in the
    clear. Certificates are checked against the system's store. A try still going at
    ``deadline`` seconds is cut off and raises ``TimeoutError``. That works where a
    socket's shutdown wakes a read blocked in another thread, as on Linux, where the
    image runs; on Windows it does not, and a server that stops answering is ended by
    the socket timeout instead.
    """
    context = ssl.create_default_context()
    smtp: smtplib.SMTP | None = None
    lock = threading.Lock()
    late = False
    sent = False

    def cut_off() -> None:
        nonlocal late
        with lock:
            late = True
            sock = smtp.sock if smtp is not None else None
        if sock is not None:
            # The plain socket's shutdown, even under TLS: on Linux it wakes a read or
            # write blocked in the sending thread. A close does not, since the reply
            # reader's file still holds the socket open.
            with contextlib.suppress(OSError):
                socket.socket.shutdown(sock, socket.SHUT_RDWR)

    timer = threading.Timer(deadline, cut_off)
    timer.daemon = True
    timer.start()
    try:
        # Made without a host, so the timer can reach the socket from the moment it
        # opens: a server that never sends its greeting is cut off too.
        connected = (
            smtplib.SMTP_SSL(timeout=SOCKET_TIMEOUT_SECONDS, context=context)
            if server.security == "tls"
            else smtplib.SMTP(timeout=SOCKET_TIMEOUT_SECONDS)
        )
        with lock:
            smtp = connected
        with connected:
            connected.connect(server.smtp_host, server.smtp_port)
            with lock:
                # Cut off while connecting, before there was a socket to shut down.
                if late:
                    raise TimeoutError
            if server.security == "starttls":
                connected.starttls(context=context)
                with lock:
                    # The handshake hands the connection to a new socket, so a cut-off
                    # during it can miss, and only the socket timeout ends it.
                    if late:
                        raise TimeoutError
            if account.username is not None and account.password is not None:
                connected.login(account.username, account.password.get_secret_value())
            connected.send_message(message)
            sent = True
    except Exception as e:
        if sent:
            # The server took the message; only the goodbye failed. Trying again
            # would send it twice.
            return
        if late:
            raise TimeoutError from e
        raise
    finally:
        timer.cancel()


async def send_detached(
    send: SendEmail, message: EmailMessage, server: SmtpServer, account: EmailAccount
) -> None:
    """Run ``send`` on a thread of its own, which nothing waits for at exit.

    The default executor's threads are joined when the event loop closes, so a send
    stalled there would hold up stopping until its deadline. Raises what ``send``
    raised.
    """
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()

    def finish(error: Exception | None) -> None:
        if done.done():
            return
        if error is None:
            done.set_result(None)
        else:
            done.set_exception(error)

    def work() -> None:
        error: Exception | None = None
        try:
            send(message, server, account)
        except Exception as e:
            error = e
        # The loop may have closed while it ran, when stormhook stopped.
        with contextlib.suppress(RuntimeError):
            loop.call_soon_threadsafe(finish, error)

    threading.Thread(target=work, name="stormhook-mail", daemon=True).start()
    await done


# What to check, by the error a send ended with. Anything else is named by its type
# alone, as every error here is: the text can quote the server's reply.
_HINTS: tuple[tuple[type[BaseException], str], ...] = (
    (smtplib.SMTPAuthenticationError, "the server refused the username or password"),
    (
        smtplib.SMTPNotSupportedError,
        "the server does not support something these settings need:"
        " STARTTLS, a login or a non-ASCII address",
    ),
    (smtplib.SMTPRecipientsRefused, "the server refused the to address"),
    (smtplib.SMTPSenderRefused, "the server refused the from address"),
    (ssl.SSLCertVerificationError, "the server's certificate could not be verified"),
    (ssl.SSLError, "TLS failed; check the port and the security setting"),
    (socket.gaierror, "the server's name could not be found"),
    (TimeoutError, "the server did not answer in time"),
    (ConnectionError, "the server could not be reached"),
)


def failure_hint(e: BaseException) -> str | None:
    """Say what to check after a send failed with ``e``, or None if nothing to say.

    Never quotes ``e``'s text, which can hold an address from the server's reply.
    """
    if getattr(e, "smtp_code", None) == 530:
        # Refused for want of a login. One refused only at RCPT TO has no smtp_code, so
        # it gets the hint for a refused to address instead.
        return "the server needs a login; set username and password"
    return next((h for t, h in _HINTS if isinstance(e, t)), None)


class Mailer:
    """Gathers events and emails them, a minute after the first, as one message."""

    def __init__(
        self,
        server: SmtpServer,
        account: EmailAccount,
        *,
        send: SendEmail = send,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
        gather: float = GATHER_SECONDS,
    ) -> None:
        """Set up with nothing to send."""
        self._server = server
        self._account = account
        self._send = send
        # Stamps each email's Date; the service replaces it with the time it trusts.
        self.clock = clock
        self._sleep = sleep
        self._gather = gather
        self._monotonic = monotonic
        # When the first event not yet taken for an email was reported: its email goes
        # a minute after, however long the one before took to send.
        self._first: float | None = None
        # Whether a try is on its thread now: a batch caught then may still arrive.
        self._in_flight = False
        self._events: list[Event] = []
        self._wake = asyncio.Event()
        self.failed = 0

    def report(self, event: Event) -> None:
        """Queue ``event`` for the next email."""
        if self._first is None:
            self._first = self._monotonic()
        self._events.append(event)
        self._wake.set()

    async def run(self) -> None:
        """Send what is reported until cancelled."""
        batch: list[Event] = []
        try:
            while True:
                await self._wake.wait()
                first = self._first if self._first is not None else self._monotonic()
                wait = self._gather - (self._monotonic() - first)
                if wait > 0:
                    await self._sleep(wait)
                # Together, with nothing awaited between: an event reported later
                # sets the wake again, and its time, and waits for the next email.
                self._wake.clear()
                batch, self._events, self._first = self._events, [], None
                await self._deliver(batch)
                batch = []
        finally:
            unsent = len(self._events)
            if batch and self._in_flight:
                log.warning(
                    "Stopping during a send; %d report(s) may not have been emailed",
                    len(batch),
                )
            else:
                unsent += len(batch)
            if unsent:
                log.warning("Stopping with %d report(s) not emailed", unsent)

    async def _try(self, message: EmailMessage) -> None:
        """Run one send on a thread of its own, which nothing waits for at exit."""
        self._in_flight = True
        cancelled = False
        try:
            await send_detached(self._send, message, self._server, self._account)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # Left set when stopped mid-send, for the stopping log to tell.
            if not cancelled:
                self._in_flight = False

    async def _deliver(self, batch: list[Event]) -> None:
        try:
            message = compose(batch, self._account, now=self.clock())
        except Exception as e:
            # A bug here must not end the mailer, nor with it the polling it runs beside.
            self.failed += 1
            log.error(
                "Could not write the failure email (%s); %d report(s) not emailed",
                type(e).__name__,
                len(batch),
            )
            return
        waits = iter(RETRY_SECONDS)
        attempt = 0
        while True:
            attempt += 1
            try:
                # Awaited to the end, never abandoned: a try left running could still
                # deliver while the next one starts. ``send`` keeps to its own deadline.
                await self._try(message)
            except Exception as e:
                # The type only: the text can quote the server, and the server the
                # addresses.
                wait = next(waits, None)
                if wait is None:
                    self.failed += 1
                    log.error(
                        "Could not send the failure email after %d attempts (%s);"
                        " %d report(s) not emailed",
                        attempt,
                        type(e).__name__,
                        len(batch),
                    )
                    return
                log.warning(
                    "Could not send the failure email (%s); trying again in %d seconds",
                    type(e).__name__,
                    wait,
                )
                await self._sleep(wait)
            else:
                log.info("Sent the failure email: %d report(s)", len(batch))
                return
