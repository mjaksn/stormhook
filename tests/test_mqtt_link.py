"""The real MQTT client against a small broker on this machine, over a real socket."""

import asyncio
import contextlib
import logging
import socket
import threading
import time
from collections.abc import AsyncIterator
from typing import Any, Literal

import pytest
from pydantic import SecretStr

from stormhook import mqtt
from stormhook.config import MqttBroker, MqttLogin
from stormhook.mqtt import BrokerError, PahoLink

STATUS = "stormhook/status"
CONNECT, CONNACK, PUBLISH, PUBACK, SUBSCRIBE, SUBACK, PINGREQ, DISCONNECT = (
    1,
    2,
    3,
    4,
    8,
    9,
    12,
    14,
)


def text(value: str) -> bytes:
    data = value.encode()
    return len(data).to_bytes(2, "big") + data


def packet(kind: int, flags: int, body: bytes) -> bytes:
    assert len(body) < 128  # One length byte is all these tests need to send.
    return bytes([kind << 4 | flags, len(body)]) + body


class SmallBroker:
    """As much of MQTT 3.1.1 as one publisher needs, and ways for it to go wrong."""

    def __init__(self) -> None:
        """Accept every login and answer everything."""
        self.port = 0
        self.code = 0
        self.greets = True
        self.answers = True
        # What the login may not publish to: answered for, and dropped.
        self.denied: tuple[str, ...] = ()
        # What it may not listen to: refused, each in its own place in the answer.
        self.unheard: tuple[str, ...] = ()
        self.hangups = 0
        self.kept: dict[str, bytes] = {}
        self.connects: list[bytes] = []
        self.published: list[tuple[str, bytes, int, bool]] = []
        self.goodbyes = 0
        self._writers: list[asyncio.StreamWriter] = []
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        writers = self._writers
        self.drop()
        self._server.close()
        await self._server.wait_closed()
        for writer in writers:
            with contextlib.suppress(ConnectionError):
                await writer.wait_closed()

    def drop(self) -> None:
        """Close every connection without a word."""
        for writer in self._writers:
            writer.close()
        self._writers = []

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._writers.append(writer)
        try:
            while True:
                first = (await reader.readexactly(1))[0]
                length = shift = 0
                while True:
                    byte = (await reader.readexactly(1))[0]
                    length |= (byte & 127) << shift
                    shift += 7
                    if byte < 128:
                        break
                self._handle(first, await reader.readexactly(length), writer)
        except asyncio.IncompleteReadError, ConnectionError:
            self.hangups += 1
            writer.close()

    def _handle(self, first: int, body: bytes, writer: asyncio.StreamWriter) -> None:
        kind = first >> 4
        if first == CONNECT << 4:  # Whole: a TLS greeting's is close.
            self.connects.append(body)
            if self.greets:
                writer.write(packet(CONNACK, 0, bytes([0, self.code])))
        elif kind == PUBLISH:
            size = int.from_bytes(body[:2], "big")
            topic, rest = body[2 : 2 + size].decode(), body[2 + size :]
            qos = first >> 1 & 3
            self.published.append((topic, rest[2:], qos, bool(first & 1)))
            if self.answers:
                writer.write(packet(PUBACK, 0, rest[:2]))
            if not topic.startswith(self.denied):
                writer.write(packet(PUBLISH, 0, text(topic) + rest[2:]))
        elif kind == SUBSCRIBE:
            codes, rest = [], body[2:]
            while rest:
                size = int.from_bytes(rest[:2], "big")
                asked = rest[2 : 2 + size].decode()
                codes.append(0x80 if asked.startswith(self.unheard) else 1)
                rest = rest[3 + size :]
            writer.write(packet(SUBACK, 0, body[:2] + bytes(codes)))
            for topic, payload in self.kept.items():
                writer.write(packet(PUBLISH, 1, text(topic) + payload))
            # And one that is not kept, as stormhook's own come back to it.
            writer.write(packet(PUBLISH, 0, text("stormhook/trigger/live") + b"{}"))
        elif kind == DISCONNECT:
            self.goodbyes += 1
        elif kind != PINGREQ:
            raise ConnectionError  # Not MQTT; _serve closes the connection.


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
async def broker() -> AsyncIterator[SmallBroker]:
    small = SmallBroker()
    await small.start()
    yield small
    await small.stop()


def link_to(
    broker: SmallBroker,
    login: MqttLogin | None = None,
    security: Literal["none", "tls"] = "none",
) -> PahoLink:
    return PahoLink(
        MqttBroker(host="127.0.0.1", port=broker.port, security=security), login, STATUS
    )


async def until(condition: object, seconds: float = 5.0) -> None:
    """Wait for ``condition()`` to hold."""
    assert callable(condition)
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "waited too long"
        await asyncio.sleep(0.01)


def network_threads() -> list[str]:
    return [t.name for t in threading.enumerate() if "mqtt" in t.name]


@pytest.mark.anyio
async def test_it_signs_in_and_leaves_an_offline_for_the_broker_to_say(
    broker: SmallBroker,
) -> None:
    login = MqttLogin(username="storm-user", password=SecretStr("broker-secret"))
    link = link_to(broker, login)
    await link.open()
    await link.close()
    (connect,) = broker.connects
    # The protocol and its version; the flags for a login, a retained QoS 1 last will
    # and a clean session; and the keepalive. Then the id, the will and the login.
    assert connect == (
        text("MQTT")
        + bytes([4, 0b11101110])
        + mqtt.KEEPALIVE_SECONDS.to_bytes(2, "big")
        + text("stormhook-stormhook")
        + text(STATUS)
        + text("offline")
        + text("storm-user")
        + text("broker-secret")
    )


@pytest.mark.anyio
async def test_what_is_published_is_kept_and_arrives_before_the_goodbye(
    broker: SmallBroker,
) -> None:
    link = link_to(broker)
    await link.open()
    link.publish("stormhook/trigger/tornado", '{"state":"ON"}')
    link.publish("stormhook/trigger/gone", "")
    link.publish(STATUS, "online", keep=False)
    await link.close()
    await until(lambda: broker.goodbyes == 1)
    assert broker.published == [
        ("stormhook/trigger/tornado", b'{"state":"ON"}', 1, True),
        ("stormhook/trigger/gone", b"", 1, True),
        (STATUS, b"online", 1, False),
    ]
    await until(lambda: not network_threads())


@pytest.mark.anyio
async def test_what_is_kept_is_heard_by_the_time_what_followed_is_answered(
    broker: SmallBroker,
) -> None:
    broker.kept = {"stormhook/trigger/gone": b"{}"}
    link = link_to(broker)
    await link.open()
    await link.listen(("homeassistant/binary_sensor/stormhook/+/config", "stormhook/trigger/+"))
    await link.confirm({"stormhook/trigger/tornado": "{}"})
    # And not the live one the broker sent with it.
    assert link.heard() == {"stormhook/trigger/gone": b"{}"}
    assert link.heard() == {}
    await link.close()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("code", "said"),
    [
        (4, "refused the username or password"),
        (5, "refused the username or password"),
        (3, "refused the connection"),
    ],
)
async def test_a_refusal_says_what_was_refused(broker: SmallBroker, code: int, said: str) -> None:
    broker.code = code
    link = link_to(broker, MqttLogin(username="storm-user", password=SecretStr("broker-secret")))
    with pytest.raises(BrokerError, match=said) as e:
        await link.open()
    await link.close()
    assert "storm-user" not in str(e.value) and "broker-secret" not in str(e.value)
    await until(lambda: not network_threads())


@pytest.mark.anyio
async def test_a_broker_that_is_not_there_is_named_by_the_error_alone() -> None:
    gone = SmallBroker()
    await gone.start()
    await gone.stop()
    link = link_to(gone)
    with pytest.raises(BrokerError, match=r"could not be reached \(ConnectionRefusedError\)") as e:
        await link.open()
    await link.close()
    assert "127.0.0.1" not in str(e.value)


# The library leaves a socket whose handshake failed for the garbage collector to close.
@pytest.mark.filterwarnings("ignore:unclosed <ssl:ResourceWarning")
@pytest.mark.anyio
async def test_tls_does_not_fall_back_to_a_plain_connection(broker: SmallBroker) -> None:
    link = link_to(broker, security="tls")
    with pytest.raises(BrokerError, match="could not be reached"):
        await link.open()
    await link.close()
    await until(lambda: not network_threads())
    assert broker.connects == []


@pytest.mark.anyio
async def test_a_broker_that_never_answers_the_connection_is_given_up_on(
    broker: SmallBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mqtt, "OPEN_SECONDS", 0.2)
    broker.greets = False
    link = link_to(broker)
    with pytest.raises(BrokerError, match="did not answer in time"):
        await link.open()
    await link.close()
    await until(lambda: not network_threads())


@pytest.mark.anyio
async def test_a_dropped_connection_is_noticed(broker: SmallBroker) -> None:
    link = link_to(broker)
    await link.open()
    link.check()
    broker.drop()

    def lost() -> bool:
        try:
            link.check()
        except BrokerError:
            return True
        return False

    await until(lost)
    with pytest.raises(BrokerError, match="was lost"):
        link.publish("stormhook/status", "online")
    await link.close()
    await until(lambda: not network_threads())


@pytest.mark.anyio
async def test_a_broker_that_stops_answering_counts_as_lost_and_holds_up_no_close(
    broker: SmallBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mqtt, "CLOSE_SECONDS", 0.2)
    broker.answers = False
    link = link_to(broker)
    await link.open()
    link.publish("stormhook/status", "online")
    link.check()
    monkeypatch.setattr(mqtt, "ANSWER_SECONDS", 0.0)
    await asyncio.sleep(0.02)
    with pytest.raises(BrokerError, match="stopped answering"):
        link.check()
    started = time.monotonic()
    assert await link.close() is False
    assert time.monotonic() - started < 2


@pytest.mark.anyio
async def test_a_close_cut_short_still_hangs_up(broker: SmallBroker) -> None:
    broker.answers = False
    link = link_to(broker)
    await link.open()
    link.publish("stormhook/status", "online")
    closing = asyncio.create_task(link.close())
    await asyncio.sleep(0.02)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    # Left open, it would go on keeping the sensors online with nobody updating them.
    await until(lambda: broker.hangups == 1)
    assert broker.goodbyes == 0
    await until(lambda: not network_threads())


@pytest.mark.anyio
async def test_a_goodbye_not_answered_for_leaves_the_last_will_to_say_it(
    broker: SmallBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mqtt, "CLOSE_SECONDS", 0.1)
    broker.answers = False
    link = link_to(broker)
    await link.open()
    link.publish(STATUS, "offline")
    assert await link.close() is False
    # An orderly end would have the broker throw the will away, and go on saying online.
    await until(lambda: broker.hangups == 1)
    assert broker.goodbyes == 0


@pytest.mark.anyio
async def test_a_connection_given_up_on_is_not_made_late(
    broker: SmallBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its id is the live connection's too, which the broker would drop for it.
    release = threading.Event()
    connect = socket.create_connection

    def slowly(*args: Any, **kwargs: Any) -> socket.socket:
        release.wait(5)
        return connect(*args, **kwargs)

    monkeypatch.setattr(mqtt, "OPEN_SECONDS", 0.05)
    monkeypatch.setattr(socket, "create_connection", slowly)
    link = link_to(broker)
    with pytest.raises(BrokerError, match="did not answer in time"):
        await link.open()
    await link.close()
    release.set()
    await until(lambda: not network_threads())
    await asyncio.sleep(0.05)
    assert broker.connects == []


@pytest.mark.anyio
async def test_what_is_confirmed_came_back_from_the_broker(
    broker: SmallBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker.kept = {STATUS: b"online"}
    link = link_to(broker)
    await link.open()
    await link.listen((STATUS, "homeassistant/binary_sensor/stormhook/+/config"))
    await link.confirm({STATUS: "online", "homeassistant/x": "{}"})
    # The broker answers for what it then drops, where the login may not publish. Once
    # it has answered, only the wait for what will not come back is cut short here.
    broker.denied = ("homeassistant/",)
    confirming = asyncio.create_task(link.confirm({"homeassistant/x": "{}", STATUS: "online"}))
    await until(lambda: link._awaited == {"homeassistant/x"} and link._settled())
    monkeypatch.setattr(mqtt, "ANSWER_SECONDS", 0.0)
    with pytest.raises(BrokerError, match="may not be allowed to publish"):
        await confirming
    await link.close()


@pytest.mark.anyio
async def test_nothing_is_logged_by_the_library(
    broker: SmallBroker, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    link = link_to(broker, MqttLogin(username="storm-user", password=SecretStr("broker-secret")))
    await link.open()
    link.publish("stormhook/status", "online")
    await link.close()
    assert [r for r in caplog.records if r.name != "asyncio"] == []


@pytest.mark.anyio
async def test_a_topic_counts_as_cleared_once_that_comes_back(
    broker: SmallBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = link_to(broker)
    await link.open()
    broker.denied = ("homeassistant/",)
    link.publish("stormhook/trigger/gone", "")
    link.publish("homeassistant/gone", "")
    await until(lambda: link._settled() and link.uncleared() == {"homeassistant/gone"})
    monkeypatch.setattr(mqtt, "CLOSE_SECONDS", 0.1)
    # Answered for, so the broker is there: an orderly end, and not all of it done.
    assert await link.close() is False
    await until(lambda: broker.goodbyes == 1)


@pytest.mark.anyio
async def test_a_message_from_before_is_not_taken_for_a_topic_being_cleared(
    broker: SmallBroker,
) -> None:
    link = link_to(broker)
    await link.open()
    link._clearing.add("stormhook/trigger/gone")
    link.publish("stormhook/trigger/gone", "{}", keep=False)
    link._awaited.add("stormhook/trigger/gone")
    await until(lambda: not link._awaited)
    assert link.uncleared() == {"stormhook/trigger/gone"}
    link._clearing.clear()
    await link.close()


@pytest.mark.anyio
async def test_a_callback_is_heard_whether_or_not_the_broker_had_kept_it(
    broker: SmallBroker,
) -> None:
    token, other = "cb_" + "a" * 43, "cb_" + "B-_4" * 10 + "xyz"
    broker.kept = {f"stormhook/callback/{token}": b"{}"}
    link = link_to(broker)
    await link.open()
    await link.listen(("stormhook/trigger/+", "stormhook/callback/+"))
    # Not a token's: something else a device of the same name keeps there.
    link.publish("stormhook/callback/door", "open")
    # Its own clearing of one comes back too, and says nothing.
    link.publish(f"stormhook/callback/{token}", "")
    link.publish(f"stormhook/callback/{other}", '{"status": "succeeded"}', keep=False)
    await link.confirm({"stormhook/trigger/tornado": "{}"})
    assert link.called() == [(token, b"{}"), (other, b'{"status": "succeeded"}')]
    assert link.called() == [] and link.heard() == {} and link.uncleared() == set()
    await link.close()


@pytest.mark.anyio
async def test_a_topic_the_broker_refuses_is_said_and_costs_no_other(broker: SmallBroker) -> None:
    broker.unheard = ("stormhook/callback/",)
    link = link_to(broker)
    await link.open()
    # Asked for side by side, each has its own answer.
    refused, granted = await asyncio.gather(
        link.listen(("stormhook/callback/+",)),
        link.listen(("stormhook/trigger/+",)),
        return_exceptions=True,
    )
    assert isinstance(refused, BrokerError) and granted is None
    assert "will not let stormhook listen to its topics" in str(refused)
    link.check()
    await link.confirm({"stormhook/trigger/tornado": "{}"})
    await link.close()


@pytest.mark.anyio
async def test_a_topic_is_asked_after_by_what_comes_back(
    broker: SmallBroker, monkeypatch: pytest.MonkeyPatch
) -> None:
    link = link_to(broker)
    await link.open()
    await link.listen(("stormhook/callback/+", "stormhook/trigger/+"))
    # Beside the sensors, which are waited for in their own way.
    reached, _ = await asyncio.gather(
        link.reaches("stormhook/callback/check"), link.confirm({"stormhook/trigger/tornado": "{}"})
    )
    assert reached
    (asked,) = [p for p in broker.published if p[0] == "stormhook/callback/check"]
    # Never kept, so nothing is left there for another program to find.
    assert asked[1] and not asked[3]
    assert link.called() == []
    # A broker answers for what it drops too.
    broker.denied = ("stormhook/callback/",)
    monkeypatch.setattr(mqtt, "ANSWER_SECONDS", 0.2)
    assert not await link.reaches("stormhook/callback/check")
    # Which leaves nothing to wait for on closing.
    assert await link.close()


@pytest.mark.anyio
async def test_two_callbacks_for_one_token_are_kept_apart_and_in_order(
    broker: SmallBroker,
) -> None:
    token = "cb_" + "a" * 43
    link = link_to(broker)
    await link.open()
    await link.listen(("stormhook/trigger/+", "stormhook/callback/+"))
    waiting = asyncio.create_task(link.came())
    await asyncio.sleep(0)
    assert not waiting.done()
    link.publish(f"stormhook/callback/{token}", '{"status": "succeeded"}', keep=False)
    link.publish(f"stormhook/callback/{token}", "not json", keep=False)
    await link.confirm({"stormhook/trigger/tornado": "{}"})
    await asyncio.wait_for(waiting, 5)
    assert link.called() == [(token, b'{"status": "succeeded"}'), (token, b"not json")]
    await link.close()
