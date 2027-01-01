import asyncio
import email.utils
import logging
import smtplib
import socket
import ssl
import sys
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
from typing import Any

import httpx2
import pytest
from fastapi.testclient import TestClient
from test_nws_alerts import CONTACT, Feed, collection

from stormhook import __main__ as cli
from stormhook import __version__, config, mail
from stormhook.app import create_app
from stormhook.config import EmailAccount, SmtpServer
from stormhook.poller import AlertsPoller

# Invented, like every address and place here.
LATITUDE, LONGITUDE = "35.2226", "-97.4395"
TO = "owner@example.com"
FROM = "stormhook@mail.example.com"
PASSWORD = "invented-smtp-password-7731"
NOW = datetime(2026, 12, 5, 23, 0, tzinfo=UTC)

CONFIG_TOML = """
[email]
smtp_host = "smtp.example.com"
smtp_port = 587
security = "starttls"

[[targets]]
id = "ha-tornado"
name = "Home Assistant: tornado"

[[triggers]]
id = "tornado-warning"
name = "Tornado warning"
target = "ha-tornado"
report = ["started", "updated", "ended"]
source = "nws.alerts"
events = ["Tornado Warning"]
"""

SECRETS_TOML = f"""
[location]
latitude = {LATITUDE}
longitude = {LONGITUDE}

[contact]
email = "{CONTACT}"

[email]
to = "{TO}"
from = "{FROM}"
username = "{FROM}"
password = "{PASSWORD}"

[targets.ha-tornado]
url = "http://ha.example.invalid:8123/api/webhook/invented-webhook-id-5150"
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG_TOML, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    return tmp_path


def server(security: str = "starttls", port: int = 587) -> SmtpServer:
    return SmtpServer.model_validate(
        {"smtp_host": "smtp.example.com", "smtp_port": port, "security": security}
    )


def account(*, login: bool = True) -> EmailAccount:
    fields: dict[str, Any] = {"to": TO, "from": FROM}
    if login:
        fields |= {"username": FROM, "password": PASSWORD}
    return EmailAccount.model_validate(fields)


ABOUT = mail.About(
    trigger="tornado-warning",
    trigger_name="Tornado warning",
    transition="started",
    item="KOUN.TO.W.0042.2026",
    target="ha-tornado",
)


def text_of(message: EmailMessage) -> str:
    return message.as_string()


# What an email says


def test_one_event_is_its_own_subject_and_says_when() -> None:
    message = mail.compose(
        [mail.stale("NWS alerts", 10, at=NOW)], account(), now=NOW + timedelta(minutes=1)
    )
    assert message["Subject"] == "stormhook: NWS alerts are stale"
    assert message["From"] == FROM
    assert message["To"] == TO
    assert message.get_content_type() == "text/plain"
    body = message.get_content()
    assert body.startswith("2026-12-05 23:00 UTC: NWS alerts are stale.\n")
    assert "for over 10 minutes" in body
    assert f"stormhook {__version__}" in body


def test_several_events_go_oldest_first_under_one_subject() -> None:
    events = [
        mail.current("NWS alerts", at=NOW + timedelta(minutes=5), last=None),
        mail.stale("NWS alerts", 10, at=NOW),
    ]
    message = mail.compose(events, account(), now=NOW)
    assert message["Subject"] == "stormhook: 2 reports, NWS alerts are stale first"
    body = message.get_content()
    assert body.index("are stale.") < body.index("are current again.")


def test_the_all_clear_says_how_long_the_source_went_unread() -> None:
    # The email saying it was stale may never have gone, in an outage that took the
    # mail server out of reach too, so the all-clear has to say it on its own.
    back = mail.current("NWS alerts", at=NOW + timedelta(minutes=48), last=NOW)
    assert back.detail == (
        "NWS alerts were fetched successfully again. The last successful fetch before"
        " that was at 2026-12-05 23:00 UTC, 48 minutes earlier."
    )
    first = mail.current("NWS alerts", at=NOW, last=None)
    assert first.detail.endswith("No fetch had succeeded since stormhook started.")


def test_the_message_id_names_the_sending_domain_and_not_this_machine() -> None:
    message = mail.compose([mail.stale("NWS alerts", 10, at=NOW)], account(), now=NOW)
    assert message["Message-ID"].endswith("@mail.example.com>")
    assert socket.getfqdn() not in message["Message-ID"]


def test_the_test_email_says_what_it_is() -> None:
    message = mail.compose([], account(), now=NOW, test=True)
    assert message["Subject"] == "stormhook: test email"
    assert "This is a test" in message.get_content()


def test_delivery_and_callback_events_name_the_delivery_and_nothing_secret() -> None:
    events = [
        mail.delivery_failed(ABOUT, "HTTP 503", at=NOW),
        mail.callback_missed(ABOUT, at=NOW),
        mail.callback_failed(ABOUT, "Notify service said no", at=NOW),
        mail.callback_failed(ABOUT, None, at=NOW, late=True),
        mail.callback_late(ABOUT, at=NOW),
    ]
    for event in events:
        assert (
            "Trigger Tornado warning reported started for"
            " KOUN.TO.W.0042.2026 to target ha-tornado." in event.detail
        )
    assert "failed (HTTP 503)" in events[0].detail
    assert 'It said: "Notify service said no"' in events[2].detail
    assert "called back late to say it failed." in events[3].detail
    text = text_of(mail.compose(events, account(), now=NOW))
    assert "webhook" not in text
    assert LATITUDE not in text
    assert CONTACT not in text


def test_a_reason_that_cannot_be_sent_as_written_costs_no_other_report() -> None:
    # Half of a character, which no email can hold. It goes as a question mark, and the
    # reports gathered with it are still emailed.
    events = [
        mail.callback_failed(ABOUT, "the siren \ud800 did not answer", at=NOW),
        mail.stale("NWS alerts", 10, at=NOW),
    ]
    assert events[0].detail.endswith('It said: "the siren ? did not answer"')
    # The email wraps its lines, so only the start of each report is looked for.
    text = text_of(mail.compose(events, account(), now=NOW))
    assert "It said:" in text and "NWS alerts" in text


def test_a_receivers_reason_is_cut_and_kept_to_one_line() -> None:
    reason = "first line\nsecond  line " + "x" * 600
    detail = mail.callback_failed(ABOUT, reason, at=NOW).detail
    said = detail.split('It said: "', 1)[1].rstrip('"')
    assert "\n" not in said
    assert said.startswith("first line second line x")
    assert len(said) <= mail.REASON_LIMIT


# Gathering and sending


class Sends:
    """A stand-in for the SMTP send: records each message, failing as told."""

    def __init__(self, failures: int = 0) -> None:
        """Succeed after ``failures`` failures."""
        self.failures = failures
        self.messages: list[EmailMessage] = []
        self.tries = 0
        self.sent = asyncio.Event()

    def __call__(self, message: EmailMessage, server: SmtpServer, account: EmailAccount) -> None:
        self.tries += 1
        if self.failures:
            self.failures -= 1
            # Text that quotes an address, as a server's reply can: none of it is logged.
            raise smtplib.SMTPServerDisconnected(f"closed while sending to {TO}")
        self.messages.append(message)


class Waits:
    """Records each wait; the first, the gather, lasts until the test opens it."""

    def __init__(self) -> None:
        """Start closed, with nothing waited yet."""
        self.seconds: list[float] = []
        self.gathering = asyncio.Event()
        self.open = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.seconds.append(seconds)
        if seconds == mail.GATHER_SECONDS and not self.open.is_set():
            self.gathering.set()
            await self.open.wait()


async def settle(condition: Any) -> None:
    for _ in range(500):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


@pytest.mark.anyio
async def test_events_within_the_minute_go_as_one_email(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    sends, waits = Sends(), Waits()
    mailer = mail.Mailer(
        server(), account(), send=sends, sleep=waits, clock=lambda: NOW, monotonic=lambda: 0.0
    )
    running = asyncio.create_task(mailer.run())
    mailer.report(mail.stale("NWS alerts", 10, at=NOW))
    await asyncio.wait_for(waits.gathering.wait(), 5)
    mailer.report(mail.current("NWS alerts", at=NOW + timedelta(seconds=30), last=None))
    waits.open.set()
    # The log line, not the message: the send has the message before it is logged as sent.
    await settle(lambda: "Sent the failure email: 2 report(s)" in caplog.text)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    (message,) = sends.messages
    assert message["Subject"] == "stormhook: 2 reports, NWS alerts are stale first"
    assert waits.seconds == [mail.GATHER_SECONDS]
    assert TO not in caplog.text
    assert FROM not in caplog.text


@pytest.mark.anyio
async def test_an_event_reported_while_one_is_sent_goes_in_the_next() -> None:
    sends, waits = Sends(), Waits()
    waits.open.set()
    mailer = mail.Mailer(
        server(), account(), send=sends, sleep=waits, clock=lambda: NOW, monotonic=lambda: 0.0
    )
    first = mail.stale("NWS alerts", 10, at=NOW)
    second = mail.current("NWS alerts", at=NOW, last=None)

    def report_during(message: EmailMessage, s: SmtpServer, a: EmailAccount) -> None:
        if sends.tries == 0:
            mailer.report(second)
        sends(message, s, a)

    mailer._send = report_during
    running = asyncio.create_task(mailer.run())
    mailer.report(first)
    await settle(lambda: len(sends.messages) == 2)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert [m["Subject"] for m in sends.messages] == [
        "stormhook: NWS alerts are stale",
        "stormhook: NWS alerts are current again",
    ]


@pytest.mark.anyio
async def test_an_event_waits_a_minute_from_itself_not_from_the_send_before_it() -> None:
    # Each wait moves the clock on; the second event comes during a refused send.
    now = [0.0]
    waited: list[float] = []

    async def wait(seconds: float) -> None:
        waited.append(seconds)
        now[0] += seconds

    sends = Sends(failures=1)
    mailer = mail.Mailer(
        server(), account(), send=sends, sleep=wait, clock=lambda: NOW, monotonic=lambda: now[0]
    )

    def report_during(message: EmailMessage, s: SmtpServer, a: EmailAccount) -> None:
        if sends.tries == 0:
            mailer.report(mail.current("NWS alerts", at=NOW, last=None))
        sends(message, s, a)

    mailer._send = report_during
    running = asyncio.create_task(mailer.run())
    mailer.report(mail.stale("NWS alerts", 10, at=NOW))
    await settle(lambda: len(sends.messages) == 2)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    # The gather, then the retry, which takes the second event past its minute: it
    # goes at once rather than after another.
    assert waited == [mail.GATHER_SECONDS, mail.RETRY_SECONDS[0]]
    assert [m["Subject"] for m in sends.messages] == [
        "stormhook: NWS alerts are stale",
        "stormhook: NWS alerts are current again",
    ]


@pytest.mark.anyio
async def test_a_failed_send_is_tried_again_after_a_minute_and_then_five(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sends, waits = Sends(failures=2), Waits()
    waits.open.set()
    mailer = mail.Mailer(
        server(), account(), send=sends, sleep=waits, clock=lambda: NOW, monotonic=lambda: 0.0
    )
    running = asyncio.create_task(mailer.run())
    mailer.report(mail.stale("NWS alerts", 10, at=NOW))
    await settle(lambda: sends.messages)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert sends.tries == 3
    assert waits.seconds == [mail.GATHER_SECONDS, *mail.RETRY_SECONDS]
    assert mailer.failed == 0
    assert "Could not send the failure email (SMTPServerDisconnected)" in caplog.text
    assert TO not in caplog.text


@pytest.mark.anyio
async def test_an_email_that_cannot_be_sent_is_counted_and_logged_by_type(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sends, waits = Sends(failures=3), Waits()
    waits.open.set()
    mailer = mail.Mailer(
        server(), account(), send=sends, sleep=waits, clock=lambda: NOW, monotonic=lambda: 0.0
    )
    running = asyncio.create_task(mailer.run())
    mailer.report(mail.stale("NWS alerts", 10, at=NOW))
    await settle(lambda: mailer.failed)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert sends.tries == 3
    assert mailer.failed == 1
    assert (
        "Could not send the failure email after 3 attempts (SMTPServerDisconnected);"
        " 1 report(s) not emailed" in caplog.text
    )
    assert TO not in caplog.text
    assert "closed while sending" not in caplog.text


@pytest.mark.anyio
async def test_an_email_that_cannot_be_written_is_counted_and_the_mailer_goes_on(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: Any, **kw: Any) -> EmailMessage:
        raise RuntimeError(f"broken while writing to {TO}")

    monkeypatch.setattr(mail, "compose", broken)
    sends, waits = Sends(), Waits()
    waits.open.set()
    mailer = mail.Mailer(
        server(), account(), send=sends, sleep=waits, clock=lambda: NOW, monotonic=lambda: 0.0
    )
    running = asyncio.create_task(mailer.run())
    mailer.report(mail.stale("NWS alerts", 10, at=NOW))
    await settle(lambda: mailer.failed)
    # Still running, so the polling it runs beside goes on too.
    await asyncio.sleep(0.05)
    assert not running.done()
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert sends.tries == 0
    assert "Could not write the failure email (RuntimeError); 1 report(s) not emailed" in (
        caplog.text
    )
    assert TO not in caplog.text


@pytest.mark.anyio
async def test_stopping_with_reports_not_yet_sent_says_so(
    caplog: pytest.LogCaptureFixture,
) -> None:
    waits = Waits()
    mailer = mail.Mailer(
        server(), account(), send=Sends(), sleep=waits, clock=lambda: NOW, monotonic=lambda: 0.0
    )
    running = asyncio.create_task(mailer.run())
    mailer.report(mail.stale("NWS alerts", 10, at=NOW))
    await asyncio.wait_for(waits.gathering.wait(), 5)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert "Stopping with 1 report(s) not emailed" in caplog.text


# Through an SMTP server


class SmtpServerStub:
    """A minimal SMTP server on localhost: takes one message and keeps it."""

    def __init__(self, quit_reply: str = "221 bye") -> None:
        """Listen on a free port; answer QUIT with ``quit_reply``."""
        self.quit_reply = quit_reply
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.commands: list[str] = []
        self.data = ""
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        connection, _ = self.listener.accept()
        with connection, connection.makefile("rwb") as stream:

            def say(line: str) -> None:
                stream.write(line.encode() + b"\r\n")
                stream.flush()

            say("220 smtp.example.com ready")
            while line := stream.readline().decode().rstrip("\r\n"):
                self.commands.append(line.split(" ", 1)[0].upper())
                verb = self.commands[-1]
                if verb in {"EHLO", "HELO"}:
                    say("250 smtp.example.com")
                elif verb == "DATA":
                    say("354 go ahead")
                    lines = []
                    while (body := stream.readline().decode()) != ".\r\n":
                        lines.append(body)
                    self.data = "".join(lines)
                    say("250 queued")
                elif verb == "QUIT":
                    say(self.quit_reply)
                    return
                else:
                    say("250 ok")


@pytest.fixture
def smtp_stub() -> Iterator[SmtpServerStub]:
    stub = SmtpServerStub()
    yield stub
    stub.listener.close()
    stub.thread.join(5)


def test_a_message_goes_through_a_real_smtp_conversation(smtp_stub: SmtpServerStub) -> None:
    local = SmtpServer.model_validate(
        {"smtp_host": "127.0.0.1", "smtp_port": smtp_stub.port, "security": "none"}
    )
    message = mail.compose([mail.stale("NWS alerts", 10, at=NOW)], account(login=False), now=NOW)
    mail.send(message, local, account(login=False))
    smtp_stub.thread.join(5)
    assert smtp_stub.commands == ["EHLO", "MAIL", "RCPT", "DATA", "QUIT"]
    assert "Subject: stormhook: NWS alerts are stale" in smtp_stub.data


def test_starttls_is_never_given_up_for_the_clear(smtp_stub: SmtpServerStub) -> None:
    # The stub offers no STARTTLS, as a server stripped of it in transit would not.
    local = SmtpServer.model_validate(
        {"smtp_host": "127.0.0.1", "smtp_port": smtp_stub.port, "security": "starttls"}
    )
    message = mail.compose([mail.stale("NWS alerts", 10, at=NOW)], account(), now=NOW)
    with pytest.raises(smtplib.SMTPNotSupportedError):
        mail.send(message, local, account())
    smtp_stub.thread.join(5)
    assert "MAIL" not in smtp_stub.commands
    assert "AUTH" not in smtp_stub.commands
    assert smtp_stub.data == ""


class FakeSmtp:
    """Records how smtplib is used, without a network."""

    def __init__(self, made: list[FakeSmtp], **kw: Any) -> None:
        """Record the connection in ``made``."""
        self.kw = kw
        self.host, self.port = "", 0
        self.sock = None
        self.calls: list[tuple[str, Any]] = []
        made.append(self)

    def connect(self, host: str, port: int) -> None:
        self.host, self.port = host, port

    def __enter__(self) -> FakeSmtp:
        """Use it as smtplib's own is used."""
        return self

    def __exit__(self, *exc: object) -> None:
        """Close it, as QUIT does."""
        self.calls.append(("quit", None))

    def starttls(self, *, context: ssl.SSLContext) -> None:
        self.calls.append(("starttls", context))

    def login(self, user: str, password: str) -> None:
        self.calls.append(("login", (user, password)))

    def send_message(self, message: EmailMessage) -> None:
        self.calls.append(("send", message["Subject"]))


@pytest.fixture
def fake_smtp(monkeypatch: pytest.MonkeyPatch) -> list[FakeSmtp]:
    made: list[FakeSmtp] = []
    monkeypatch.setattr(smtplib, "SMTP", lambda *a, **kw: FakeSmtp(made, *a, **kw))
    monkeypatch.setattr(smtplib, "SMTP_SSL", lambda *a, **kw: FakeSmtp(made, *a, tls=True, **kw))
    return made


@pytest.mark.parametrize(
    ("security", "starttls", "tls"),
    [("starttls", True, False), ("tls", False, True), ("none", False, False)],
)
def test_the_security_setting_decides_how_tls_is_used(
    fake_smtp: list[FakeSmtp], security: str, starttls: bool, tls: bool
) -> None:
    message = mail.compose([], account(), now=NOW, test=True)
    mail.send(message, server(security), account())
    (smtp,) = fake_smtp
    verbs = [name for name, _ in smtp.calls]
    assert verbs == [*(["starttls"] if starttls else []), "login", "send", "quit"]
    assert smtp.kw.get("tls", False) is tls
    assert smtp.kw["timeout"] == mail.SOCKET_TIMEOUT_SECONDS
    assert (smtp.host, smtp.port) == (server(security).smtp_host, server(security).smtp_port)
    if tls:
        assert smtp.kw["context"].verify_mode == ssl.CERT_REQUIRED
    if starttls:
        assert smtp.calls[0][1].verify_mode == ssl.CERT_REQUIRED
    assert ("login", (FROM, PASSWORD)) in smtp.calls


def test_no_login_without_a_username_and_password(fake_smtp: list[FakeSmtp]) -> None:
    mail.send(
        mail.compose([], account(login=False), now=NOW, test=True), server(), account(login=False)
    )
    assert [name for name, _ in fake_smtp[0].calls] == ["starttls", "send", "quit"]


# With the poller


class Recorder(mail.Mailer):
    """A mailer that keeps what is reported and sends nothing."""

    def __init__(self) -> None:
        """Keep nothing yet."""
        super().__init__(server(), account(), send=Sends())
        self.reported: list[mail.Event] = []

    def report(self, event: mail.Event) -> None:
        self.reported.append(event)


@pytest.mark.anyio
async def test_the_poller_reports_staleness_and_recovery_to_the_mailer(
    data_dir: Path,
) -> None:
    elapsed = [0.0]
    feed = Feed()

    def slow(request: httpx2.Request) -> httpx2.Response:
        # Six minutes pass with every request; staleness sets in after ten.
        elapsed[0] += 360.0
        return feed(request)

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    # Good at six minutes, then two failures: stale at eighteen, back at twenty-four.
    feed.queue(collection())
    feed.fail()
    feed.fail()
    feed.queue(collection())
    feed.responses.append(stop)
    recorder = Recorder()
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(slow)),
        monotonic=lambda: elapsed[0],
        clock=lambda: NOW + timedelta(seconds=elapsed[0]),
        interval=0,
        mailer=recorder,
    )
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    assert [e.title for e in recorder.reported] == [
        "NWS alerts are stale",
        "NWS alerts are current again",
    ]
    assert recorder.reported[1].detail.endswith(
        "The last successful fetch before that was at 2026-12-05 23:06 UTC, 18 minutes earlier."
    )
    text = text_of(mail.compose(recorder.reported, account(), now=NOW))
    assert LATITUDE not in text
    assert LONGITUDE not in text
    assert CONTACT not in text


@pytest.mark.anyio
async def test_alerts_turn_stale_and_are_reported_while_a_poll_hangs(data_dir: Path) -> None:
    elapsed = [0.0]
    hung = asyncio.Event()

    async def hang(request: httpx2.Request) -> httpx2.Response:
        hung.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    recorder = Recorder()
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(hang)),
        monotonic=lambda: elapsed[0],
        clock=lambda: NOW,
        mailer=recorder,
    )
    poller.watch_seconds = 0.01
    running = asyncio.create_task(poller.service.run())
    await asyncio.wait_for(hung.wait(), 5)
    elapsed[0] = 3600.0
    await settle(lambda: recorder.reported)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    await poller.aclose()
    assert [e.title for e in recorder.reported] == ["NWS alerts are stale"]


def test_health_counts_emails_that_could_not_be_sent(data_dir: Path) -> None:
    feed = Feed()
    for _ in range(50):
        feed.queue(collection())
    recorder = Recorder()
    recorder.failed = 2
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(feed)),
        interval=0.01,
        mailer=recorder,
    )
    with TestClient(create_app(poller.service)) as http:
        health = http.get("/health")
    assert health.status_code == 200
    assert health.json()["failed_emails"] == 2


def test_health_says_nothing_of_email_when_it_is_not_set_up(data_dir: Path) -> None:
    feed = Feed()
    for _ in range(50):
        feed.queue(collection())
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(feed)),
        interval=0.01,
    )
    with TestClient(create_app(poller.service)) as http:
        assert "failed_emails" not in http.get("/health").json()


# From the command line


def test_the_service_gets_a_mailer_once_email_is_set_up(data_dir: Path) -> None:
    service = cli.make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert isinstance(service.mailer, mail.Mailer)
    (data_dir / config.CONFIG_FILE).write_text(
        CONFIG_TOML.split("[email]")[0] + "[[targets]]" + CONFIG_TOML.split("[[targets]]", 1)[1],
        encoding="utf-8",
    )
    service = cli.make_service(config.load(data_dir), data_dir)
    assert service is not None
    assert service.mailer is None


def test_a_test_email_is_sent_and_said_to_be(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    sent: list[EmailMessage] = []
    monkeypatch.setattr(mail, "send", lambda message, s, a: sent.append(message))
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--data-dir", str(data_dir), "--test-email"])
    assert stopped.value.code == 0
    (message,) = sent
    assert message["Subject"] == "stormhook: test email"
    out = capsys.readouterr()
    assert out.out == "Sent a test email to the address in secrets.toml.\n"
    assert TO not in out.out + out.err


def test_a_test_email_that_fails_says_what_to_check_and_nothing_else(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(message: EmailMessage, s: SmtpServer, a: EmailAccount) -> None:
        raise smtplib.SMTPAuthenticationError(535, f"bad password for {FROM}".encode())

    monkeypatch.setattr(mail, "send", refuse)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--data-dir", str(data_dir), "--test-email"])
    assert stopped.value.code == (
        "stormhook: could not send the test email (SMTPAuthenticationError):"
        " the server refused the username or password"
    )
    out = capsys.readouterr()
    assert FROM not in out.out + out.err


def test_a_test_email_refused_for_want_of_a_login_says_so(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(message: EmailMessage, s: SmtpServer, a: EmailAccount) -> None:
        raise smtplib.SMTPSenderRefused(530, b"5.7.0 Authentication required", FROM)

    monkeypatch.setattr(mail, "send", refuse)
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--data-dir", str(data_dir), "--test-email"])
    assert stopped.value.code == (
        "stormhook: could not send the test email (SMTPSenderRefused):"
        " the server needs a login; set username and password"
    )


def test_failure_hints_name_what_to_check() -> None:
    assert (
        mail.failure_hint(smtplib.SMTPAuthenticationError(535, b"x"))
        == "the server refused the username or password"
    )
    assert (
        mail.failure_hint(smtplib.SMTPSenderRefused(530, b"x", FROM))
        == "the server needs a login; set username and password"
    )
    assert mail.failure_hint(ValueError()) is None


@pytest.mark.anyio
async def test_a_detached_send_raises_what_the_send_raised() -> None:
    message = mail.compose([], account(), now=NOW, test=True)

    def refuse(m: EmailMessage, s: SmtpServer, a: EmailAccount) -> None:
        raise smtplib.SMTPDataError(554, b"x")

    with pytest.raises(smtplib.SMTPDataError):
        await mail.send_detached(refuse, message, server(), account())
    sent: list[EmailMessage] = []
    await mail.send_detached(lambda m, s, a: sent.append(m), message, server(), account())
    assert sent == [message]


def test_a_test_email_without_email_set_up_says_what_is_missing(data_dir: Path) -> None:
    (data_dir / config.CONFIG_FILE).write_text("", encoding="utf-8")
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--data-dir", str(data_dir), "--test-email"])
    assert stopped.value.code == (
        "stormhook: email is not set up; it needs [email] in both config.toml and secrets.toml"
    )


@pytest.mark.anyio
async def test_email_times_follow_the_api_while_the_system_clock_is_off(
    data_dir: Path,
) -> None:
    # A Pi that booted without NTP: its clock five hours behind the API's.
    elapsed = [0.0]
    behind = timedelta(hours=5)

    def answer(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 360.0
        date = email.utils.format_datetime(NOW + timedelta(seconds=elapsed[0]), usegmt=True)
        return httpx2.Response(200, json=collection(), headers={"Date": date})

    def refuse(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 360.0
        raise httpx2.ConnectError("refused", request=request)

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    answers = [answer, refuse, refuse, answer, stop]
    recorder = Recorder()
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: answers.pop(0)(r))),
        monotonic=lambda: elapsed[0],
        clock=lambda: NOW - behind + timedelta(seconds=elapsed[0]),
        interval=0,
        mailer=recorder,
    )
    assert recorder.clock == poller.trusted_now
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    stale, back = recorder.reported
    assert stale.at == NOW + timedelta(minutes=18)
    assert back.at == NOW + timedelta(minutes=24)
    assert back.detail.endswith(
        "The last successful fetch before that was at 2026-12-05 23:06 UTC, 18 minutes earlier."
    )


@pytest.mark.anyio
async def test_email_times_hold_when_ntp_puts_the_system_clock_right_mid_outage(
    data_dir: Path,
) -> None:
    # The clock starts five hours behind; NTP puts it right after the one good fetch,
    # while the NWS is out of reach and no dated answer says so.
    elapsed = [0.0]
    behind = [timedelta(hours=5)]

    def answer(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 360.0
        date = email.utils.format_datetime(NOW + timedelta(seconds=elapsed[0]), usegmt=True)
        return httpx2.Response(200, json=collection(), headers={"Date": date})

    def refuse(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 360.0
        behind[0] = timedelta(0)
        raise httpx2.ConnectError("refused", request=request)

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    answers = [answer, refuse, refuse, stop]
    recorder = Recorder()
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: answers.pop(0)(r))),
        monotonic=lambda: elapsed[0],
        clock=lambda: NOW - behind[0] + timedelta(seconds=elapsed[0]),
        interval=0,
        mailer=recorder,
    )
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    (stale,) = recorder.reported
    assert stale.at == NOW + timedelta(minutes=18)


class StallingSmtp:
    """An SMTP server on localhost that stops answering at one point and holds on."""

    def __init__(self, stall: str) -> None:
        """Listen on a free port; stop answering at ``stall``."""
        self.stall = stall
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.done = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        connection, _ = self.listener.accept()
        with connection, connection.makefile("rwb") as stream:

            def say(line: str) -> None:
                stream.write(line.encode() + b"\r\n")
                stream.flush()

            if self.stall != "greeting":
                say("220 smtp.example.com ready")
                while line := stream.readline().decode():
                    verb = line.split(" ", 1)[0].strip().upper()
                    if verb in {"EHLO", "HELO"}:
                        if self.stall == "ehlo":
                            break
                        say("250 smtp.example.com")
                    elif verb == "DATA":
                        say("354 go ahead")
                        while stream.readline().decode() not in {".\r\n", ""}:
                            pass
                        break
                    else:
                        say("250 ok")
            # Hold the connection open, answering nothing, until the test is over.
            self.done.wait(60)


@pytest.mark.skipif(
    sys.platform == "win32", reason="a shutdown does not wake a blocked read on Windows"
)
@pytest.mark.parametrize("stall", ["greeting", "ehlo", "data"])
def test_a_try_is_cut_off_at_its_deadline_wherever_the_server_stalls(stall: str) -> None:
    stub = StallingSmtp(stall)
    message = mail.compose([], account(), now=NOW, test=True)
    started = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            mail.send(
                message,
                SmtpServer.model_validate(
                    {"smtp_host": "127.0.0.1", "smtp_port": stub.port, "security": "none"}
                ),
                account(login=False),
                deadline=0.5,
            )
    finally:
        stub.done.set()
        stub.listener.close()
        stub.thread.join(5)
    # Well inside the 30 second socket timeout, which would otherwise end it.
    assert time.monotonic() - started < 10


@pytest.mark.anyio
async def test_a_retry_never_starts_while_the_try_before_it_is_still_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A deadline the mailer would once have kept by leaving the try running.
    monkeypatch.setattr(mail, "DEADLINE_SECONDS", 0.05)
    release = threading.Event()
    running = [0]
    most = [0]
    sends = Sends(failures=1)

    def slow(message: EmailMessage, s: SmtpServer, a: EmailAccount) -> None:
        running[0] += 1
        most[0] = max(most[0], running[0])
        try:
            if sends.tries == 0:
                release.wait(5)
            sends(message, s, a)
        finally:
            running[0] -= 1

    async def no_wait(seconds: float) -> None:
        await asyncio.sleep(0)

    mailer = mail.Mailer(
        server(), account(), send=slow, sleep=no_wait, clock=lambda: NOW, monotonic=lambda: 0.0
    )
    running_task = asyncio.create_task(mailer.run())
    mailer.report(mail.stale("NWS alerts", 10, at=NOW))
    asyncio.get_running_loop().call_later(0.3, release.set)
    await settle(lambda: sends.tries >= 2)
    # Time for any try left running beside the others to land too.
    await asyncio.sleep(0.3)
    running_task.cancel()
    await asyncio.gather(running_task, return_exceptions=True)
    assert most[0] == 1
    assert sends.tries == 2
    assert len(sends.messages) == 1
    assert mailer.failed == 0


def test_tls_checks_the_certificate_against_the_configured_host(
    smtp_stub: SmtpServerStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The socket is opened after the object is made: the name the certificate is
    # checked against must still be the server's.
    named: list[str | None] = []

    class Context:
        def wrap_socket(self, sock: socket.socket, *, server_hostname: str | None) -> socket.socket:
            named.append(server_hostname)
            return sock

    monkeypatch.setattr(ssl, "create_default_context", lambda: Context())
    message = mail.compose([], account(), now=NOW, test=True)
    mail.send(
        message,
        SmtpServer.model_validate(
            {"smtp_host": "127.0.0.1", "smtp_port": smtp_stub.port, "security": "tls"}
        ),
        account(login=False),
    )
    assert named == ["127.0.0.1"]
    assert "Subject: stormhook: test email" in smtp_stub.data


def test_a_deadline_passed_while_connecting_ends_the_try(
    smtp_stub: SmtpServerStub, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The deadline passes before there is a socket to shut down; the connection then
    # opens, and the try must still stop there.
    connect = smtplib.SMTP.connect

    def slow(self: smtplib.SMTP, host: str = "localhost", port: int = 0) -> tuple[int, bytes]:
        time.sleep(0.3)
        return connect(self, host, port)

    monkeypatch.setattr(smtplib.SMTP, "connect", slow)
    message = mail.compose([], account(), now=NOW, test=True)
    with pytest.raises(TimeoutError):
        mail.send(
            message,
            SmtpServer.model_validate(
                {"smtp_host": "127.0.0.1", "smtp_port": smtp_stub.port, "security": "none"}
            ),
            account(login=False),
            deadline=0.1,
        )
    assert smtp_stub.data == ""


@pytest.mark.anyio
async def test_an_undated_answer_keeps_the_api_time_while_the_system_clock_is_off(
    data_dir: Path,
) -> None:
    # Five hours behind, found so by a dated answer; then an answer with no Date. The
    # fetch it records is on the API's clock too, so the all-clear's gap is the real one.
    elapsed = [0.0]
    behind = timedelta(hours=5)

    def answer(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 360.0
        date = email.utils.format_datetime(NOW + timedelta(seconds=elapsed[0]), usegmt=True)
        return httpx2.Response(200, json=collection(), headers={"Date": date})

    def undated(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 360.0
        return httpx2.Response(200, json=collection())

    def refuse(request: httpx2.Request) -> httpx2.Response:
        elapsed[0] += 360.0
        raise httpx2.ConnectError("refused", request=request)

    def stop(request: httpx2.Request) -> httpx2.Response:
        raise asyncio.CancelledError

    answers = [answer, undated, refuse, refuse, answer, stop]
    recorder = Recorder()
    poller = AlertsPoller(
        config.load(data_dir),
        data_dir,
        client=httpx2.AsyncClient(transport=httpx2.MockTransport(lambda r: answers.pop(0)(r))),
        monotonic=lambda: elapsed[0],
        clock=lambda: NOW - behind + timedelta(seconds=elapsed[0]),
        interval=0,
        mailer=recorder,
    )
    with pytest.raises(asyncio.CancelledError):
        await poller.service.run()
    await poller.aclose()
    stale, back = recorder.reported
    assert stale.at == NOW + timedelta(minutes=24)
    assert back.at == NOW + timedelta(minutes=30)
    assert back.detail.endswith(
        "The last successful fetch before that was at 2026-12-05 23:12 UTC, 18 minutes earlier."
    )


def test_a_message_the_server_took_is_sent_even_if_its_goodbye_fails() -> None:
    stub = SmtpServerStub(quit_reply="421 closing")
    message = mail.compose([], account(), now=NOW, test=True)
    try:
        mail.send(
            message,
            SmtpServer.model_validate(
                {"smtp_host": "127.0.0.1", "smtp_port": stub.port, "security": "none"}
            ),
            account(login=False),
        )
    finally:
        stub.listener.close()
        stub.thread.join(5)
    assert stub.commands[-1] == "QUIT"
    assert "Subject: stormhook: test email" in stub.data


def test_a_send_in_flight_does_not_hold_up_stopping(caplog: pytest.LogCaptureFixture) -> None:
    # Run as uvicorn runs stormhook, under asyncio.run, which joins the default
    # executor's threads as it closes.
    caplog.set_level(logging.WARNING, logger="stormhook")
    started, release, ended = threading.Event(), threading.Event(), threading.Event()

    def stuck(message: EmailMessage, s: SmtpServer, a: EmailAccount) -> None:
        started.set()
        release.wait(30)
        ended.set()

    async def main() -> None:
        mailer = mail.Mailer(
            server(), account(), send=stuck, clock=lambda: NOW, monotonic=lambda: 0.0, gather=0
        )
        running = asyncio.create_task(mailer.run())
        mailer.report(mail.stale("NWS alerts", 10, at=NOW))
        mailer.report(mail.current("NWS alerts", at=NOW, last=None))
        while not started.is_set():
            await asyncio.sleep(0.01)
        mailer.report(mail.stale("NWS alerts", 10, at=NOW))
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)

    try:
        asyncio.run(main())
        # Had stopping waited for the send, it would have ended by now.
        held_up = ended.is_set()
    finally:
        release.set()
    assert not held_up
    assert [r.getMessage() for r in caplog.records] == [
        "Stopping during a send; 2 report(s) may not have been emailed",
        "Stopping with 1 report(s) not emailed",
    ]
