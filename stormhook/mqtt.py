"""Keeping the sensors in an MQTT broker, where Home Assistant finds them.

A :class:`Publisher` runs beside the sources. It holds one connection, publishes every
sensor when it opens and what has changed after that, and opens another when it is lost.
It only reads what the pollers hold: a broker that is down, slow or wrong delays no poll
and no delivery, and a sensor's failure stops nothing else. The one wait for it is a
source's, at a start: :meth:`stormhook.service.Service.kept_callbacks`.

An automation can call back over the same connection, on a topic that ends in the
token its delivery carried. What comes there is handed to :attr:`Publisher.take`, then
cleared: a message the broker was told to keep waits out a stormhook that is away.
Callbacks are taken as they come, and whatever becomes of the sensors: they are asked for
by themselves, and sensors that do not get through are tried again over the same connection,
so a login that may not publish them loses no callback. Nor does one that may not use the
callbacks' topic lose its sensors.

Everything is published retained, so Home Assistant has it again after its own restart.
The broker is told at the start of each connection to say ``offline`` for stormhook if
it is lost (the MQTT last will), so sensors nobody is updating turn unavailable.

The broker's address and login, and a callback's token, are never put in a log line or an
exception. Only the kind of failure is.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import socket
import ssl
import threading
import time
from collections import Counter, deque
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any, Protocol

from paho.mqtt import client as paho
from paho.mqtt.enums import CallbackAPIVersion, MQTTErrorCode, MQTTProtocolVersion
from paho.mqtt.reasoncodes import ReasonCode

from stormhook.callbacks import BODY_LIMIT, TOKEN
from stormhook.config import MqttBroker, MqttLogin
from stormhook.sensors import OFFLINE, ONLINE, Sensors

# How often the pollers are looked at for something to publish.
LOOK_SECONDS = 2.0
# How long a connection must last to count as working. Every state is also said again
# this often, well within stormhook.sensors.EXPIRE_SECONDS, and that finds out a
# connection that died without a word.
STEADY_SECONDS = 60.0
# How often it says it is online, which the broker does not keep: a Home Assistant that
# has just started shows the sensors as unavailable until the next time.
ONLINE_SECONDS = 10.0
# The wait after a failed or lost connection: doubled each time, up to the longest.
RETRY_SECONDS = 5.0
RETRY_LONGEST_SECONDS = 60.0
# How long the broker has to accept a connection, name lookup and TLS included.
OPEN_SECONDS = 20.0
# Between looks at whether the broker passes callbacks on.
RECHECK_SECONDS = 60.0
# How long it has to answer for a message before the connection counts as lost.
ANSWER_SECONDS = 30.0
# How long a goodbye may take, twice at most: once to be answered, once to disconnect.
CLOSE_SECONDS = 2.0
# Without a message for half as long again, the broker takes stormhook to be gone.
KEEPALIVE_SECONDS = 30
# How long stormhook may go without listening to the broker before a delivery that has
# another way to be called back stops naming this one. Longer than the longest wait
# between connections, so one that is only being made again changes nothing.
UNHEARD_SECONDS = 120.0

log = logging.getLogger("stormhook.mqtt")


def log_left_behind() -> None:
    """Say that sensors turned off or moved are still in the broker."""
    log.warning(
        "The old sensors could not be removed from the MQTT broker, or it did not confirm"
        " it; if their device stays in Home Assistant's MQTT integration, delete it there"
    )


def _log_cleared(gone: set[str], left: set[str]) -> None:
    """Say how much of ``gone`` was cleared, and what of it is ``left``."""
    if done := len(gone - left):
        log.info("Cleared %d MQTT message(s) of triggers that are gone", done)
    if kept := len(gone & left):
        log.warning(
            "%d MQTT message(s) of triggers that are gone could not be cleared; the login"
            " may not be allowed to. Delete what is left in Home Assistant's MQTT integration",
            kept,
        )


class BrokerError(Exception):
    """The broker could not be used. The text says why, and never where or as whom."""


class Link(Protocol):
    """One connection to the broker, opened once and closed once."""

    async def open(self) -> None:
        """Connect and sign in, or raise :class:`BrokerError`."""
        ...

    async def listen(self, patterns: tuple[str, ...]) -> None:
        """Ask for what the broker keeps under these topics, and what comes to them.

        Raises :class:`BrokerError` unless the broker says it will send them all. The
        connection is still good then, unless :meth:`check` says otherwise.
        """
        ...

    async def reaches(self, topic: str) -> bool:
        """Whether a message to this topic, which is listened to, comes back.

        Raises :class:`BrokerError` if the connection is lost meanwhile. Can run beside
        :meth:`confirm`.
        """
        ...

    def heard(self) -> dict[str, bytes]:
        """Return what it was found to keep since the last call, each message by topic."""
        ...

    def called(self) -> list[tuple[str, bytes]]:
        """Return the callbacks that came since the last call, in the order they came.

        Each is its token and its message. Two for one token are both there.
        """
        ...

    async def came(self) -> None:
        """Wait until a callback has come that :meth:`called` has not yet returned."""
        ...

    def publish(self, topic: str, payload: str, *, keep: bool = True) -> None:
        """Send a message, for the broker to keep or not; an empty one clears the topic."""
        ...

    def uncleared(self) -> set[str]:
        """Return the topics cleared that have not come back from the broker as such."""
        ...

    def check(self) -> None:
        """Raise :class:`BrokerError` if the connection has been lost."""
        ...

    async def confirm(self, messages: Mapping[str, str], *, keep: bool = True) -> None:
        """Publish to topics listened to, and wait for all to come back from the broker.

        Raises :class:`BrokerError` if one does not, as :meth:`listen` does. MQTT 3.1.1
        has a broker answer for a message in the same way whether or not the login may
        publish it.
        """
        ...

    async def close(self) -> bool:
        """Give what was published a moment to arrive, then disconnect.

        Return whether the broker answered for all of it, and passed back what was
        cleared. Raises nothing of its own.
        """
        ...


class Publisher:
    """Publishes the sensors until cancelled, over as many connections as it takes."""

    def __init__(
        self,
        sensors: Sensors,
        connect: Callable[[], Link],
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        """Publish ``sensors`` over the links ``connect`` makes, one at a time."""
        self._sensors = sensors
        self._connect = connect
        self._sleep = sleep
        self._monotonic = monotonic
        # Given each callback that comes: its token and its message. What it does before it
        # first waits is done in the order they came. Says whether what came of it is saved,
        # and so whether the broker's copy can go. Set by the application.
        self.take: Callable[[str, bytes], Awaitable[bool]] | None = None
        # Whether the sensors in the broker are being kept up to date now.
        self.connected = False
        # Set once the first connection has taken the callbacks the broker kept, or has
        # failed: after that, nothing kept from before this start is still to come.
        self.caught_up = asyncio.Event()
        # Whether the broker is sending callbacks now, and when it last was: the start
        # counts, so that a first connection still being made is not one given up on.
        self._listening = False
        self._listened = monotonic()
        # Whether the login may use the callbacks' topic, as far as is known.
        self.hears_callbacks = True
        # The callbacks taken and not yet saved, and how many of them each token has.
        self._takes: set[asyncio.Task[None]] = set()
        self._unsaved: Counter[str] = Counter()
        # Set to take the sensors out of the broker on stopping, as when they are
        # turned off or moved; otherwise they stay, unavailable, for the next start.
        self.forget = False
        self._failures = 0
        self._last_reason: str | None = None

    @property
    def hears(self) -> bool:
        """Whether a callback published to the broker now would be taken before long.

        True while the broker is sending them, and for :data:`UNHEARD_SECONDS` after it
        last did, or after the start. Never where the login may not use their topic.
        """
        if not self.hears_callbacks:
            return False
        return self._listening or self._monotonic() - self._listened < UNHEARD_SECONDS

    async def run(self) -> None:
        """Connect, publish, and connect again when that ends, until cancelled."""
        try:
            while True:
                try:
                    await self._session()
                except BrokerError as e:
                    self._failed(str(e))
                except Exception as e:
                    # The type only: the text of an unexpected exception could quote
                    # an item or the broker's address.
                    self._failed(f"it failed ({type(e).__name__})")
                await self._sleep(self._wait())
        finally:
            if self.forget:
                log_left_behind()

    def _wait(self) -> float:
        """How long to leave it after this many failures in a row."""
        return min(RETRY_SECONDS * 2.0 ** min(self._failures - 1, 10), RETRY_LONGEST_SECONDS)

    async def _session(self) -> None:
        link = self._connect()
        opened = said = False
        callbacks: list[asyncio.Task[None]] = []
        try:
            await link.open()
            opened = True
            # Beside the sensors, which can wait half a minute for the broker or not get
            # through at all: a callback that came in time is not to be taken late for that.
            callbacks = [
                asyncio.create_task(self._take_as_they_come(link), name="mqtt callbacks"),
                asyncio.create_task(self._listen(link), name="mqtt callbacks asked for"),
            ]
            await self._keep_publishing(link)
        except Exception:
            # The link was lost. What came before that is taken all the same.
            self._take_callbacks(link)
            raise
        finally:
            self.connected = False
            if self._listening:
                self._listening = False
                self._listened = self._monotonic()
            # Whatever the broker kept is taken by now, or cannot be waited for.
            self.caught_up.set()
            for task in callbacks:
                task.cancel()
            await asyncio.gather(*callbacks, return_exceptions=True)
            await self._finish_taking()
            if opened:
                said = self._goodbye(link)
            if await link.close() and said:
                self.forget = False

    async def _take_as_they_come(self, link: Link) -> None:
        """Take each callback when it comes, until cancelled."""
        while True:
            await link.came()
            self._take_callbacks(link)

    async def _listen(self, link: Link) -> None:
        """Have the broker send the callbacks, and see now and then that it does.

        One that will not is asked again, since only its owner can change that, and one
        that did can be told to stop without the connection ending. A link that is lost
        ends this; :meth:`_keep_publishing` says so.
        """
        topic = self._sensors.callbacks
        heard = False
        with contextlib.suppress(BrokerError):
            while True:
                try:
                    if not heard:
                        await link.listen((f"{topic}/+",))
                        self._listening = True
                    # Mosquitto agrees to a topic its access list denies, and then passes
                    # nothing on. So a message there has to come back too.
                    heard = await link.reaches(f"{topic}/check")
                except BrokerError:
                    link.check()
                    heard = False
                # The broker sends in order, so every callback it kept has come by now.
                self._take_callbacks(link)
                self.caught_up.set()
                self._note_callbacks(heard)
                await asyncio.sleep(RECHECK_SECONDS)

    async def _keep_publishing(self, link: Link) -> None:
        """Publish the sensors until the link is lost, again when they do not get through."""
        while True:
            try:
                await self._publish(link)
            except BrokerError as e:
                link.check()
                self._failed(str(e))
            except Exception as e:
                # The type only, as in run().
                self._failed(f"it failed ({type(e).__name__})")
            self.connected = False
            link.publish(self._sensors.status, OFFLINE)
            left = self._wait()
            while left > 0:
                await self._sleep(min(left, LOOK_SECONDS))
                left -= LOOK_SECONDS
                link.check()

    async def _publish(self, link: Link) -> None:
        """Publish everything, then what changes, until something does not get through."""
        sensors = self._sensors
        published = sensors.states()
        await link.listen(sensors.patterns)
        # Online comes last, and is never kept: what the broker keeps is always offline.
        # So nothing else it kept is taken for the weather now, whether until this is
        # done or when it starts again, or Home Assistant does, with stormhook down.
        await link.confirm({sensors.status: OFFLINE})
        await link.confirm(sensors.configs() | published)
        # The broker sends in order, so by then it has also sent what it kept for a
        # trigger that is gone, which would otherwise show its last state for a moment.
        gone = self._clear(link)
        await link.confirm({sensors.status: ONLINE}, keep=False)
        # Nor are the others held up for one the broker will not let go of.
        _log_cleared(gone, link.uncleared())
        gone = set()
        self.connected = True
        if not self._failures:
            count = len(published) - 1  # All but the sources' own.
            plural = "" if count == 1 else "s"
            log.info("Publishing %d trigger%s as sensors to the MQTT broker", count, plural)
        looks = 0
        while True:
            await self._sleep(LOOK_SECONDS)
            link.check()
            looks += 1
            again = looks % round(STEADY_SECONDS / LOOK_SECONDS) == 0
            states = sensors.states()
            if again:
                await link.confirm(states)
                await link.confirm({sensors.status: ONLINE}, keep=False)
                _log_cleared(gone, link.uncleared())
                gone = set()
                self._steady()
            else:
                for topic, payload in states.items():
                    if published.get(topic) != payload:
                        link.publish(topic, payload)
                # The first time soon, for sensors Home Assistant had to make first.
                if looks == 1 or looks % round(ONLINE_SECONDS / LOOK_SECONDS) == 0:
                    link.publish(sensors.status, ONLINE, keep=False)
            published = states
            gone |= self._clear(link)

    def _note_callbacks(self, heard: bool) -> None:
        """Say so if the broker keeps callbacks from stormhook, once until that ends."""
        if self.hears_callbacks and not heard:
            log.warning(
                "The MQTT broker does not pass on what comes to the callbacks' topic, so"
                " callbacks over MQTT will not arrive; allow stormhook's login to read and"
                " write %s/#",
                self._sensors.callbacks,
            )
        elif heard and not self.hears_callbacks:
            log.info("The MQTT broker passes on callbacks again")
        self.hears_callbacks = heard

    def _take_callbacks(self, link: Link) -> None:
        """Hand over the callbacks that came, each without waiting for another's save."""
        called = link.called()
        # All of them first: the topic is cleared after the last one for its token.
        self._unsaved.update(token for token, _ in called)
        for token, payload in called:
            # Started here and now, so that they count in the order they came.
            task = asyncio.create_task(self._take(link, token, payload), eager_start=True)
            if not task.done():
                self._takes.add(task)
                task.add_done_callback(self._takes.discard)

    async def _take(self, link: Link, token: str, payload: bytes) -> None:
        """Hand over one callback, and clear it from the broker once it is saved.

        Until then the broker's copy is what a restart would have. One that is never
        cleared comes again with the next connection, and is turned away then.
        """
        saved = False
        try:
            saved = self.take is None or await self.take(token, payload)
        except Exception as e:
            log.error("A callback over MQTT could not be taken (%s)", type(e).__name__)
        finally:
            self._unsaved[token] -= 1
            if not self._unsaved[token]:
                del self._unsaved[token]
        # Clearing a topic takes a later message there out of the broker too, and a stop
        # would then lose it. So what has come by now is taken first, and the last one
        # for a token clears it.
        self._take_callbacks(link)
        if saved and token not in self._unsaved:
            with contextlib.suppress(BrokerError):
                link.publish(f"{self._sensors.callbacks}/{token}", "")

    async def _finish_taking(self) -> None:
        """Give what was taken a moment to be saved, and so cleared, before the link closes."""
        if self._takes:
            _, late = await asyncio.wait(self._takes, timeout=CLOSE_SECONDS)
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)

    def _clear(self, link: Link) -> set[str]:
        """Clear what the broker was found to keep for triggers that are gone.

        Only what stormhook wrote, going by the message: never another device's.
        """
        kept = link.heard().items()
        gone = {topic for topic, payload in kept if self._sensors.leftover(topic, payload)}
        for topic in gone:
            link.publish(topic, "")
        return gone

    def _goodbye(self, link: Link) -> bool:
        """Leave the sensors unavailable, or take them away if told to forget them.

        Return whether it was all said.
        """
        sensors = self._sensors
        # A lost link says nothing: the broker says offline itself. Nor may anything
        # else that fails here take the place of being cancelled, or leave the link open.
        with contextlib.suppress(Exception):
            if not self.forget:
                link.publish(sensors.status, OFFLINE)
                return True
            # Each sensor before its topics, or Home Assistant would see a state empty.
            for topic in (*sensors.configs(), *sensors.states(), sensors.status):
                link.publish(topic, "")
            return True
        return False

    def _failed(self, reason: str) -> None:
        self._failures += 1
        if reason != self._last_reason:
            log.warning("The MQTT sensors are not being published: %s", reason)
        self._last_reason = reason

    def _steady(self) -> None:
        if self._failures:
            log.info(
                "Publishing the MQTT sensors works again after %d failed attempt%s",
                self._failures,
                "" if self._failures == 1 else "s",
            )
        self._failures = 0
        self._last_reason = None


class PahoLink:
    """A :class:`Link` over paho-mqtt, whose network loop runs in a thread of its own.

    A new client is made for each connection, with paho's own reconnecting off: it would
    keep what was not yet sent and send it, old, over the next connection. Connecting
    blocks, so it has a thread too, which nothing waits for at exit.
    """

    def __init__(self, broker: MqttBroker, login: MqttLogin | None, status: str) -> None:
        """Set up for ``broker``, which is to say offline on ``status`` if this is lost."""
        self._broker = broker
        # The same id each time, so the broker drops a connection it has not yet noticed
        # is dead when the next one opens, and that one's offline comes before the new
        # one's online rather than after it.
        self._client = client = paho.Client(
            CallbackAPIVersion.VERSION2,
            client_id=f"stormhook-{broker.topic}",
            protocol=MQTTProtocolVersion.MQTTv311,
            reconnect_on_failure=False,
        )
        if login is not None and login.password is not None:
            client.username_pw_set(login.username, login.password.get_secret_value())
        client.will_set(status, OFFLINE, qos=1, retain=True)
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.on_message = self._on_message
        client.on_subscribe = self._on_subscribe
        client.on_socket_open = self._on_socket_open
        self._loop: asyncio.AbstractEventLoop | None = None
        self._opened: asyncio.Future[None] | None = None
        self._lost: str | None = None
        # The callbacks that came, each with its topic, until called() hands them over.
        self._called: list[tuple[str, bytes]] = []
        self._came = asyncio.Event()
        # The broker's answer to each listen(), by its message id: whether it will send it all.
        self._answers: dict[int, bool] = {}
        # What the broker was found to keep, by topic, until heard() hands it over.
        self._kept: dict[str, bytes] = {}
        # The topics confirm waits to hear on, each until it does, and those reaches does.
        self._awaited: set[str] = set()
        self._asked: set[str] = set()
        # The topics cleared, each until that comes back.
        self._clearing: set[str] = set()
        self._unanswered: deque[tuple[paho.MQTTMessageInfo, float]] = deque()
        # Between the thread that connects and a close that comes before it has.
        self._lock = threading.Lock()
        self._closing = False
        self._looping = False

    async def open(self) -> None:
        """Connect and sign in, or raise :class:`BrokerError`."""
        self._loop = asyncio.get_running_loop()
        self._opened = self._loop.create_future()
        threading.Thread(target=self._dial, name="stormhook-mqtt-connect", daemon=True).start()
        try:
            async with asyncio.timeout(OPEN_SECONDS):
                await self._opened
        except TimeoutError:
            raise BrokerError("the broker did not answer in time") from None

    def _dial(self) -> None:
        """Connect, on a thread of its own."""
        broker, client = self._broker, self._client
        try:
            if broker.security == "tls":
                client.tls_set_context(ssl.create_default_context())
            client.connect(broker.host, broker.port, KEEPALIVE_SECONDS)
            with self._lock:
                if self._closing:
                    client.disconnect()
                else:
                    client.loop_start()
                    self._looping = True
        except Exception as e:
            # The type only: some of these quote the address.
            self._tell(self._settle, f"the broker could not be reached ({type(e).__name__})")

    def _on_socket_open(self, client: paho.Client, userdata: Any, sock: Any) -> None:
        # Before the broker is told who this is: a connection given up on would take the
        # id from the one made since, which the broker would then drop.
        if self._closing:
            raise ConnectionAbortedError

    def _tell(self, call: Callable[[str | None], None], value: str | None) -> None:
        """Pass ``value`` from a thread to the event loop, which may have closed."""
        if self._loop is not None:
            with contextlib.suppress(RuntimeError):
                self._loop.call_soon_threadsafe(call, value)

    def _settle(self, problem: str | None) -> None:
        if self._opened is None or self._opened.done():
            return
        if problem is None:
            self._opened.set_result(None)
        else:
            self._opened.set_exception(BrokerError(problem))

    def _drop(self, problem: str | None) -> None:
        self._lost = self._lost or problem
        self._settle(problem)

    # paho calls these on its network thread.

    def _on_connect(
        self, client: paho.Client, userdata: Any, flags: Any, code: ReasonCode, properties: Any
    ) -> None:
        if not code.is_failure:
            self._tell(self._settle, None)
        elif code.getName() in ("Bad user name or password", "Not authorized"):
            self._tell(self._drop, "the broker refused the username or password")
        else:
            # paho's own wording for one of five codes, nothing the broker wrote.
            self._tell(self._drop, f"the broker refused the connection ({code.getName()})")

    def _on_disconnect(
        self, client: paho.Client, userdata: Any, flags: Any, code: ReasonCode, properties: Any
    ) -> None:
        self._tell(self._drop, "the connection to the broker was lost")

    def _on_message(self, client: paho.Client, userdata: Any, message: paho.MQTTMessage) -> None:
        if message.payload and self._token(message.topic) is not None:
            # One byte over what can be read is enough to tell that it cannot be.
            payload = bytes(message.payload[: BODY_LIMIT + 1])
            self._tell(partial(self._call, payload), message.topic)
            return
        # What is published now comes back too, but not marked as kept.
        if not message.retain:
            self._tell(self._echo if message.payload else self._cleared, message.topic)
        elif message.payload:
            self._tell(partial(self._hear, bytes(message.payload)), message.topic)

    def _on_subscribe(
        self, client: paho.Client, userdata: Any, mid: int, codes: list[ReasonCode], properties: Any
    ) -> None:
        granted = not any(code.is_failure for code in codes)
        self._tell(partial(self._answer, mid, granted), None)

    def _answer(self, mid: int, granted: bool, _: str | None) -> None:
        self._answers[mid] = granted

    def _token(self, topic: str) -> str | None:
        # Anything else under that topic is not stormhook's to read or clear.
        parent, _, token = topic.rpartition("/")
        return token if parent == self._broker.callbacks and TOKEN.fullmatch(token) else None

    def _call(self, payload: bytes, topic: str | None) -> None:
        if topic is not None:
            self._called.append((topic, payload))
            self._came.set()

    def _hear(self, payload: bytes, topic: str | None) -> None:
        if topic is not None:
            self._kept[topic] = payload

    def _echo(self, topic: str | None) -> None:
        if topic is not None:
            self._awaited.discard(topic)
            self._asked.discard(topic)

    def _cleared(self, topic: str | None) -> None:
        if topic is not None:
            self._clearing.discard(topic)

    async def listen(self, patterns: tuple[str, ...]) -> None:
        """Ask for what the broker keeps under these topics, and what comes to them.

        The broker's own answer is waited for. A refusal is that alone: the connection
        stays, for what the login may do.
        """
        self.check()
        code, mid = self._client.subscribe([(pattern, 1) for pattern in patterns])
        self._sent(code)
        started = time.monotonic()
        while mid not in self._answers:
            self.check()
            if time.monotonic() - started > ANSWER_SECONDS:
                raise BrokerError("the broker did not answer in time")
            await asyncio.sleep(0.01)
        if not self._answers.pop(mid):
            raise BrokerError(
                "the broker will not let stormhook listen to its topics; the login may not"
                " be allowed to read them"
            )

    async def reaches(self, topic: str) -> bool:
        """Whether a message to this topic, which is listened to, comes back."""
        self._asked.add(topic)
        self.publish(topic, "check", keep=False)
        started = time.monotonic()
        while topic in self._asked:
            self.check()
            if time.monotonic() - started > ANSWER_SECONDS:
                self._asked.discard(topic)
                return False
            await asyncio.sleep(0.01)
        return True

    def heard(self) -> dict[str, bytes]:
        """Return what it was found to keep since the last call, each message by topic."""
        heard, self._kept = self._kept, {}
        return heard

    def called(self) -> list[tuple[str, bytes]]:
        """Return the callbacks that came since the last call, in the order they came."""
        called, self._called = self._called, []
        return [(topic.rpartition("/")[2], payload) for topic, payload in called]

    async def came(self) -> None:
        """Wait until a callback has come that :meth:`called` has not yet returned."""
        await self._came.wait()
        # Before called() is read: one that comes after this sets it again.
        self._came.clear()

    def publish(self, topic: str, payload: str, *, keep: bool = True) -> None:
        """Send a message, for the broker to keep or not; an empty one clears the topic."""
        self.check()
        if not payload:
            self._clearing.add(topic)
        info = self._client.publish(topic, payload, qos=1, retain=keep)
        self._sent(info.rc)
        self._unanswered.append((info, time.monotonic()))

    def uncleared(self) -> set[str]:
        """Return the topics cleared that have not come back from the broker as such."""
        return set(self._clearing)

    def _sent(self, code: MQTTErrorCode) -> None:
        if code != MQTTErrorCode.MQTT_ERR_SUCCESS:
            raise BrokerError("the connection to the broker was lost")

    def _settled(self) -> bool:
        """Whether the broker has answered for everything published."""
        while self._unanswered and self._unanswered[0][0].is_published():
            self._unanswered.popleft()
        return not self._unanswered

    def check(self) -> None:
        """Raise :class:`BrokerError` if the connection has been lost."""
        if self._lost is not None:
            raise BrokerError(self._lost)
        if not self._settled() and time.monotonic() - self._unanswered[0][1] > ANSWER_SECONDS:
            raise BrokerError("the broker stopped answering")

    async def confirm(self, messages: Mapping[str, str], *, keep: bool = True) -> None:
        """Publish to topics listened to, and wait for all to come back from the broker."""
        self._awaited = set(messages)
        for topic, payload in messages.items():
            self.publish(topic, payload, keep=keep)
        started = time.monotonic()
        while self._awaited:
            self.check()
            if time.monotonic() - started > ANSWER_SECONDS:
                raise BrokerError(
                    "the broker did not pass on what was published; the login may not be"
                    " allowed to publish and read stormhook's topics"
                )
            await asyncio.sleep(0.01)

    async def close(self) -> bool:
        """Give what was published a moment to arrive, then disconnect.

        Cut short, it still disconnects, on a thread of its own: a connection left open
        would keep the sensors online with nobody updating them. With something not
        answered for, which may be the goodbye, it hangs up without the disconnect that
        has the broker throw the last will away.
        """
        deadline = time.monotonic() + CLOSE_SECONDS
        try:
            while self._lost is None and time.monotonic() < deadline:
                if self._settled() and not self._clearing:
                    break
                await asyncio.sleep(0.01)
        finally:
            arrived = self._lost is None and self._settled()
            closed = self._hang_up(orderly=arrived)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(CLOSE_SECONDS):
                await closed.wait()
        return arrived and not self._clearing

    def _hang_up(self, *, orderly: bool) -> asyncio.Event:
        """Disconnect on a thread of its own, and return what is set once that is done."""
        closed = asyncio.Event()
        with self._lock:
            self._closing = True
            looping = self._looping
        if not looping:
            # Never opened, or still opening: then the thread doing that ends it.
            closed.set()
            return closed
        loop, client = asyncio.get_running_loop(), self._client

        def work() -> None:
            sock = client.socket()
            if orderly or sock is None:
                client.disconnect()
            elif isinstance(sock, socket.socket):
                # The plain socket's shutdown, even under TLS. The network thread finds
                # the connection closed, and ends.
                with contextlib.suppress(OSError):
                    socket.socket.shutdown(sock, socket.SHUT_RDWR)
            client.loop_stop()
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(closed.set)

        threading.Thread(target=work, name="stormhook-mqtt-close", daemon=True).start()
        return closed
