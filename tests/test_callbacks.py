import asyncio
import email.utils
import json
import logging
import os
import socket
import stat
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
import uvicorn
from test_delivery import (
    CONFIG_TOML,
    SECRETS_TOML,
    TARGET_URL,
    TO_FORECAST,
    Sleeps,
    Target,
    answering,
    client_for,
    delivery,
    drain,
    nothing,
    poller_for,
    settings_with,
)
from test_nws_alerts import NOW, TOR, collection, feature
from test_spc_outlook import cake
from test_spc_outlook import read as read_outlook
from test_spc_probabilities import chances, hatched
from test_spc_probabilities import read as read_probability

from stormhook import __main__ as cli
from stormhook import config, mail
from stormhook.app import _RedactTokens, create_app, redact_access_log
from stormhook.callbacks import (
    CALLBACKS_FILE,
    KEY_FILE,
    TOKEN,
    Callbacks,
    load_key,
    new_token,
    token_for,
)
from stormhook.delivery import Sender
from stormhook.history import History
from stormhook.poller import AlertsPoller
from stormhook.service import Service
from stormhook.sources.spc_outlook import OutlookItem
from stormhook.storage import write_atomic

# Invented, like everything here.
BASE = "http://192.0.2.10:5002"
CALLBACKS = f'\n[callbacks]\nbase_url = "{BASE}"\ntimeout_seconds = 30\n'
EXPECT = ('source = "nws.alerts"', 'source = "nws.alerts"\nexpect_callback = true')
DLV = "dlv_invented0000000000000"
OTHER = "dlv_invented1111111111111"
ITEM = "Tornado Warning KOUN.TO.W.0042.2026"
ABOUT = mail.About("tornado-warning", "Tornado warning", "started", ITEM, "ha-tornado")
# What a receiver might say: an address in it, which must never reach the log.
REASON = "Pushover answered 500 for owner@example.com"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    text = CONFIG_TOML.replace(*EXPECT) + CALLBACKS
    (tmp_path / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    return tmp_path


@pytest.fixture
def target() -> Target:
    return Target()


def expecting(data_dir: Path) -> config.Settings:
    return settings_with(data_dir, CALLBACKS, replace=EXPECT)


def callbacks_in(
    data_dir: Path,
    *,
    timeout: float = 30.0,
    report: Callable[[mail.Event], None] | None = None,
    clock: Callable[[], datetime] = lambda: NOW,
    monotonic: Callable[[], float] = time.monotonic,
    base_url: str | None = BASE,
    mqtt_topic: str | None = None,
) -> Callbacks:
    return Callbacks(
        data_dir,
        load_key(data_dir),
        base_url=base_url,
        mqtt_topic=mqtt_topic,
        timeout=timeout,
        report=report,
        clock=clock,
        monotonic=monotonic,
    )


def token(data_dir: Path, delivery_id: str = DLV) -> str:
    return token_for(load_key(data_dir), delivery_id)


async def answered(callbacks: Callbacks, delivery_id: str = DLV) -> None:
    await callbacks.sending(delivery_id, ABOUT, NOW)
    await callbacks.answered(delivery_id)


async def settle(condition: Callable[[], bool], seconds: float = 5.0) -> None:
    for _ in range(int(seconds / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


@contextmanager
def loop_moved_on(seconds: float) -> Iterator[None]:
    """Move the running loop's clock on, so that a long timeout passes without a wait.

    A timeout short enough to wait out can pass before a slow runner has done what comes
    before it, as one did on Windows CI at 0.1 s and again at 0.5 s.
    """
    loop = asyncio.get_running_loop()
    now = loop.time
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(loop, "time", lambda: now() + seconds)
        yield


def asgi(poller: AlertsPoller) -> httpx2.AsyncClient:
    # The application without its lifespan: the poller is not run, only asked.
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=create_app(poller.service)),
        base_url="http://stormhook.test",
    )


def write_records(
    data_dir: Path, expires_at: datetime, ids: tuple[str, ...] = (DLV,), state: str = "waiting"
) -> None:
    records = [
        {
            "delivery": d,
            "trigger": "tornado-warning",
            "trigger_name": "Tornado warning",
            "transition": "started",
            "item": ITEM,
            "target": "ha-tornado",
            "state": state,
            "expires_at": expires_at.isoformat(),
        }
        for d in ids
    ]
    (data_dir / CALLBACKS_FILE).write_text(json.dumps({"records": records}), encoding="utf-8")


def raw_post(port: int, path: str) -> bytes:
    """POST an unreadable body to ``path`` exactly as written; return the status."""
    request = (
        f"POST {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 8\r\n"
        "Connection: close\r\n\r\nnot json"
    )
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        conn.sendall(request.encode("ascii"))
        return conn.recv(1024).split(b" ")[1]


def states(data_dir: Path) -> list[str] | None:
    path = data_dir / CALLBACKS_FILE
    if not path.exists():
        return None
    return [r["state"] for r in json.loads(path.read_text(encoding="utf-8"))["records"]]


# The key


def test_the_key_is_made_once_and_kept(data_dir: Path) -> None:
    first = load_key(data_dir)
    assert len(first) == 32
    assert load_key(data_dir) == first
    assert token_for(first, DLV) == token_for(first, DLV)
    assert token_for(first, DLV) != token_for(first, OTHER)
    assert token_for(first, DLV) != token_for(bytes(32), DLV)


@pytest.mark.anyio
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
async def test_the_key_and_the_callbacks_are_readable_by_their_owner_only(
    data_dir: Path,
) -> None:
    callbacks = callbacks_in(data_dir)
    await answered(callbacks)
    await callbacks.aclose()
    for name in (KEY_FILE, CALLBACKS_FILE):
        assert stat.S_IMODE(os.stat(data_dir / name).st_mode) == 0o600


def test_a_key_file_without_a_key_stops_stormhook_by_name(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (data_dir / KEY_FILE).write_text("not-a-key-at-all\n", encoding="ascii")
    with pytest.raises(SystemExit) as stopped:
        cli.main(["--data-dir", str(data_dir)])
    assert stopped.value.code == 1
    assert "stormhook: callback.key does not hold a 32-byte key in hex" in caplog.text
    assert "not-a-key-at-all" not in caplog.text


def test_a_key_that_cannot_be_saved_lasts_the_run(
    data_dir: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A read-only or full data directory: stormhook ran before callbacks, so it still runs.
    def refuse(path: Path, text: str, *, private: bool) -> None:
        raise PermissionError(f"denied writing {path}")

    monkeypatch.setattr("stormhook.callbacks.write_atomic", refuse)
    key = load_key(data_dir)
    assert len(key) == 32
    assert not (data_dir / KEY_FILE).exists()
    assert [r.getMessage() for r in caplog.records] == [
        "Could not save callback.key (PermissionError); callbacks due at a restart will not"
        " be taken"
    ]
    poller_for(data_dir, answering(), Target())


# The payload


@pytest.mark.anyio
async def test_a_base_url_ending_in_a_slash_makes_no_double_slash(
    data_dir: Path, target: Target
) -> None:
    text = CONFIG_TOML.replace(*EXPECT) + CALLBACKS.replace(f'"{BASE}"', f'"{BASE}/"')
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    poller = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    (sent,) = target.bodies
    url = sent["delivery"]["callback"]["url"]
    assert url == f"{BASE}/callbacks/{token(data_dir, sent['delivery']['id'])}"


@pytest.mark.anyio
async def test_every_try_carries_the_same_token_and_its_own_deadline(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    target.answer(503)
    poller = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    await poller.poll_once()
    await drain(poller.sender)
    first, second = target.bodies
    url = f"{BASE}/callbacks/{token(data_dir, first['delivery']['id'])}"
    for sent in (first, second):
        assert sent["delivery"]["callback"] == {
            "url": url,
            "mqtt_topic": None,
            "expires_at": (NOW + timedelta(seconds=30)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
    (record,) = poller.callbacks.records
    assert record.state == "waiting"
    await poller.aclose()
    assert url.rsplit("/", 1)[1] not in caplog.text


@pytest.mark.parametrize("base_url", [BASE, None])
def test_with_a_broker_a_callback_can_come_over_mqtt(data_dir: Path, base_url: str | None) -> None:
    callbacks = callbacks_in(data_dir, base_url=base_url, mqtt_topic="stormhook/callback")
    said = callbacks.payload(DLV, NOW)
    # One token, whichever way it comes back.
    assert said is not None
    assert said["mqtt_topic"] == f"stormhook/callback/{token(data_dir)}"
    assert said["url"] == (None if base_url is None else f"{BASE}/callbacks/{token(data_dir)}")


def test_the_topic_is_left_out_while_nobody_listens_and_a_url_would_do(data_dir: Path) -> None:
    heard = [True]
    callbacks = Callbacks(
        data_dir,
        load_key(data_dir),
        base_url=BASE,
        mqtt_topic="stormhook/callback",
        mqtt_heard=lambda: heard[0],
        timeout=30,
    )
    said = callbacks.payload(DLV, NOW)
    assert callbacks.over_mqtt and said is not None and said["mqtt_topic"] is not None
    # The receiver prefers the topic, and nothing would take what it published there.
    heard[0] = False
    said = callbacks.payload(DLV, NOW)
    assert not callbacks.over_mqtt and said is not None
    assert said["mqtt_topic"] is None and said["url"] == f"{BASE}/callbacks/{token(data_dir)}"


def test_the_topic_stays_where_it_is_the_only_way_back(data_dir: Path) -> None:
    callbacks = Callbacks(
        data_dir,
        load_key(data_dir),
        base_url=None,
        mqtt_topic="stormhook/callback",
        mqtt_heard=lambda: False,
        timeout=30,
    )
    said = callbacks.payload(DLV, NOW)
    # The broker keeps what is published there until stormhook listens again.
    assert callbacks.over_mqtt and said is not None
    assert said["mqtt_topic"] == f"stormhook/callback/{token(data_dir)}"


def test_every_token_has_the_one_shape(data_dir: Path) -> None:
    made = new_token()
    assert TOKEN.fullmatch(token(data_dir)) and TOKEN.fullmatch(made)
    assert made != new_token() and made != token(data_dir)
    # A name beside a token's is not one, nor is a token with more after it.
    assert not TOKEN.fullmatch("door") and not TOKEN.fullmatch(made + "/set")


@pytest.mark.anyio
async def test_the_first_poll_waits_for_the_callbacks_the_broker_kept(data_dir: Path) -> None:
    requests: list[httpx2.Request] = []
    feed = answering()

    def counted(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        return feed(request)

    poller = poller_for(data_dir, counted, Target())
    asked: list[tuple[str, int]] = []

    async def kept(source: str) -> None:
        asked.append((source, len(requests)))
        raise asyncio.CancelledError

    poller.service.kept_callbacks = kept  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await poller._poll()
    assert asked == [("nws.alerts", 0)]
    await poller.aclose()


def test_with_no_way_to_call_back_none_is_asked_for(data_dir: Path) -> None:
    assert callbacks_in(data_dir, base_url=None).payload(DLV, NOW) is None


@pytest.mark.anyio
async def test_a_trigger_that_expects_none_sends_no_callback(
    tmp_path: Path, target: Target
) -> None:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG_TOML, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    poller = poller_for(tmp_path, answering(collection(feature([TOR]))), target)
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert target.bodies[0]["delivery"]["callback"] is None
    assert poller.callbacks.records == []


@pytest.mark.anyio
async def test_the_wait_is_on_disk_before_the_request_and_before_the_outbox_lets_go(
    data_dir: Path, target: Target
) -> None:
    on_request: list[list[str] | None] = []
    target.on_request = lambda request: on_request.append(states(data_dir))
    saved: list[list[str] | None] = []

    async def save() -> None:
        saved.append(states(data_dir))

    callbacks = callbacks_in(data_dir)
    sender = Sender(expecting(data_dir), save=save, client=client_for(target), callbacks=callbacks)
    sender.add([delivery()])
    await drain(sender)
    await callbacks.aclose()
    assert on_request == [["sending"]]
    # The save that takes it out of the outbox: the wait is already on disk.
    assert saved[-1] == ["waiting"]


# The endpoint


@pytest.mark.anyio
@pytest.mark.parametrize("sent", [b"", b'{"status": "succeeded"}', b"  \n"])
async def test_a_callback_in_time_is_taken_once(data_dir: Path, sent: bytes) -> None:
    reported: list[mail.Event] = []
    poller = poller_for(data_dir, answering(), Target())
    poller.callbacks = poller.service.callbacks = callbacks_in(
        data_dir, timeout=30.0, report=reported.append
    )
    await answered(poller.callbacks)
    async with asgi(poller) as client:
        assert (await client.post(f"/callbacks/{token(data_dir)}", content=sent)).status_code == 204
        assert (await client.post(f"/callbacks/{token(data_dir)}")).status_code == 404
    # Past its timeout now, and nothing is reported.
    with loop_moved_on(31.0):
        await asyncio.sleep(0.01)
    assert reported == []
    assert poller.callbacks.missed == 0
    assert poller.callbacks.records == []
    await poller.aclose()


@pytest.mark.anyio
async def test_an_unknown_token_is_404_whatever_the_body(data_dir: Path) -> None:
    poller = poller_for(data_dir, answering(), Target())
    await answered(poller.callbacks)
    async with asgi(poller) as client:
        for path in (
            f"/callbacks/{token(data_dir, OTHER)}",
            "/callbacks/cb_guess",
            "/callbacks/%C3%A9",
        ):
            assert (await client.post(path, content=b"not json")).status_code == 404
    await poller.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "sent",
    [
        b"not json",
        b"[]",
        b'{"status": "maybe"}',
        b'{"reason": "no status"}',
        b'{"status": "failed", "reason": 5}',
        b'{"status": "succeeded", "pad": "' + b"x" * 17_000 + b'"}',
    ],
)
async def test_an_unreadable_body_is_422_and_leaves_the_token_usable(
    data_dir: Path, sent: bytes
) -> None:
    poller = poller_for(data_dir, answering(), Target())
    await answered(poller.callbacks)
    async with asgi(poller) as client:
        assert (await client.post(f"/callbacks/{token(data_dir)}", content=sent)).status_code == 422
        assert (await client.post(f"/callbacks/{token(data_dir)}")).status_code == 204
    await poller.aclose()


@pytest.mark.anyio
async def test_a_failed_callback_is_emailed_with_its_reason_and_the_reason_is_not_logged(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    reported: list[mail.Event] = []
    poller = poller_for(data_dir, answering(), Target())
    poller.callbacks.report = reported.append
    await answered(poller.callbacks)
    async with asgi(poller) as client:
        sent = json.dumps({"status": "failed", "reason": REASON}).encode()
        assert (await client.post(f"/callbacks/{token(data_dir)}", content=sent)).status_code == 204
    await poller.aclose()
    (event,) = reported
    assert event.title == "trigger Tornado warning's automation failed"
    assert event.detail.endswith(f'It said: "{REASON}"')
    assert "called back late" not in event.detail
    assert "Callback for delivery dlv_invented0000000000000" in caplog.text
    assert REASON not in caplog.text
    assert "owner@example.com" not in caplog.text


# The timeout


@pytest.mark.anyio
async def test_a_missed_callback_is_emailed_counted_and_then_taken_late(data_dir: Path) -> None:
    reported: list[mail.Event] = []
    poller = poller_for(data_dir, answering(), Target())
    poller.callbacks = poller.service.callbacks = callbacks = callbacks_in(
        data_dir, timeout=0.05, report=reported.append
    )
    await answered(callbacks, DLV)
    await answered(callbacks, OTHER)
    await settle(lambda: callbacks.missed == 2)
    assert [e.title for e in reported] == ["no callback for trigger Tornado warning"] * 2
    # Saved in the background, after the timer. Waited for before the file is read: on
    # Windows a save cannot replace a file the test has open, as polling it did.
    await callbacks.flush()
    assert states(data_dir) == ["missed", "missed"]
    async with asgi(poller) as client:
        assert (await client.get("/health")).json()["missed_callbacks"] == 2
        assert (await client.post(f"/callbacks/{token(data_dir, DLV)}")).status_code == 204
        failed = json.dumps({"status": "failed", "reason": REASON}).encode()
        posted = await client.post(f"/callbacks/{token(data_dir, OTHER)}", content=failed)
        assert posted.status_code == 204
    await poller.aclose()
    late, failed_late = reported[2:]
    assert late.title == "trigger Tornado warning's automation ran after all"
    assert "called back late to say it failed" in failed_late.detail
    assert callbacks.records == []


@pytest.mark.anyio
async def test_a_late_callback_counts_for_a_day_and_no_longer(data_dir: Path) -> None:
    # Counted on the monotonic clock, which NTP putting the wall clock right cannot move.
    mono = [0.0]
    poller = poller_for(data_dir, answering(), Target())
    poller.callbacks = poller.service.callbacks = callbacks = callbacks_in(
        data_dir, timeout=0.05, monotonic=lambda: mono[0]
    )
    await answered(callbacks)
    await settle(lambda: callbacks.missed == 1)
    mono[0] = 23 * 3600.0
    assert callbacks.known(token(data_dir))
    mono[0] = 24 * 3600.0 + 60
    async with asgi(poller) as client:
        assert (await client.post(f"/callbacks/{token(data_dir)}")).status_code == 404
    await poller.aclose()


@pytest.mark.anyio
async def test_the_timeout_counts_from_when_the_answered_try_was_sent(data_dir: Path) -> None:
    # A slow answer: most of the timeout went by before it came.
    mono = [0.0]
    callbacks = callbacks_in(data_dir, timeout=1.0, monotonic=lambda: mono[0])
    await callbacks.sending(DLV, ABOUT, NOW)
    mono[0] = 0.95
    await callbacks.answered(DLV)
    await asyncio.sleep(0.4)
    assert callbacks.missed == 1
    await callbacks.aclose()


# The sender


@pytest.mark.anyio
@pytest.mark.parametrize("said", ["succeeded", "failed"])
async def test_a_callback_between_tries_stops_them(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture, said: Any
) -> None:
    caplog.set_level(logging.INFO)
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, report=reported.append)
    target.answer(503)

    async def meanwhile(seconds: float) -> None:
        assert await callbacks.receive(token(data_dir), said, None)

    sender = Sender(
        expecting(data_dir),
        save=nothing,
        client=client_for(target),
        sleep=meanwhile,
        callbacks=callbacks,
    )
    sender.add([delivery()])
    await drain(sender)
    await callbacks.aclose()
    assert len(target.requests) == 1
    assert sender.failed == 0
    # Kept until the poller saves an outbox without its delivery.
    assert [r.state for r in callbacks.records] == ["confirmed"]
    assert [e.title for e in reported] == (
        [] if said == "succeeded" else ["trigger Tornado warning's automation failed"]
    )
    assert "called back, so it is not sent again" in caplog.text


@pytest.mark.anyio
async def test_a_callback_during_the_save_before_a_retry_stops_it(
    data_dir: Path, target: Target
) -> None:
    callbacks = callbacks_in(data_dir)
    target.answer(503)
    saves = 0

    async def save() -> None:
        # The second save is the one before the second try.
        nonlocal saves
        saves += 1
        if saves == 2:
            assert await callbacks.receive(token(data_dir), "succeeded", None)

    sender = Sender(
        expecting(data_dir),
        save=save,
        client=client_for(target),
        sleep=Sleeps(),
        callbacks=callbacks,
    )
    sender.add([delivery()])
    await drain(sender)
    await callbacks.aclose()
    assert saves >= 2
    assert len(target.requests) == 1
    # Kept until the poller saves an outbox without its delivery.
    assert [r.state for r in callbacks.records] == ["confirmed"]


@pytest.mark.anyio
async def test_a_failed_delivery_is_emailed_and_its_callback_still_taken_late(
    data_dir: Path, target: Target
) -> None:
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, report=reported.append)
    for _ in range(3):
        target.refuse()
    sender = Sender(
        expecting(data_dir),
        save=nothing,
        client=client_for(target),
        sleep=Sleeps(),
        callbacks=callbacks,
    )
    sender.add([delivery()])
    await drain(sender)
    (failed,) = reported
    assert failed.title == "a delivery for trigger Tornado warning failed"
    assert "The delivery failed (ConnectError)" in failed.detail
    assert states(data_dir) == ["failed"]
    assert await callbacks.receive(token(data_dir), "succeeded", None)
    assert reported[-1].title == "trigger Tornado warning's automation ran after all"
    await callbacks.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("item", "name", "risk"),
    [
        (read_outlook(cake("ENH")), "SPC categorical outlook 2026-12-06", "ENH"),
        (read_probability(chances(10), hatched()), "SPC tornado outlook 2026-12-06", "10%, CIG1"),
    ],
    ids=["categorical", "tornado"],
)
async def test_an_email_names_an_outlook_without_its_risk(
    data_dir: Path, target: Target, item: OutlookItem, name: str, risk: str
) -> None:
    # An email reports stormhook's own failures and never the weather; the history does.
    old = 'source = "nws.alerts"\nevents = ["Tornado Warning"]'
    new = (
        'source = "spc.outlook"\nproduct = "categorical"\nday = "tomorrow"\nat_least = "ENH"\n'
        "expect_callback = true"
    )
    settings = settings_with(data_dir, CALLBACKS, replace=(old, new))
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, report=reported.append)
    history = History(data_dir)
    for _ in range(3):
        target.refuse()
    sender = Sender(
        settings,
        save=nothing,
        client=client_for(target),
        sleep=Sleeps(),
        callbacks=callbacks,
        history=history,
    )
    sender.add([delivery(item, transition="ended", end_reason="expired")])
    await drain(sender)
    assert await callbacks.receive(token(data_dir), "succeeded", None)
    await callbacks.aclose()
    await history.aclose()
    assert [e.title for e in reported] == [
        "a delivery for trigger Tornado warning failed",
        "trigger Tornado warning's automation ran after all",
    ]
    for event in reported:
        assert f"reported ended for {name} to target" in event.detail
        assert risk not in event.detail
    assert [e.about for e in history.entries] == [f"{name} ({risk})"]


@pytest.mark.anyio
async def test_a_failed_delivery_for_a_trigger_that_expects_none_is_not_emailed(
    tmp_path: Path, target: Target
) -> None:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG_TOML, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    reported: list[mail.Event] = []
    callbacks = callbacks_in(tmp_path, report=reported.append)
    for _ in range(3):
        target.refuse()
    sender = Sender(
        config.load(tmp_path),
        save=nothing,
        client=client_for(target),
        sleep=Sleeps(),
        callbacks=callbacks,
    )
    sender.add([delivery()])
    await drain(sender)
    await callbacks.aclose()
    assert sender.failed == 1
    assert reported == []
    assert callbacks.records == []


@pytest.mark.anyio
async def test_a_callback_trigger_whose_target_has_no_url_is_emailed(
    data_dir: Path, target: Target
) -> None:
    (data_dir / config.SECRETS_FILE).write_text(
        SECRETS_TOML.replace(f'[targets.ha-tornado]\nurl = "{TARGET_URL}"\n', ""),
        encoding="utf-8",
    )
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, report=reported.append)
    sender = Sender(
        expecting(data_dir), save=nothing, client=client_for(target), callbacks=callbacks
    )
    sender.add([delivery()])
    await drain(sender)
    await callbacks.aclose()
    assert target.requests == []
    (failed,) = reported
    assert "The delivery failed (the target has no URL)" in failed.detail
    # By its name: the pages show no target's id.
    assert "to target Home Assistant: tornado." in failed.detail


@pytest.mark.anyio
async def test_a_bug_while_sending_to_a_callback_trigger_is_emailed(
    data_dir: Path, target: Target, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> dict[str, Any]:
        raise TypeError("a bug")

    monkeypatch.setattr("stormhook.delivery.body", broken)
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, report=reported.append)
    sender = Sender(
        expecting(data_dir), save=nothing, client=client_for(target), callbacks=callbacks
    )
    sender.add([delivery()])
    await drain(sender)
    await callbacks.aclose()
    (failed,) = reported
    assert "The delivery failed (an error in stormhook (TypeError))" in failed.detail


@pytest.mark.anyio
async def test_a_trigger_no_longer_expecting_a_callback_after_a_restart_forgets_it(
    data_dir: Path, target: Target
) -> None:
    # Tried before a restart, under a trigger that expected a callback; it no longer does.
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, timeout=0.05, report=reported.append)
    await callbacks.sending(DLV, ABOUT, NOW)
    callbacks.start([DLV])
    sender = Sender(
        settings_with(data_dir, CALLBACKS),
        save=nothing,
        client=client_for(target),
        callbacks=callbacks,
    )
    sender.add([delivery(in_flight=True, attempts=1)])
    await drain(sender)
    await asyncio.sleep(0.2)
    await callbacks.aclose()
    assert target.bodies[0]["delivery"]["callback"] is None
    assert callbacks.records == []
    assert reported == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        ('source = "nws.alerts"', 'source = "nws.alerts"\nenabled = false'),
        ('target = "ha-tornado"', 'target = "ha-other"'),
    ],
    ids=["disabled", "retargeted"],
)
async def test_the_end_a_trigger_sends_when_it_stops_reporting_there_expects_no_callback(
    data_dir: Path, target: Target, change: tuple[str, str]
) -> None:
    text = CONFIG_TOML.replace(*EXPECT).replace(*change)
    (data_dir / config.CONFIG_FILE).write_text(text + CALLBACKS, encoding="utf-8")
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, timeout=0.05, report=reported.append)
    sender = Sender(
        config.load(data_dir), save=nothing, client=client_for(target), callbacks=callbacks
    )
    sender.add([delivery(transition="ended", end_reason="trigger_changed")])
    await drain(sender)
    await asyncio.sleep(0.2)
    await callbacks.aclose()
    (sent,) = target.bodies
    assert sent["delivery"]["callback"] is None
    assert callbacks.records == []
    assert reported == []


@pytest.mark.anyio
async def test_a_dropped_delivery_forgets_its_callback(data_dir: Path, target: Target) -> None:
    # Tried before a restart, then dropped as obsolete: its record goes with it.
    callbacks = callbacks_in(data_dir)
    await callbacks.sending(DLV, ABOUT, NOW)
    settings = settings_with(
        data_dir,
        CALLBACKS,
        replace=('source = "nws.alerts"', 'source = "nws.alerts"\nenabled = false'),
    )
    sender = Sender(settings, save=nothing, client=client_for(target), callbacks=callbacks)
    sender.add([delivery(in_flight=True, attempts=1)])
    await drain(sender)
    await callbacks.aclose()
    assert target.requests == []
    assert callbacks.records == []
    assert states(data_dir) == []


# Restarts


@pytest.mark.anyio
async def test_a_callback_due_before_a_restart_is_still_taken(data_dir: Path) -> None:
    before = callbacks_in(data_dir)
    await answered(before)
    await before.aclose()
    after = callbacks_in(data_dir)
    after.start([])
    assert await after.receive(token(data_dir), "succeeded", None)
    await after.aclose()
    assert states(data_dir) == []


@pytest.mark.anyio
async def test_a_timeout_that_passed_while_stopped_is_emailed_at_start(data_dir: Path) -> None:
    before = callbacks_in(data_dir)
    await answered(before)
    await before.aclose()
    reported: list[mail.Event] = []
    after = callbacks_in(
        data_dir, report=reported.append, clock=lambda: NOW + timedelta(minutes=10)
    )
    after.start([])
    await settle(lambda: after.missed == 1)
    assert [e.title for e in reported] == ["no callback for trigger Tornado warning"]
    await after.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(("pending", "state"), [(True, "sending"), (False, "waiting")])
async def test_a_try_under_way_at_a_restart_waits_for_its_resend_if_there_is_one(
    data_dir: Path, pending: bool, state: str
) -> None:
    before = callbacks_in(data_dir)
    await before.sending(DLV, ABOUT, NOW)
    await before.aclose()
    after = callbacks_in(data_dir)
    after.start([DLV] if pending else [])
    (record,) = after.records
    assert record.state == state
    await after.aclose()


@pytest.mark.anyio
async def test_a_callback_taken_before_a_restart_still_stops_the_resend(
    data_dir: Path, target: Target
) -> None:
    # Called back between tries, then stopped before the outbox let the delivery go.
    before = callbacks_in(data_dir)
    await before.sending(DLV, ABOUT, NOW)
    assert await before.receive(token(data_dir), "succeeded", None)
    await before.aclose()
    after = callbacks_in(data_dir)
    after.start([DLV])
    assert [r.state for r in after.records] == ["confirmed"]
    sender = Sender(expecting(data_dir), save=nothing, client=client_for(target), callbacks=after)
    sender.add([delivery(in_flight=True, attempts=1)])
    await drain(sender)
    await after.aclose()
    assert target.requests == []
    # Kept until the poller saves an outbox without its delivery.
    assert [r.state for r in after.records] == ["confirmed"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("state", "pending", "hours", "left", "emailed"),
    [
        # Confirmed, and the outbox has let it go since: nothing left to do.
        ("confirmed", False, 0, [], []),
        # Confirmed, and the outbox still holds it, however long stormhook was down:
        # kept, so the sender does not send it again.
        ("confirmed", True, 25, ["confirmed"], []),
        # To be sent again, which renews the record: kept until then as tries under
        # way, whatever state a stop between its save and the outbox's left it in.
        ("sending", True, 25, ["sending"], []),
        ("waiting", True, 1, ["sending"], []),
        ("failed", True, 25, ["sending"], []),
        # Missed while down, too long ago to take late: still emailed once.
        ("waiting", False, 25, [], ["no callback for trigger Tornado warning"]),
        # Already emailed as missed, and the late window is over.
        ("missed", False, 25, [], []),
    ],
)
async def test_a_restart_keeps_what_the_outbox_needs_and_drops_what_is_done_with(
    data_dir: Path, state: str, pending: bool, hours: int, left: list[str], emailed: list[str]
) -> None:
    # Only a missed one is to pass its timeout before this run stops, however slow it is.
    before = callbacks_in(data_dir, timeout=0.05 if state == "missed" else 30.0)
    await before.sending(DLV, ABOUT, NOW)
    if state == "confirmed":
        assert await before.receive(token(data_dir), "succeeded", None)
    elif state == "failed":
        await before.gave_up(DLV, ABOUT, "The request failed (ConnectError)")
    elif state in {"waiting", "missed"}:
        await before.answered(DLV)
        if state == "missed":
            await settle(lambda: before.missed == 1)
    await before.aclose()
    assert states(data_dir) == [state]
    reported: list[mail.Event] = []
    after = callbacks_in(
        data_dir, report=reported.append, clock=lambda: NOW + timedelta(hours=hours)
    )
    after.start([DLV] if pending else [])
    # Long enough for a timer that start() made due at once to fire.
    await asyncio.sleep(0.05)
    await after.aclose()
    assert [r.state for r in after.records] == left
    assert states(data_dir) == left
    assert [e.title for e in reported] == emailed


@pytest.mark.anyio
async def test_a_callback_after_a_restart_stops_the_resend_whatever_was_saved(
    data_dir: Path, target: Target
) -> None:
    # Answered and saved as waiting, then stopped before the outbox let it go.
    before = callbacks_in(data_dir)
    await answered(before)
    await before.aclose()
    after = callbacks_in(data_dir)
    after.start([DLV])
    assert await after.receive(token(data_dir), "succeeded", None)
    sender = Sender(expecting(data_dir), save=nothing, client=client_for(target), callbacks=after)
    sender.add([delivery(in_flight=True, attempts=1)])
    await drain(sender)
    await after.aclose()
    assert target.requests == []
    # Kept until the poller saves an outbox without its delivery.
    assert [r.state for r in after.records] == ["confirmed"]


@pytest.mark.anyio
async def test_a_try_whose_outbox_was_lost_is_not_said_to_have_been_answered(
    data_dir: Path,
) -> None:
    # Under way at a stop, and the outbox gone at the start: a changed location, say.
    before = callbacks_in(data_dir)
    await before.sending(DLV, ABOUT, NOW)
    await before.aclose()
    reported: list[mail.Event] = []
    after = callbacks_in(
        data_dir, report=reported.append, clock=lambda: NOW + timedelta(minutes=10)
    )
    after.start([])
    await settle(lambda: after.missed == 1)
    await after.aclose()
    (event,) = reported
    assert "it is not known whether the receiver answered" in event.detail
    assert "The receiver answered" not in event.detail


@pytest.mark.anyio
async def test_a_missed_callback_is_forgotten_once_its_late_window_ends(data_dir: Path) -> None:
    mono = [0.0]
    callbacks = callbacks_in(data_dir, timeout=30.0, monotonic=lambda: mono[0])
    await answered(callbacks)
    # A day past the timeout by the monotonic clock when the miss is noticed: nothing
    # more to take.
    mono[0] = 24 * 3600.0 + 31
    with loop_moved_on(31.0):
        await settle(lambda: callbacks.missed == 1 and callbacks.records == [])
    await callbacks.aclose()
    assert states(data_dir) == []


@pytest.mark.anyio
async def test_a_failure_before_any_try_after_a_restart_still_closes_its_late_window(
    data_dir: Path,
) -> None:
    # Kept for the outbox at a restart a day later, then failed before it was tried.
    before = callbacks_in(data_dir)
    await before.sending(DLV, ABOUT, NOW)
    await before.aclose()
    after = callbacks_in(data_dir, clock=lambda: NOW + timedelta(hours=25))
    after.start([DLV])
    await after.gave_up(DLV, ABOUT, "the target has no URL")
    await settle(lambda: after.records == [])
    assert not after.known(token(data_dir))
    await after.aclose()


@pytest.mark.anyio
async def test_a_restart_times_the_waits_by_the_clock_the_poller_trusts(data_dir: Path) -> None:
    # Due ten minutes ago by the true time. The system clock is two days behind, as a
    # Pi's can be before NTP syncs; the API's Date header has the true time.
    write_records(data_dir, NOW - timedelta(minutes=10))
    date = email.utils.format_datetime(NOW, usegmt=True)
    poller = poller_for(
        data_dir,
        lambda request: httpx2.Response(200, json=collection(), headers={"Date": date}),
        Target(),
        now=NOW - timedelta(days=2),
    )
    await asyncio.sleep(0.05)
    # Nothing is timed before the first good poll.
    assert poller.callbacks.missed == 0
    await poller.poll_once()
    await settle(lambda: poller.callbacks.missed == 1)
    await poller.aclose()


@pytest.mark.anyio
async def test_a_deadline_is_stamped_by_the_clock_the_poller_trusts(
    data_dir: Path, target: Target
) -> None:
    # The system clock is two days behind; the API's Date header has the true time. A
    # fixed monotonic clock keeps the API's time exact, to the second.
    date = email.utils.format_datetime(NOW, usegmt=True)
    body = collection(feature([TOR]))
    poller = poller_for(
        data_dir,
        lambda request: httpx2.Response(200, json=body, headers={"Date": date}),
        target,
        now=NOW - timedelta(days=2),
        monotonic=lambda: 0.0,
    )
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    (sent,) = target.bodies
    due = NOW + timedelta(seconds=30)
    assert sent["delivery"]["callback"]["expires_at"] == due.strftime("%Y-%m-%dT%H:%M:%SZ")
    (record,) = poller.callbacks.records
    assert record.expires_at == due


@pytest.mark.anyio
async def test_a_confirmation_is_on_disk_until_the_outbox_has_let_its_delivery_go(
    data_dir: Path,
) -> None:
    poller = poller_for(data_dir, answering(), Target())
    held = delivery(in_flight=True, attempts=1)
    poller.sender._pending.append(held)
    await poller.callbacks.sending(held.id, ABOUT, NOW)
    assert await poller.callbacks.receive(token(data_dir), "succeeded", None)
    seen: list[list[str] | None] = []
    write = poller._write

    def look(text: str) -> None:
        seen.append(states(data_dir))
        write(text)

    poller._write = look  # type: ignore[method-assign]
    assert await poller.sender._confirmed(held)
    await poller.aclose()
    # Were the confirmation gone first, a restart in between would send it again.
    assert seen == [["confirmed"]]
    assert states(data_dir) == []


@pytest.mark.anyio
@pytest.mark.parametrize("ended", ["answered", "gave up"])
async def test_a_try_that_ends_after_its_callback_keeps_the_confirmation(
    data_dir: Path, ended: str
) -> None:
    # Called back while the try was under way; the try then ended either way.
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, report=reported.append)
    await callbacks.sending(DLV, ABOUT, NOW)
    assert await callbacks.receive(token(data_dir), "succeeded", None)
    if ended == "answered":
        await callbacks.answered(DLV)
    else:
        await callbacks.gave_up(DLV, ABOUT, "The receiver answered 503")
    await callbacks.aclose()
    assert states(data_dir) == ["confirmed"]
    assert reported == []


@pytest.mark.anyio
async def test_a_confirmation_outlives_an_outbox_save_that_failed(data_dir: Path) -> None:
    poller = poller_for(data_dir, answering(), Target())
    await poller.callbacks.sending(DLV, ABOUT, NOW)
    assert await poller.callbacks.receive(token(data_dir), "succeeded", None)

    def full(text: str) -> None:
        raise OSError("no space left on device")

    poller._write = full  # type: ignore[method-assign]
    await poller._save()
    await poller.aclose()
    assert [r.state for r in poller.callbacks.records] == ["confirmed"]


@pytest.mark.anyio
@pytest.mark.parametrize(("pending", "left"), [(True, ["confirmed"]), (False, [])])
async def test_a_callback_before_the_restart_is_checked_against_the_outbox_confirms(
    data_dir: Path, pending: bool, left: list[str]
) -> None:
    # Taken before the first good poll, when it is not yet known whether the outbox
    # will send the delivery again.
    before = callbacks_in(data_dir)
    await answered(before)
    await before.aclose()
    after = callbacks_in(data_dir)
    assert await after.receive(token(data_dir), "succeeded", None)
    assert [r.state for r in after.records] == ["confirmed"]
    after.start([DLV] if pending else [])
    await after.aclose()
    assert [r.state for r in after.records] == left


@pytest.mark.anyio
async def test_a_dropped_record_is_off_disk_before_the_outbox_lets_its_delivery_go(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    poller = poller_for(data_dir, answering(), Target())
    await poller.callbacks.sending(DLV, ABOUT, NOW)

    def slow(path: Path, text: str, *, private: bool) -> None:
        time.sleep(0.2)
        write_atomic(path, text, private=private)

    monkeypatch.setattr("stormhook.callbacks.write_atomic", slow)
    poller.callbacks.dropped([DLV])
    await poller._save()
    # Were the outbox on disk first, a restart would take the record for an answer.
    assert states(data_dir) == []
    await poller.aclose()


@pytest.mark.anyio
async def test_an_unreadable_callbacks_file_starts_empty_and_says_so(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (data_dir / CALLBACKS_FILE).write_text("{not json", encoding="utf-8")
    callbacks = callbacks_in(data_dir)
    assert callbacks.records == []
    assert "callbacks.json is not valid (JSONDecodeError)" in caplog.text
    await callbacks.aclose()


@pytest.mark.anyio
async def test_a_time_without_a_zone_makes_the_callbacks_file_invalid(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    write_records(data_dir, (NOW + timedelta(hours=1)).replace(tzinfo=None))
    callbacks = callbacks_in(data_dir)
    assert callbacks.records == []
    assert "callbacks.json is not valid (ValidationError)" in caplog.text
    await callbacks.aclose()


@pytest.mark.anyio
async def test_a_fault_timing_the_old_callbacks_does_not_hold_deliveries_back(
    data_dir: Path, target: Target, caplog: pytest.LogCaptureFixture
) -> None:
    poller = poller_for(data_dir, answering(collection(feature([TOR]))), target)

    def broken(pending: object, *, source: str = "") -> None:
        raise RuntimeError("a bug")

    poller.callbacks.start = broken  # type: ignore[method-assign]
    await poller.poll_once()
    await drain(poller.sender)
    await poller.aclose()
    assert len(target.bodies) == 1
    assert "Could not time the callbacks due from before the restart (RuntimeError)" in (
        caplog.text
    )


@pytest.mark.anyio
async def test_a_failing_save_is_said_once_and_the_callback_still_counts(
    data_dir: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full(path: Path, text: str, *, private: bool) -> None:
        raise OSError(f"no space left writing {path}")

    load_key(data_dir)
    monkeypatch.setattr("stormhook.callbacks.write_atomic", full)
    callbacks = callbacks_in(data_dir)
    await answered(callbacks, DLV)
    await answered(callbacks, OTHER)
    messages = [r.getMessage() for r in caplog.records if "callbacks.json" in r.getMessage()]
    assert messages == [
        "Could not save callbacks.json (OSError); callbacks due are kept in memory only"
    ]
    assert await callbacks.receive(token(data_dir), "succeeded", None)
    await callbacks.aclose()


def test_the_poller_tells_callback_times_by_the_clock_it_trusts(data_dir: Path) -> None:
    poller = poller_for(data_dir, answering(), Target())
    assert poller.callbacks.event_clock == poller.trusted_now


# Written by stormhook as it was before callback records named their source, at commit
# 6337e45, from the invented values here: an alert saved for delivery, and its callback
# record written just before the first try, as a stop at that moment leaves them.
SAVED = Path(__file__).parent / "saved" / "before-sources"


@pytest.mark.anyio
async def test_files_saved_before_sources_were_named_still_load(
    data_dir: Path, target: Target
) -> None:
    for saved in SAVED.iterdir():
        (data_dir / saved.name).write_bytes(saved.read_bytes())
    poller = poller_for(data_dir, answering(collection(feature([TOR]))), target)
    assert [(d.id, d.transition) for d in poller.sender.pending] == [(DLV, "started")]
    assert [(r.delivery, r.source) for r in poller.callbacks.records] == [(DLV, "nws.alerts")]
    await poller.poll_once()
    await drain(poller.sender)
    await poller.callbacks.flush()
    await poller.aclose()
    # The saved delivery goes once, under its own id, and nothing starts the alert again.
    assert [(b["transition"], b["delivery"]["id"]) for b in target.bodies] == [("started", DLV)]
    assert target.bodies[0]["delivery"]["callback"]["url"].endswith(token(data_dir, DLV))
    assert states(data_dir) == ["waiting"]


# More than one source


# A second source's outbox; any name serves.
SECOND = "nws.forecast"


@pytest.mark.anyio
async def test_an_end_for_a_trigger_now_reading_another_source_expects_no_callback(
    data_dir: Path, target: Target
) -> None:
    # The forecast trigger that took the tornado trigger's id expects callbacks itself.
    old, new = TO_FORECAST
    settings = settings_with(data_dir, CALLBACKS, replace=(old, new + "\nexpect_callback = true"))
    callbacks = callbacks_in(data_dir)
    sender = Sender(settings, save=nothing, client=client_for(target), callbacks=callbacks)
    sender.add([delivery(transition="ended", end_reason="trigger_changed")])
    await drain(sender)
    await callbacks.aclose()
    await sender.aclose()
    assert [b["delivery"]["callback"] for b in target.bodies] == [None]
    assert callbacks.records == []


@pytest.mark.anyio
async def test_each_source_lets_go_of_its_own_confirmations_only(data_dir: Path) -> None:
    callbacks = callbacks_in(data_dir)
    await callbacks.sending(DLV, ABOUT, NOW)
    await callbacks.sending(OTHER, ABOUT, NOW, source=SECOND)
    for delivery_id in (DLV, OTHER):
        assert await callbacks.receive(token(data_dir, delivery_id), "succeeded", None)
    # The second source's outbox saved without its delivery: the alerts' still needs one.
    callbacks.settled([], source=SECOND)
    assert (callbacks.confirmed(DLV), callbacks.confirmed(OTHER)) == (True, False)
    callbacks.settled([DLV])
    assert callbacks.confirmed(DLV)
    callbacks.settled([])
    assert callbacks.records == []
    await callbacks.aclose()


@pytest.mark.anyio
async def test_a_restart_times_each_sources_callbacks_at_its_own_first_poll(
    data_dir: Path,
) -> None:
    # Both answered before the restart, and their timeouts passed while it was down.
    write_records(data_dir, NOW - timedelta(minutes=5), ids=(DLV, OTHER))
    path = data_dir / CALLBACKS_FILE
    saved = json.loads(path.read_text(encoding="utf-8"))
    saved["records"][1]["source"] = SECOND
    path.write_text(json.dumps(saved), encoding="utf-8")
    reported: list[mail.Event] = []
    callbacks = callbacks_in(data_dir, report=reported.append)
    assert {r.delivery: r.source for r in callbacks.records} == {
        DLV: "nws.alerts",
        OTHER: SECOND,
    }
    callbacks.start([])
    await settle(lambda: len(reported) == 1)
    await asyncio.sleep(0.05)
    # Only the alerts' miss: the second source's record waits for its own first poll,
    # and until then a callback for it may still stop a try it has queued.
    assert len(reported) == 1
    assert await callbacks.receive(token(data_dir, OTHER), "succeeded", None)
    assert callbacks.confirmed(OTHER)
    # Its outbox still held the delivery, so the confirmation holds through its start.
    callbacks.start([OTHER], source=SECOND)
    assert callbacks.confirmed(OTHER)
    await callbacks.aclose()


@pytest.mark.anyio
async def test_records_kept_for_a_source_with_no_poller_are_timed_at_the_first_poll(
    data_dir: Path, target: Target
) -> None:
    sending, confirmed = "dlv_invented2222222222222", "dlv_invented3333333333333"
    old = "dlv_invented4444444444444"
    write_records(data_dir, NOW - timedelta(minutes=5), ids=(DLV, OTHER, sending, confirmed, old))
    path = data_dir / CALLBACKS_FILE
    saved = json.loads(path.read_text(encoding="utf-8"))
    for record in saved["records"][1:]:
        record["source"] = SECOND
    saved["records"][2]["state"] = "sending"
    saved["records"][3]["state"] = "confirmed"
    # Being sent too, but its late window ended an hour ago.
    saved["records"][4]["state"] = "sending"
    saved["records"][4]["expires_at"] = (NOW - timedelta(hours=25)).isoformat()
    path.write_text(json.dumps(saved), encoding="utf-8")
    poller = poller_for(data_dir, answering(collection()), target)
    await poller.poll_once()
    # Nothing polls the second source, so its miss is reported now too.
    await settle(lambda: poller.callbacks.missed == 2)
    # A callback for it is late: taken, and the record let go, not kept confirmed.
    assert await poller.callbacks.receive(token(data_dir, OTHER), "succeeded", None)
    # What its outbox may still send is left for its poller: a callback for the one
    # being sent confirms it, and the confirmed one stays.
    assert await poller.callbacks.receive(token(data_dir, sending), "succeeded", None)
    # One whose late window has ended no longer takes a callback, though it stays.
    assert not poller.callbacks.known(token(data_dir, old))
    assert {r.delivery: r.state for r in poller.callbacks.records} == {
        DLV: "missed",
        sending: "confirmed",
        confirmed: "confirmed",
        old: "sending",
    }
    await poller.aclose()


@pytest.mark.anyio
async def test_a_record_names_the_source_whose_outbox_holds_it(data_dir: Path) -> None:
    callbacks = callbacks_in(data_dir)
    await callbacks.sending(OTHER, ABOUT, NOW, source=SECOND)
    await callbacks.aclose()
    (record,) = json.loads((data_dir / CALLBACKS_FILE).read_text(encoding="utf-8"))["records"]
    assert record["source"] == SECOND
    assert [r.source for r in callbacks_in(data_dir).records] == [SECOND]


# The access log


def test_main_keeps_tokens_out_of_the_access_log_it_sets_up(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    access = logging.getLogger("uvicorn.access")
    for f in [f for f in access.filters if isinstance(f, _RedactTokens)]:
        access.removeFilter(f)
    seen: list[bool] = []

    class Server:
        def __init__(self, server_config: object) -> None:
            self.should_exit = False
            self.started = True

        def run(self) -> None:
            seen.append(any(isinstance(f, _RedactTokens) for f in access.filters))

    monkeypatch.setattr("uvicorn.Server", Server)
    cli.main(["--data-dir", str(tmp_path)])
    assert seen == [True]


def test_the_access_log_never_holds_a_callback_token(data_dir: Path) -> None:
    # Through the real server: TestClient writes no access log, so it could not tell.
    key = load_key(data_dir)
    write_records(data_dir, NOW + timedelta(hours=1), (DLV, OTHER))
    poller = poller_for(data_dir, answering(), Target(), interval=3600)
    server = uvicorn.Server(uvicorn.Config(create_app(poller.service), host="127.0.0.1", port=0))
    redact_access_log()
    seen: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record)

    keep = Keep()
    loggers = [logging.getLogger(n) for n in ("", "uvicorn", "uvicorn.access", "uvicorn.error")]
    for logger in loggers:
        logger.addHandler(keep)
    used, spare = token_for(key, DLV), token_for(key, OTHER)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(500):
            if server.started:
                break
            time.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        with httpx2.Client(base_url=f"http://127.0.0.1:{port}") as client:
            assert client.post(f"/callbacks/{used}").status_code == 204
            assert client.post(f"/callbacks/{used}").status_code == 404
            assert client.post(f"/callbacks/{spare}", content=b"not json").status_code == 422
            assert client.post(f"/callbacks/{spare}/").status_code == 307
            assert client.get(f"/callbacks/{spare}").status_code == 405
            assert client.post(f"/Callbacks/{spare}").status_code == 404
        # Sent as raw bytes, so no client tidies the path: uvicorn logs it as sent and
        # routes on its unquoted form, so each of these reaches the endpoint.
        for path in (f"/callbacks%2F{spare}", f"/%63allbacks/{spare}", f"/callbacks%252F{spare}"):
            assert raw_post(port, path) in {b"422", b"404"}
        assert raw_post(port, f"/callbacks%2F{spare}") == b"422"
        # Every connection closed before the server stops, so none is left closing
        # when its event loop goes away.
        for _ in range(500):
            if not server.server_state.connections:
                break
            time.sleep(0.01)
    finally:
        server.should_exit = True
        thread.join(10)
        for logger in loggers:
            logger.removeHandler(keep)
    text = "\n".join(r.getMessage() for r in seen)
    # Not vacuous: the access lines were there, each with its token taken out.
    assert text.count("/callbacks/[redacted]") >= 9
    assert used not in text
    assert spare not in text


# Over MQTT


SUCCEEDED = b'{"status": "succeeded"}'


async def over_mqtt(data_dir: Path) -> tuple[Service, Callable[[str, bytes], Awaitable[bool]]]:
    """Return a service with a broker set, and what its publisher hands callbacks to."""
    text = CONFIG_TOML.replace(*EXPECT) + '\n[mqtt]\nhost = "192.0.2.30"\n'
    (data_dir / config.CONFIG_FILE).write_text(text, encoding="utf-8")
    service = cli.make_service(config.load(data_dir), data_dir)
    assert service is not None and service.publisher is not None
    create_app(service)
    take = service.publisher.take
    assert take is not None
    return service, take


@pytest.mark.anyio
async def test_a_callback_over_mqtt_ends_the_wait(
    data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    service, take = await over_mqtt(data_dir)
    await answered(service.callbacks)
    said = service.callbacks.payload(DLV, NOW)
    assert said is not None and said["url"] is None
    assert said["mqtt_topic"] == f"stormhook/callback/{token(data_dir)}"
    await take(token(data_dir), SUCCEEDED)
    assert service.callbacks.records == []
    assert f"Callback for delivery {DLV}" in caplog.text
    # The token is used up, however the second one comes.
    await take(token(data_dir), SUCCEEDED)
    assert "for nothing that is waited for" in caplog.text
    assert token(data_dir) not in caplog.text
    await service.aclose()


@pytest.mark.anyio
async def test_a_callback_over_mqtt_can_report_a_failure(data_dir: Path) -> None:
    service, take = await over_mqtt(data_dir)
    events: list[mail.Event] = []
    service.callbacks.report = events.append
    await answered(service.callbacks)
    await take(token(data_dir), json.dumps({"status": "failed", "reason": REASON}).encode())
    (event,) = events
    assert REASON in event.detail
    await service.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("payload", [b"done", b"[]", b'{"status": "ok"}', b" " * 20_000, b"\xff"])
async def test_an_unreadable_callback_over_mqtt_is_logged_and_leaves_the_token(
    data_dir: Path, caplog: pytest.LogCaptureFixture, payload: bytes
) -> None:
    service, take = await over_mqtt(data_dir)
    await answered(service.callbacks)
    await take(token(data_dir), payload)
    assert "could not be read" in caplog.text and token(data_dir) not in caplog.text
    assert len(service.callbacks.records) == 1
    await take(token(data_dir), SUCCEEDED)
    assert service.callbacks.records == []
    await service.aclose()


@pytest.mark.anyio
async def test_the_broker_keeps_a_callback_until_what_came_of_it_is_saved(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, take = await over_mqtt(data_dir)
    await answered(service.callbacks, DLV)
    await answered(service.callbacks, OTHER)

    def full(path: Path, text: str, *, private: bool) -> None:
        raise OSError("no space left")

    with monkeypatch.context() as patched:
        patched.setattr("stormhook.callbacks.write_atomic", full)
        # A restart now would wait for it again, and the broker's copy is what ends that.
        assert not await take(token(data_dir), SUCCEEDED)
        assert not await take(token(data_dir), SUCCEEDED)
    assert [r.delivery for r in service.callbacks.records] == [OTHER]
    assert await take(token(data_dir, OTHER), SUCCEEDED)
    # And what is for nothing, or cannot be read, has nothing to save.
    assert await take(token(data_dir), SUCCEEDED)
    assert await take(token(data_dir), b"not json")
    await service.aclose()


@pytest.mark.anyio
async def test_a_callback_counts_before_its_save_is_done(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, take = await over_mqtt(data_dir)
    await answered(service.callbacks, DLV)
    await answered(service.callbacks, OTHER)
    go = threading.Event()

    def slow(path: Path, text: str, *, private: bool) -> None:
        assert go.wait(5)
        write_atomic(path, text, private=private)

    monkeypatch.setattr("stormhook.callbacks.write_atomic", slow)
    try:
        both = [
            asyncio.create_task(cast(Any, take(token(data_dir, d), SUCCEEDED)), eager_start=True)
            for d in (DLV, OTHER)
        ]
        assert service.callbacks.records == [] and not any(t.done() for t in both)
    finally:
        go.set()
    assert await asyncio.gather(*both) == [True, True]
    await service.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("fails", [False, True])
async def test_a_repeat_over_mqtt_waits_for_the_save_of_the_callback_it_repeats(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch, fails: bool
) -> None:
    service, take = await over_mqtt(data_dir)
    await answered(service.callbacks)
    go = threading.Event()

    def slow(path: Path, text: str, *, private: bool) -> None:
        assert go.wait(5)
        if fails:
            raise OSError("no space left")
        write_atomic(path, text, private=private)

    monkeypatch.setattr("stormhook.callbacks.write_atomic", slow)
    # The first came as a POST, and is on its way to the disk.
    first = asyncio.create_task(
        cast(Any, service.callbacks.receive(token(data_dir), "succeeded", None)), eager_start=True
    )
    repeat = asyncio.create_task(cast(Any, take(token(data_dir), SUCCEEDED)), eager_start=True)
    try:
        await asyncio.sleep(0.05)
        assert not first.done() and not repeat.done()
    finally:
        go.set()
    assert await first
    # The broker's copy can go only if a restart would know the callback without it.
    assert await repeat is not fails
    await service.aclose()


@pytest.mark.anyio
async def test_the_broker_keeps_what_cannot_be_read_while_its_token_is_waited_for(
    data_dir: Path,
) -> None:
    # Clearing the topic could take a corrected message out before it is sent on.
    service, take = await over_mqtt(data_dir)
    await answered(service.callbacks)
    assert not await take(token(data_dir), b"not json")
    assert await take(token(data_dir), SUCCEEDED)
    await service.aclose()


@pytest.mark.anyio
async def test_a_save_given_up_on_still_ends_before_the_next_one_starts(
    data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    callbacks = callbacks_in(data_dir)
    await answered(callbacks, DLV)
    await answered(callbacks, OTHER)
    go = threading.Event()
    written: list[int] = []

    def slow(path: Path, text: str, *, private: bool) -> None:
        if not written:
            written.append(-1)
            assert go.wait(5)
        written.append(len(json.loads(text)["records"]))
        write_atomic(path, text, private=private)

    monkeypatch.setattr("stormhook.callbacks.write_atomic", slow)
    # As when the link to the broker is lost and what it was taking is not waited for.
    first = asyncio.create_task(
        cast(Any, callbacks.receive(token(data_dir, DLV), "succeeded", None)), eager_start=True
    )
    await asyncio.sleep(0.05)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    second = asyncio.create_task(
        cast(Any, callbacks.receive(token(data_dir, OTHER), "succeeded", None)), eager_start=True
    )
    try:
        await asyncio.sleep(0.05)
        assert written == [-1]
    finally:
        go.set()
    assert await second
    await callbacks.aclose()
    # The older picture went first, so it is not what a restart reads.
    assert written == [-1, 1, 0]
    assert json.loads((data_dir / "callbacks.json").read_text(encoding="utf-8"))["records"] == []
