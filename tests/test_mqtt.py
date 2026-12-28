"""Publishing the sensors: connecting, changes, lost connections and saying goodbye."""

import asyncio
import json
import logging
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest
from test_sensors import DOOR, GONE, GONE_CONFIG, Parts, left_behind

from stormhook import mqtt
from stormhook.mqtt import BrokerError, Publisher

STATUS = "stormhook/status"
TORNADO = "stormhook/trigger/tornado"
TORNADO_CONFIG = "homeassistant/binary_sensor/stormhook/trigger_tornado/config"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def parts(tmp_path: Path) -> Parts:
    return Parts(tmp_path)


class FakeBroker:
    """A broker that keeps retained messages, and links that can fail as told."""

    def __init__(self) -> None:
        """Start up, empty."""
        self.retained: dict[str, str] = {}
        self.log: list[tuple[str, str]] = []
        self.links: list[FakeLink] = []
        self.refuse: str | None = None
        # Whether it answers for what is published last, on closing.
        self.answers = True
        # What the login may not publish to: a broker takes and drops it.
        self.denied: tuple[str, ...] = ()
        # What it refuses to let the login listen to, by how it starts.
        self.unheard: tuple[str, ...] = ()
        # Set, it answers for nothing published to these until the test lets it.
        self.slow: tuple[str, ...] = ()
        self.answer = asyncio.Event()

    def connect(self) -> FakeLink:
        link = FakeLink(self)
        self.links.append(link)
        return link

    def topics(self) -> list[str]:
        return [topic for topic, _ in self.log]


class FakeLink:
    def __init__(self, broker: FakeBroker) -> None:
        """Belong to ``broker``, not yet open."""
        self.broker = broker
        self.lost: str | None = None
        self.closed = False
        self._heard: dict[str, bytes] = {}
        self._uncleared: set[str] = set()
        self.asked: list[tuple[str, ...]] = []
        self.calls: list[tuple[str, bytes]] = []
        self._came = asyncio.Event()

    async def open(self) -> None:
        if self.broker.refuse is not None:
            raise BrokerError(self.broker.refuse)

    async def listen(self, patterns: tuple[str, ...]) -> None:
        self.asked.append(patterns)
        if any(p.startswith(self.broker.unheard) for p in patterns):
            raise BrokerError("the broker will not let stormhook listen to its topics")
        starts = tuple(p.split("+")[0] for p in patterns if "+" in p)
        kept = self.broker.retained.items()
        self._heard |= {t: p.encode() for t, p in kept if t.startswith(starts)}

    async def reaches(self, topic: str) -> bool:
        self.check()
        await asyncio.sleep(0)
        return not topic.startswith(self.broker.denied)

    def heard(self) -> dict[str, bytes]:
        heard, self._heard = self._heard, {}
        return heard

    def called(self) -> list[tuple[str, bytes]]:
        calls, self.calls = self.calls, []
        return calls

    async def came(self) -> None:
        await self._came.wait()
        self._came.clear()

    def call(self, token: str, payload: bytes) -> None:
        """Have a callback come now, and say so, as the real link's thread does."""
        self.calls.append((token, payload))
        self._came.set()

    def publish(self, topic: str, payload: str, *, keep: bool = True) -> None:
        self.check()
        self.broker.log.append((topic, payload))
        if topic.startswith(self.broker.denied) or not keep:
            if not payload:
                self._uncleared.add(topic)
            return
        if payload:
            self.broker.retained[topic] = payload
        else:
            self.broker.retained.pop(topic, None)

    def check(self) -> None:
        if self.lost is not None:
            raise BrokerError(self.lost)

    def uncleared(self) -> set[str]:
        return self._uncleared

    async def confirm(self, messages: Mapping[str, str], *, keep: bool = True) -> None:
        for topic, payload in messages.items():
            self.publish(topic, payload, keep=keep)
        if self.broker.slow and any(topic.startswith(self.broker.slow) for topic in messages):
            await self.broker.answer.wait()
        if any(topic.startswith(self.broker.denied) for topic in messages):
            raise BrokerError("the broker did not pass on what was published")

    async def close(self) -> bool:
        self.closed = True
        return self.broker.answers and not self._uncleared


async def idle() -> None:
    """Let what else is running get as far as it can."""
    for _ in range(20):
        await asyncio.sleep(0)


class Steps:
    """A sleep that runs one step of the test each time, then stops the publisher."""

    def __init__(self, *steps: Callable[[], None]) -> None:
        """Run ``steps`` in turn, one for each wait."""
        self.steps = list(steps)
        self.waits: list[float] = []

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        await idle()
        if not self.steps:
            raise asyncio.CancelledError
        self.steps.pop(0)()
        await idle()


def nothing() -> None:
    pass


async def run(parts: Parts, broker: FakeBroker, *steps: Callable[[], None]) -> Publisher:
    """Publish until ``steps`` run out, and return the publisher as it was stopped."""
    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(*steps))
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    return publisher


@pytest.mark.anyio
async def test_everything_is_published_before_the_sensors_are_called_online(
    parts: Parts,
) -> None:
    broker = FakeBroker()
    await run(parts, broker)
    configs, states = parts.sensors.configs(), parts.sensors.states()
    count = 1 + len(configs) + len(states)
    # A kept message from before a restart stays hidden until the new ones are in.
    assert broker.log[0] == (STATUS, "offline")
    before = broker.log[1:count]
    assert dict(before) == configs | states
    # A sensor's config before its state, so Home Assistant is listening for it.
    order = [topic for topic, _ in before]
    assert order.index(TORNADO_CONFIG) < order.index(TORNADO)
    assert broker.log[count] == (STATUS, "online")


@pytest.mark.anyio
async def test_the_broker_is_never_left_to_keep_an_online(parts: Parts) -> None:
    # It would give it back with old states to a Home Assistant that starts, or after
    # losing its power, with nobody here to say otherwise.
    broker = FakeBroker()
    kept: list[str] = []
    ticks = round(mqtt.STEADY_SECONDS / mqtt.LOOK_SECONDS)
    await run(parts, broker, *[lambda: kept.append(broker.retained[STATUS])] * (ticks + 1))
    assert broker.log.count((STATUS, "online")) > 1
    assert set(kept) == {"offline"}


@pytest.mark.anyio
async def test_only_what_changes_is_published_after_that(parts: Parts) -> None:
    broker = FakeBroker()
    marks: list[int] = []

    def mark() -> None:
        marks.append(len(broker.log))

    def start() -> None:
        mark()
        parts.start(parts.alerts, "tornado")

    await run(parts, broker, mark, start, mark, mark)
    # Online again soon, for sensors Home Assistant had to make before it listened.
    assert broker.log[marks[0] : marks[1]] == [(STATUS, "online")]
    ((topic, payload),) = broker.log[marks[1] : marks[2]]
    assert (topic, json.loads(payload)["state"]) == (TORNADO, "ON")
    assert marks[2] == marks[3]


@pytest.mark.anyio
async def test_a_first_connection_is_logged_since_silence_could_mean_anything(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook.mqtt")
    await run(parts, FakeBroker(), nothing)
    assert [r.getMessage() for r in caplog.records] == [
        "Publishing 3 triggers as sensors to the MQTT broker"
    ]


@pytest.mark.anyio
async def test_stopping_says_offline_and_closes_the_link(parts: Parts) -> None:
    broker = FakeBroker()
    publisher = await run(parts, broker, nothing)
    assert broker.log[-1] == (STATUS, "offline")
    assert broker.links[0].closed
    assert not publisher.connected


@pytest.mark.anyio
async def test_a_lost_link_is_replaced_and_everything_is_published_again(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()
    seen: list[bool] = []
    publisher: Publisher

    def lose() -> None:
        seen.append(publisher.connected)
        broker.links[-1].lost = "the connection was lost"
        broker.retained.clear()  # As a broker that keeps nothing across a restart.

    steps = Steps(lose, lambda: seen.append(publisher.connected), nothing)
    publisher = Publisher(parts.sensors, broker.connect, sleep=steps)
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert seen == [True, False]
    assert len(broker.links) == 2 and broker.links[0].closed
    assert set(parts.sensors.configs()) <= set(broker.retained)
    assert steps.waits[1] == mqtt.RETRY_SECONDS
    assert "MQTT sensors are not being published: the connection was lost" in caplog.text


@pytest.mark.anyio
async def test_a_broker_that_refuses_is_tried_less_often_and_logged_once(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()
    broker.refuse = "the broker refused the login"
    steps = Steps(*[nothing] * 7)
    publisher = Publisher(parts.sensors, broker.connect, sleep=steps)
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    first, longest = mqtt.RETRY_SECONDS, mqtt.RETRY_LONGEST_SECONDS
    assert steps.waits[:3] == [first, 2 * first, 4 * first]
    assert steps.waits[-1] == longest == max(steps.waits)
    assert caplog.text.count("the broker refused the login") == 1


@pytest.mark.anyio
async def test_a_link_that_lasts_is_logged_as_working_and_starts_the_waits_over(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook.mqtt")
    broker = FakeBroker()
    broker.refuse = "it could not be reached (TimeoutError)"
    ticks = round(mqtt.STEADY_SECONDS / mqtt.LOOK_SECONDS)

    def allow() -> None:
        broker.refuse = None

    def lose() -> None:
        broker.links[-1].lost = "the connection was lost"

    steps = Steps(nothing, allow, *[nothing] * ticks, lose, nothing)
    publisher = Publisher(parts.sensors, broker.connect, sleep=steps)
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert "works again after 2 failed attempts" in caplog.text
    assert steps.waits[-2] == mqtt.RETRY_SECONDS


@pytest.mark.anyio
async def test_a_link_that_keeps_dropping_is_not_logged_each_time(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook.mqtt")
    broker = FakeBroker()

    def lose() -> None:
        broker.links[-1].lost = "the connection was lost"

    await run(parts, broker, *[lose, nothing] * 4)
    assert len(broker.links) == 5
    assert caplog.text.count("the connection was lost") == 1
    assert "works again" not in caplog.text


@pytest.mark.anyio
async def test_everything_is_said_again_now_and_then(parts: Parts) -> None:
    # So a link that died without a word is noticed, and Home Assistant, which takes a
    # state not said again for three minutes as gone, does not.
    broker = FakeBroker()
    ticks = round(mqtt.STEADY_SECONDS / mqtt.LOOK_SECONDS)
    await run(parts, broker, *[nothing] * (2 * ticks))
    # Oftener, since a Home Assistant that has just started waits for the next one.
    often = round(mqtt.STEADY_SECONDS / mqtt.ONLINE_SECONDS)
    assert broker.log.count((STATUS, "online")) == 2 + 2 * often
    assert broker.topics().count(TORNADO) == 3
    assert broker.topics().count(TORNADO_CONFIG) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("denied", ["stormhook/status", "stormhook/trigger/", "homeassistant/"])
async def test_a_login_that_may_not_publish_everything_is_not_called_connected(
    parts: Parts, caplog: pytest.LogCaptureFixture, denied: str
) -> None:
    broker = FakeBroker()
    broker.denied = (denied,)
    seen: list[bool] = []
    publisher: Publisher
    publisher = Publisher(
        parts.sensors,
        broker.connect,
        sleep=Steps(lambda: seen.append(publisher.connected), nothing),
    )
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert seen == [False]
    assert "did not pass on what was published" in caplog.text


@pytest.mark.anyio
async def test_a_removed_triggers_sensor_is_cleared_and_no_one_elses(
    parts: Parts, tmp_path: Path
) -> None:
    broker = FakeBroker()
    left = left_behind(tmp_path / "before")
    other = "homeassistant/binary_sensor/other/trigger_gone/config"
    broker.retained = {**left, other: left[GONE_CONFIG]}
    await run(parts, broker, nothing)
    assert GONE_CONFIG not in broker.retained and GONE not in broker.retained
    assert broker.retained[other] == left[GONE_CONFIG]
    # Before online, or a trigger that is gone would show its last state for a moment.
    online = broker.log.index((STATUS, "online"))
    assert broker.log.index((GONE_CONFIG, "")) < online
    assert broker.log.index((GONE, "")) < online
    assert TORNADO_CONFIG in broker.retained and TORNADO in broker.retained


@pytest.mark.anyio
async def test_what_another_device_keeps_under_the_same_name_is_left_alone(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook.mqtt")
    broker = FakeBroker()
    # A device of another program that is itself named "stormhook": its discovery
    # messages and its states are under the very topics stormhook listens to.
    theirs = {
        "homeassistant/binary_sensor/stormhook/door/config": DOOR,
        "stormhook/trigger/door": "ON",
    }
    broker.retained = dict(theirs)
    ticks = round(mqtt.STEADY_SECONDS / mqtt.LOOK_SECONDS)
    await run(parts, broker, *[nothing] * ticks)
    assert theirs.items() <= broker.retained.items()
    assert not set(theirs) & set(broker.topics())
    assert "Cleared" not in caplog.text and "could not be cleared" not in caplog.text


@pytest.mark.anyio
async def test_told_to_forget_it_clears_every_sensor_as_it_stops(parts: Parts) -> None:
    broker = FakeBroker()
    publisher: Publisher

    def forget() -> None:
        publisher.forget = True

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(forget))
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert broker.retained == {}


@pytest.mark.anyio
async def test_sensors_that_could_not_be_cleared_are_mentioned(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()
    broker.refuse = "it could not be reached (TimeoutError)"
    publisher: Publisher

    def forget() -> None:
        publisher.forget = True

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(forget))
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert "could not be removed from the MQTT broker" in caplog.text


@pytest.mark.anyio
async def test_a_removal_the_broker_did_not_answer_for_is_mentioned(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()
    publisher: Publisher

    def forget() -> None:
        publisher.forget = True
        broker.answers = False

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(forget))
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert "could not be removed from the MQTT broker" in caplog.text


@pytest.mark.anyio
async def test_a_bug_reading_the_states_leaves_them_offline_and_stops_nothing(
    parts: Parts, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = FakeBroker()
    broken = [False]
    states = parts.sensors.states

    def reading() -> dict[str, str]:
        if broken[0]:
            raise RuntimeError("text that could quote anything")
        return states()

    monkeypatch.setattr(parts.sensors, "states", reading)
    during: list[str] = []

    def breaks() -> None:
        broken[0] = True

    def look() -> None:
        during.append([p for t, p in broker.log if t == STATUS][-1])
        broken[0] = False

    # The wait before it tries again is slept a little at a time.
    await run(parts, broker, breaks, look, nothing, nothing, nothing)
    assert during == ["offline"]
    assert broker.log[-2] == (STATUS, "online")
    # The connection was not at fault, and callbacks may be coming over it.
    assert len(broker.links) == 1
    assert "RuntimeError" in caplog.text and "quote anything" not in caplog.text


@pytest.mark.anyio
async def test_a_bug_while_clearing_the_sensors_does_not_keep_stormhook_running(
    parts: Parts, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    broker = FakeBroker()
    publisher: Publisher

    def reading() -> dict[str, str]:
        raise RuntimeError("text that could quote anything")

    def stop() -> None:
        publisher.forget = True
        monkeypatch.setattr(parts.sensors, "states", reading)
        raise asyncio.CancelledError

    # One wait more than the stop takes: a publisher that lost the cancel would use it.
    steps = Steps(stop, nothing)
    publisher = Publisher(parts.sensors, broker.connect, sleep=steps)
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert len(steps.waits) == 1
    assert broker.links[0].closed
    assert "could not be removed from the MQTT broker" in caplog.text
    assert "quote anything" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("denied", [(), ("stormhook/trigger/gone",)])
async def test_a_removed_sensor_is_called_cleared_only_once_the_broker_says_so(
    parts: Parts, caplog: pytest.LogCaptureFixture, denied: tuple[str, ...], tmp_path: Path
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook.mqtt")
    broker = FakeBroker()
    broker.denied = denied
    broker.retained[GONE] = left_behind(tmp_path / "before")[GONE]
    ticks = round(mqtt.STEADY_SECONDS / mqtt.LOOK_SECONDS)
    publisher = await run(parts, broker, *[nothing] * ticks)
    logged = [r.getMessage() for r in caplog.records]
    # Once each, not again each minute.
    assert sum("Cleared 1 MQTT message(s)" in line for line in logged) == (not denied)
    assert sum("could not be cleared" in line for line in logged) == bool(denied)
    # The sensors there are go on: one left over is no reason to have none.
    assert (STATUS, "online") in broker.log and not publisher.connected


@pytest.mark.anyio
async def test_a_removal_the_broker_may_have_refused_is_mentioned(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()
    publisher: Publisher

    def forget() -> None:
        publisher.forget = True
        broker.denied = (TORNADO_CONFIG,)

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(forget))
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert "could not be removed from the MQTT broker" in caplog.text


# Callbacks

TOKEN = "cb_" + "x" * 43
CALLED = f"stormhook/callback/{TOKEN}"
SUCCEEDED = b'{"status": "succeeded"}'


@pytest.mark.anyio
async def test_a_callback_is_taken_and_then_cleared_from_the_broker(parts: Parts) -> None:
    broker = FakeBroker()
    taken: list[tuple[str, bytes]] = []
    kept: list[bool] = []

    async def take(token: str, payload: bytes) -> bool:
        kept.append(CALLED in broker.retained)
        taken.append((token, payload))
        return True

    def call() -> None:
        # As Home Assistant's own action leaves it, for a stormhook that is away.
        broker.retained[CALLED] = SUCCEEDED.decode()
        broker.links[-1].call(TOKEN, SUCCEEDED)

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(call, nothing))
    publisher.take = take
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert taken == [(TOKEN, SUCCEEDED)]
    # Taken first: stopped in between, it comes again rather than being lost.
    assert kept == [True] and CALLED not in broker.retained


@pytest.mark.anyio
async def test_a_callback_that_came_as_the_link_was_lost_is_still_taken(parts: Parts) -> None:
    broker = FakeBroker()
    taken: list[str] = []

    async def take(token: str, payload: bytes) -> bool:
        taken.append(token)
        return True

    def lose() -> None:
        broker.links[-1].call(TOKEN, SUCCEEDED)
        broker.links[-1].lost = "the connection was lost"

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(lose, nothing))
    publisher.take = take
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert taken == [TOKEN]


@pytest.mark.anyio
async def test_a_bug_taking_a_callback_stops_no_sensor(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()

    async def take(token: str, payload: bytes) -> bool:
        raise RuntimeError(f"a bug with {token}")

    def call() -> None:
        broker.links[-1].call(TOKEN, SUCCEEDED)

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(call, nothing))
    publisher.take = take
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert len(broker.links) == 1
    assert "A callback over MQTT could not be taken (RuntimeError)" in caplog.text
    assert TOKEN not in caplog.text
    # Whatever it did not get to do, the next start can.
    assert (CALLED, "") not in broker.log


async def settled(condition: Callable[[], bool]) -> None:
    """Let the event loop run until ``condition()`` holds."""
    for _ in range(1000):
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError("never happened")


@pytest.mark.anyio
async def test_a_callback_is_taken_while_the_broker_has_yet_to_answer_for_the_sensors(
    parts: Parts,
) -> None:
    broker = FakeBroker()
    # The broker can take half a minute over these, and a callback's time may be up by then.
    broker.slow = ("homeassistant/",)
    taken: list[str] = []

    async def take(token: str, payload: bytes) -> bool:
        taken.append(token)
        return True

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps())
    publisher.take = take
    running = asyncio.create_task(publisher.run())
    await settled(lambda: TORNADO_CONFIG in broker.topics())
    broker.links[0].call(TOKEN, SUCCEEDED)
    await settled(lambda: bool(taken))
    assert taken == [TOKEN] and not publisher.connected
    assert (CALLED, "") in broker.log
    broker.answer.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert taken == [TOKEN]


@pytest.mark.anyio
async def test_a_callback_is_taken_though_the_sensors_cannot_be_published(
    parts: Parts, caplog: pytest.LogCaptureFixture
) -> None:
    broker = FakeBroker()
    # A login that may read stormhook's topics and not write Home Assistant's.
    broker.slow = broker.denied = ("homeassistant/",)
    taken: list[str] = []

    async def take(token: str, payload: bytes) -> bool:
        taken.append(token)
        return True

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps())
    publisher.take = take
    running = asyncio.create_task(publisher.run())
    await settled(lambda: TORNADO_CONFIG in broker.topics())
    # It came, and nothing has looked yet when the sensors are found not to get through.
    broker.links[0].calls.append((TOKEN, SUCCEEDED))
    broker.answer.set()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert taken == [TOKEN] and (CALLED, "") in broker.log
    assert not publisher.connected
    assert "The MQTT sensors are not being published" in caplog.text


@pytest.mark.anyio
async def test_two_callbacks_for_one_token_are_both_handed_over_in_order(parts: Parts) -> None:
    broker = FakeBroker()
    taken: list[tuple[str, bytes]] = []

    async def take(token: str, payload: bytes) -> bool:
        taken.append((token, payload))
        return True

    def call() -> None:
        # The second must not take the place of the first, which may be the one that counts.
        broker.links[-1].call(TOKEN, SUCCEEDED)
        broker.links[-1].call(TOKEN, b"not json")

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(call, nothing))
    publisher.take = take
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert taken == [(TOKEN, SUCCEEDED), (TOKEN, b"not json")]
    assert broker.log.count((CALLED, "")) == 1


@pytest.mark.anyio
async def test_what_the_broker_kept_is_taken_before_it_is_called_caught_up(parts: Parts) -> None:
    broker = FakeBroker()
    caught_up: list[bool] = []
    publisher: Publisher

    async def take(token: str, payload: bytes) -> bool:
        caught_up.append(publisher.caught_up.is_set())
        return True

    def connect() -> FakeLink:
        link = broker.connect()
        link.calls.append((TOKEN, SUCCEEDED))
        return link

    publisher = Publisher(parts.sensors, connect, sleep=Steps())
    publisher.take = take
    assert not publisher.caught_up.is_set()
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert caught_up == [False] and publisher.caught_up.is_set()


@pytest.mark.anyio
async def test_a_broker_out_of_reach_is_not_waited_for_to_catch_up(parts: Parts) -> None:
    broker = FakeBroker()
    broker.refuse = "the broker could not be reached"
    publisher = await run(parts, broker)
    assert publisher.caught_up.is_set()


@pytest.mark.anyio
async def test_callbacks_count_as_heard_until_the_broker_has_been_away_a_while(
    parts: Parts,
) -> None:
    broker = FakeBroker()
    broker.refuse = "the broker could not be reached"
    now = [0.0]
    heard: list[bool] = []
    publisher: Publisher

    def soon() -> None:
        # Still being connected to, as far as anyone can tell.
        now[0] = mqtt.UNHEARD_SECONDS - 1
        heard.append(publisher.hears)

    def late() -> None:
        now[0] = mqtt.UNHEARD_SECONDS
        heard.append(publisher.hears)
        broker.refuse = None

    def listening() -> None:
        heard.append(publisher.hears)
        broker.links[-1].lost = "the connection was lost"
        broker.refuse = "the broker could not be reached"

    def lost() -> None:
        heard.append(publisher.hears)
        now[0] += mqtt.UNHEARD_SECONDS
        heard.append(publisher.hears)

    steps = Steps(soon, late, listening, lost)
    publisher = Publisher(parts.sensors, broker.connect, sleep=steps, monotonic=lambda: now[0])
    assert publisher.hears
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert heard == [True, False, True, True, False]


@pytest.mark.anyio
@pytest.mark.parametrize("says_so", [True, False])
async def test_a_login_that_may_not_use_the_callback_topic_is_said_and_stops_no_sensor(
    parts: Parts, caplog: pytest.LogCaptureFixture, says_so: bool
) -> None:
    broker = FakeBroker()
    if says_so:
        broker.unheard = ("stormhook/callback/",)
    else:
        broker.denied = ("stormhook/callback/",)
    seen: list[tuple[bool, bool, bool]] = []
    publisher = Publisher(parts.sensors, broker.connect)

    def look() -> None:
        seen.append((publisher.connected, publisher.hears_callbacks, publisher.hears))

    publisher._sleep = Steps(look)
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert seen == [(True, False, False)]
    assert "stormhook/callback/#" in caplog.text
    # And nothing is said where it works.
    caplog.clear()
    broker = FakeBroker()
    publisher = Publisher(parts.sensors, broker.connect)
    publisher._sleep = Steps(look)
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert seen[-1] == (True, True, True)
    assert "callback" not in caplog.text


@pytest.mark.anyio
async def test_callbacks_come_again_once_the_login_may_have_them(
    parts: Parts, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mqtt, "RECHECK_SECONDS", 0)
    caplog.set_level("INFO")
    broker = FakeBroker()
    broker.unheard = ("stormhook/callback/",)
    seen: list[bool] = []
    publisher = Publisher(parts.sensors, broker.connect)

    def allowed() -> None:
        seen.append(publisher.hears)
        broker.unheard = ()

    publisher._sleep = Steps(allowed, lambda: seen.append(publisher.hears))
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert seen == [False, True] and len(broker.links) == 1
    assert caplog.text.count("callbacks over MQTT will not arrive") == 1
    assert "passes on callbacks again" in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize("says_so", [True, False])
async def test_sensors_that_do_not_get_through_leave_callbacks_and_their_link_alone(
    parts: Parts, caplog: pytest.LogCaptureFixture, says_so: bool
) -> None:
    broker = FakeBroker()
    if says_so:
        broker.unheard = ("homeassistant/", "stormhook/status")
    else:
        broker.denied = ("homeassistant/",)
    taken: list[str] = []
    seen: list[tuple[bool, bool]] = []

    async def take(token: str, payload: bytes) -> bool:
        taken.append(token)
        return True

    publisher = Publisher(parts.sensors, broker.connect)
    publisher.take = take

    def call() -> None:
        # While it waits to try the sensors again, which can take a minute.
        broker.links[-1].call(TOKEN, SUCCEEDED)

    def look() -> None:
        seen.append((publisher.connected, publisher.hears))

    steps = Steps(call, look, *[nothing] * 8, look)
    publisher._sleep = steps
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert taken == [TOKEN] and (CALLED, "") in broker.log
    assert seen == [(False, True)] * 2
    assert len(broker.links) == 1
    # Less often each time, and said once: 5 s, 10 s, and into the next.
    assert steps.waits[:9] == [2, 2, 1, 2, 2, 2, 2, 2, 2]
    assert caplog.text.count("The MQTT sensors are not being published") == 1


@pytest.mark.anyio
async def test_a_link_lost_while_the_sensors_wait_is_replaced_at_once(parts: Parts) -> None:
    broker = FakeBroker()
    broker.denied = ("homeassistant/",)

    def lose() -> None:
        broker.links[-1].lost = "the connection was lost"

    await run(parts, broker, lose, nothing)
    assert len(broker.links) == 2


@pytest.mark.anyio
async def test_a_callback_counts_without_waiting_for_the_save_of_the_one_before(
    parts: Parts,
) -> None:
    other = TOKEN[:-1] + "z"
    broker = FakeBroker()
    saves = {TOKEN: asyncio.Event(), other: asyncio.Event()}
    taken: list[str] = []
    seen: list[tuple[list[str], bool, bool]] = []

    async def take(token: str, payload: bytes) -> bool:
        taken.append(token)
        await saves[token].wait()
        return True

    def call() -> None:
        broker.links[-1].call(TOKEN, SUCCEEDED)
        broker.links[-1].call(other, SUCCEEDED)

    def look() -> None:
        cleared = [t for t, p in broker.log if p == ""]
        seen.append((list(taken), CALLED in cleared, CALLED[:-1] + "z" in cleared))

    def second() -> None:
        look()
        saves[other].set()

    def first() -> None:
        look()
        saves[TOKEN].set()

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(call, second, first, look))
    publisher.take = take
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    # Both at once, and each cleared by its own save.
    both = [TOKEN, other]
    assert seen == [(both, False, False), (both, False, True), (both, True, True)]


@pytest.mark.anyio
async def test_a_topic_is_not_cleared_while_a_later_message_there_is_being_saved(
    parts: Parts,
) -> None:
    broker = FakeBroker()
    saving, saved = asyncio.Event(), asyncio.Event()
    cleared: list[int] = []
    taken: list[bytes] = []

    async def take(token: str, payload: bytes) -> bool:
        taken.append(payload)
        await (saving if payload == b"not json" else saved).wait()
        return True

    def count() -> None:
        cleared.append(broker.log.count((CALLED, "")))

    def correct() -> None:
        # The correction comes, and only then is the first message done with.
        broker.links[-1].calls.append((TOKEN, SUCCEEDED))
        saving.set()

    def done() -> None:
        count()
        saved.set()

    steps = Steps(lambda: broker.links[-1].call(TOKEN, b"not json"), correct, done, count)
    publisher = Publisher(parts.sensors, broker.connect, sleep=steps)
    publisher.take = take
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert taken == [b"not json", SUCCEEDED] and cleared == [0, 1]


@pytest.mark.anyio
async def test_a_callback_that_is_not_saved_stays_in_the_broker_for_a_restart(
    parts: Parts,
) -> None:
    broker = FakeBroker()
    broker.retained[CALLED] = SUCCEEDED.decode()

    async def take(token: str, payload: bytes) -> bool:
        return False

    publisher = Publisher(
        parts.sensors,
        broker.connect,
        sleep=Steps(lambda: broker.links[-1].call(TOKEN, SUCCEEDED), nothing),
    )
    publisher.take = take
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert CALLED in broker.retained


@pytest.mark.anyio
async def test_a_stop_lets_a_save_finish_and_does_not_wait_for_one_that_hangs(
    parts: Parts, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mqtt, "CLOSE_SECONDS", 0.2)
    other = TOKEN[:-1] + "z"
    broker = FakeBroker()

    async def take(token: str, payload: bytes) -> bool:
        await asyncio.sleep(0.05 if token == TOKEN else 60)
        return True

    def call() -> None:
        broker.links[-1].call(TOKEN, SUCCEEDED)
        broker.links[-1].call(other, SUCCEEDED)

    publisher = Publisher(parts.sensors, broker.connect, sleep=Steps(call))
    publisher.take = take
    async with asyncio.timeout(5):
        with pytest.raises(asyncio.CancelledError):
            await publisher.run()
    assert (CALLED, "") in broker.log and (CALLED[:-1] + "z", "") not in broker.log
    assert broker.log[-1] == (STATUS, "offline")


@pytest.mark.anyio
async def test_callbacks_that_stop_coming_are_noticed_though_the_link_lasts(
    parts: Parts, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mqtt, "RECHECK_SECONDS", 0)
    broker = FakeBroker()
    seen: list[bool] = []
    publisher = Publisher(parts.sensors, broker.connect)

    def denied() -> None:
        seen.append(publisher.hears)
        # Asked for once, however often it is looked at: each time would have the broker
        # send again all that it keeps there.
        assert broker.links[0].asked.count(("stormhook/callback/+",)) == 1
        broker.denied = ("stormhook/callback/",)

    publisher._sleep = Steps(denied, lambda: seen.append(publisher.hears))
    with pytest.raises(asyncio.CancelledError):
        await publisher.run()
    assert seen == [True, False] and len(broker.links) == 1
    assert caplog.text.count("callbacks over MQTT will not arrive") == 1
