"""The notifications stormhook makes in Home Assistant about its own health."""

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from test_delivery import CONFIG_TOML, SECRETS_TOML

from stormhook import config, mail, notifications
from stormhook.app import create_app
from stormhook.notifications import Notifier
from stormhook.service import Service, Source

TOKEN = "made-up-supervisor-token"
NOW = datetime(2026, 12, 5, 21, tzinfo=UTC)
CREATE = "http://supervisor/core/api/services/persistent_notification/create"
DISMISS = "http://supervisor/core/api/services/persistent_notification/dismiss"
STALE = (
    "No successful fetch of NWS alerts for over 10 minutes. Until they are current again,"
    " weather they cover may go unreported."
)
ABOUT = mail.About("tornado", "Tornado warning", "started", "Tornado Warning", "ha")


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class HomeAssistantStub:
    """A stand-in for Home Assistant's API as the Supervisor passes it on."""

    def __init__(self) -> None:
        """Take every call, until told to answer otherwise."""
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.requests: list[httpx2.Request] = []
        # What to answer the next requests with: a status, or an error to raise.
        self.answers: list[int | type[httpx2.RequestError]] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else 200
        if not isinstance(answer, int):
            # Text that quotes the token, as nothing should: none of it is logged.
            raise answer(f"refused with {TOKEN}", request=request)
        if answer == 200:
            self.calls.append((str(request.url), json.loads(request.content)))
        return httpx2.Response(answer, json=[])

    def about(self, notification: str) -> list[tuple[str, dict[str, Any]]]:
        """Return the calls made for one notification, in order."""
        return [call for call in self.calls if call[1]["notification_id"] == notification]


@dataclass
class Stub:
    """A source that says only what the notifier asks of one."""

    source: str
    trouble: str | None = None
    sound: bool = False


def notifier_for(
    home_assistant: HomeAssistantStub, *sources: Stub, ticks: list[float] | None = None
) -> Notifier:
    notifier = Notifier(
        TOKEN,
        transport=httpx2.MockTransport(home_assistant),
        monotonic=lambda: ticks[0] if ticks else 0.0,
    )
    notifier.sources = lambda: cast(list[Source], list(sources))
    return notifier


def created(notification: str, message: str) -> tuple[str, dict[str, Any]]:
    return (
        CREATE,
        {"message": message, "title": "Stormhook Issue", "notification_id": notification},
    )


def dismissed(notification: str) -> tuple[str, dict[str, Any]]:
    return (DISMISS, {"notification_id": notification})


ALERTS = "stormhook.nws.alerts.problem"
CALLBACK = "stormhook.callback.tornado.problem"
DISCUSSIONS = "stormhook.spc.md.problem"


@pytest.mark.anyio
async def test_a_stale_source_is_a_notification_in_home_assistant() -> None:
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    assert await notifier.tick()
    assert home_assistant.about(ALERTS) == [created(ALERTS, STALE)]
    assert {r.headers["authorization"] for r in home_assistant.requests} == {f"Bearer {TOKEN}"}
    assert notifier.working is True
    await notifier.aclose()


@pytest.mark.anyio
async def test_it_is_dismissed_once_the_source_is_read_again() -> None:
    home_assistant = HomeAssistantStub()
    alerts = Stub("nws.alerts", trouble=STALE)
    notifier = notifier_for(home_assistant, alerts)
    await notifier.tick()
    alerts.trouble, alerts.sound = None, True
    await notifier.tick()
    assert home_assistant.about(ALERTS) == [created(ALERTS, STALE), dismissed(ALERTS)]
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_source_not_read_since_the_start_is_left_as_it_is() -> None:
    # A notification from before a restart may be up, and the source may still be failing:
    # dismissing it now would be an all-clear nobody can give yet.
    home_assistant = HomeAssistantStub()
    alerts = Stub("nws.alerts")
    notifier = notifier_for(home_assistant, alerts)
    await notifier.tick()
    assert home_assistant.about(ALERTS) == []
    alerts.sound = True
    await notifier.tick()
    assert home_assistant.about(ALERTS) == [dismissed(ALERTS)]
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_source_no_longer_stale_but_not_read_whole_is_not_said_to_be_stale_again() -> None:
    # The list of discussions is fetched again, and one text in it is not read yet. What
    # was said is left up, since not all is well, but it is not true enough to repeat.
    home_assistant = HomeAssistantStub()
    ticks = [0.0]
    discussions = Stub("spc.md", trouble="No successful fetch.")
    notifier = notifier_for(home_assistant, discussions, ticks=ticks)
    await notifier.tick()
    said = [created(DISCUSSIONS, "No successful fetch.")]
    discussions.trouble = None
    for ticks[0] in (5.0, notifications.REPEAT_SECONDS, 2 * notifications.REPEAT_SECONDS):
        assert await notifier.tick()
    assert home_assistant.about(DISCUSSIONS) == said
    # Read whole, it is dismissed as ever.
    discussions.sound = True
    await notifier.tick()
    assert home_assistant.about(DISCUSSIONS) == [*said, dismissed(DISCUSSIONS)]
    await notifier.aclose()


@pytest.mark.anyio
async def test_one_home_assistant_did_not_take_is_dropped_once_it_is_no_longer_true() -> None:
    home_assistant = HomeAssistantStub()
    home_assistant.answers = [httpx2.ConnectError]
    discussions = Stub("spc.md", trouble="No successful fetch.")
    notifier = notifier_for(home_assistant, discussions)
    assert not await notifier.tick()
    discussions.trouble = None
    await notifier.tick()
    assert home_assistant.about(DISCUSSIONS) == []
    await notifier.aclose()


@pytest.mark.anyio
async def test_what_was_left_for_a_source_nothing_polls_now_is_dismissed_once() -> None:
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant, Stub("nws.alerts", sound=True))
    await notifier.tick()
    await notifier.tick()
    assert home_assistant.calls == [
        dismissed("stormhook.nws.alerts.problem"),
        dismissed("stormhook.nws.forecast.problem"),
        dismissed("stormhook.spc.md.problem"),
        dismissed("stormhook.spc.outlook.problem"),
    ]
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_stale_source_is_said_again_only_every_ten_minutes() -> None:
    # Home Assistant may not keep a notification across its own restart.
    home_assistant = HomeAssistantStub()
    ticks = [0.0]
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE), ticks=ticks)
    await notifier.tick()
    ticks[0] = notifications.REPEAT_SECONDS - 1
    await notifier.tick()
    assert home_assistant.about(ALERTS) == [created(ALERTS, STALE)]
    ticks[0] = notifications.REPEAT_SECONDS
    await notifier.tick()
    assert home_assistant.about(ALERTS) == [created(ALERTS, STALE)] * 2
    # A dismissal is said once: the person may have made a notification of their own since.
    assert len(home_assistant.about("stormhook.spc.md.problem")) == 1
    await notifier.aclose()


@pytest.mark.anyio
async def test_more_gone_unread_replaces_the_notification() -> None:
    home_assistant = HomeAssistantStub()
    outlook = Stub("spc.outlook", trouble="The tornado probabilities have not been read.")
    notifier = notifier_for(home_assistant, outlook)
    await notifier.tick()
    outlook.trouble = "The tornado and hail probabilities have not been read."
    await notifier.tick()
    said = [call[1]["message"] for call in home_assistant.about("stormhook.spc.outlook.problem")]
    assert said == [
        "The tornado probabilities have not been read.",
        "The tornado and hail probabilities have not been read.",
    ]
    await notifier.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize("answer", [500, 401, httpx2.ConnectError])
async def test_what_home_assistant_does_not_take_is_tried_again(
    answer: int | type[httpx2.RequestError], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    home_assistant = HomeAssistantStub()
    home_assistant.answers = [answer, answer]
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    assert not await notifier.tick()
    assert not await notifier.tick()
    assert notifier.working is False and home_assistant.calls == []
    assert await notifier.tick()
    assert notifier.working is True
    assert home_assistant.about(ALERTS) == [created(ALERTS, STALE)]
    said = [r.getMessage() for r in caplog.records if r.name == "stormhook.notifications"]
    reason = answer if isinstance(answer, int) else answer.__name__
    # Said once, not at every try, and by the error's type: its text can quote anything.
    assert said == [
        f"Home Assistant did not take a notification ({reason}); trying again",
        "Home Assistant takes notifications again",
    ]
    assert TOKEN not in caplog.text
    await notifier.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "event",
    [
        mail.callback_missed(ABOUT, at=NOW),
        mail.callback_failed(ABOUT, "the siren did not answer", at=NOW),
        mail.delivery_failed(ABOUT, "timed out", at=NOW),
    ],
)
async def test_an_automation_not_confirmed_is_a_notification_that_stays(event: mail.Event) -> None:
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant, Stub("nws.alerts", sound=True))
    notifier.report(event)
    await notifier.tick()
    ((url, said),) = home_assistant.about(CALLBACK)
    assert url == CREATE and said["title"] == "Stormhook Issue"
    assert said["message"].startswith(
        "Trigger Tornado warning reported started for Tornado Warning to target ha."
    )
    # stormhook never takes it down, and does not put it back once the person has.
    for _ in range(3):
        await notifier.tick()
    assert len(home_assistant.about(CALLBACK)) == 1
    await notifier.aclose()


@pytest.mark.anyio
async def test_the_same_thing_happening_again_is_said_again() -> None:
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant)
    notifier.report(mail.callback_missed(ABOUT, at=NOW))
    await notifier.tick()
    notifier.report(mail.callback_missed(ABOUT, at=NOW))
    await notifier.tick()
    assert len(home_assistant.about(CALLBACK)) == 2
    await notifier.aclose()


@pytest.mark.anyio
async def test_the_same_thing_happening_while_the_first_is_being_made_is_said_again() -> None:
    # Home Assistant shows the first before its answer is back, and somebody dismisses it.
    # Taken for said by that answer, the second would never be seen.
    home_assistant = HomeAssistantStub()
    again = [mail.callback_missed(ABOUT, at=NOW)]

    def answer(request: httpx2.Request) -> httpx2.Response:
        if CALLBACK in request.content.decode() and again:
            notifier.report(again.pop())
        return home_assistant(request)

    notifier = Notifier(TOKEN, transport=httpx2.MockTransport(answer), monotonic=lambda: 0.0)
    notifier.report(mail.callback_missed(ABOUT, at=NOW))
    await notifier.tick()
    assert len(home_assistant.about(CALLBACK)) == 1
    await notifier.tick()
    assert len(home_assistant.about(CALLBACK)) == 2
    # Twice for the two that happened, and no more.
    await notifier.tick()
    assert len(home_assistant.about(CALLBACK)) == 2
    await notifier.aclose()


@pytest.mark.anyio
async def test_one_made_while_home_assistant_was_away_is_made_when_it_is_back() -> None:
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant, Stub("nws.alerts"))
    await notifier.tick()
    home_assistant.calls.clear()
    home_assistant.answers = [httpx2.ConnectError]
    notifier.report(mail.delivery_failed(ABOUT, "refused", at=NOW))
    assert not await notifier.tick()
    assert await notifier.tick()
    assert [call[0] for call in home_assistant.about(CALLBACK)] == [CREATE]
    await notifier.aclose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    "event",
    [
        mail.stale("NWS alerts", 10, at=NOW),
        mail.current("NWS alerts", at=NOW, last=None),
        mail.callback_late(ABOUT, at=NOW),
    ],
)
async def test_other_events_make_no_notification_of_their_own(event: mail.Event) -> None:
    # A source's is made from what the source says now, and a late success from nothing.
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant)
    await notifier.tick()
    home_assistant.calls.clear()
    notifier.report(event)
    await notifier.tick()
    assert home_assistant.calls == []
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_message_is_plain_text_though_home_assistant_reads_markdown() -> None:
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant)
    reason = "see [here](http://example.com/x) <b>now</b> *or* `else` ![i](http://example.com/i)"
    notifier.report(mail.callback_failed(ABOUT, reason, at=NOW))
    await notifier.tick()
    ((_, said),) = home_assistant.about(CALLBACK)
    assert said["message"].endswith(
        r"see \[here\](http://example.com/x) \<b\>now\</b\> \*or\* \`else\`"
        r' !\[i\](http://example.com/i)"'
    )
    await notifier.aclose()


@pytest.mark.anyio
async def test_stopping_with_one_not_made_says_so(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="stormhook")
    home_assistant = HomeAssistantStub()
    home_assistant.answers = [503] * 9
    # The source's is not counted: the next start makes it again from what is stale then.
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    notifier.report(mail.callback_missed(ABOUT, at=NOW))
    await notifier.tick()
    await notifier.aclose()
    assert (
        "Stopping with 1 notification about an automation not made in Home Assistant" in caplog.text
    )
    assert "Tornado" not in caplog.text and TOKEN not in caplog.text


@pytest.mark.anyio
async def test_a_fault_in_one_round_does_not_end_the_rest(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The service stops everything when one of its tasks ends, so this one must not.
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    waits: list[float] = []
    rounds = iter([RuntimeError(f"about {TOKEN}"), None])

    async def tick() -> bool:
        fault = next(rounds, None)
        if fault is not None:
            raise fault
        return True

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            raise asyncio.CancelledError

    notifier.tick = tick  # type: ignore[method-assign]
    notifier._sleep = sleep
    with pytest.raises(asyncio.CancelledError):
        await notifier.run()
    assert waits == [notifications.RETRY_SECONDS, notifications.LOOK_SECONDS]
    assert "Notifications for Home Assistant failed (RuntimeError)" in caplog.text
    assert TOKEN not in caplog.text
    await notifier.aclose()


@pytest.mark.anyio
async def test_one_whose_answer_was_lost_is_still_dismissed() -> None:
    # Home Assistant may have made it, though stormhook never heard that it did.
    home_assistant = HomeAssistantStub()
    alerts = Stub("nws.alerts", sound=True)
    notifier = notifier_for(home_assistant, alerts)
    await notifier.tick()
    alerts.trouble, alerts.sound = STALE, False
    home_assistant.answers = [httpx2.ReadTimeout]
    assert not await notifier.tick()
    alerts.trouble, alerts.sound = None, True
    assert await notifier.tick()
    assert home_assistant.about(ALERTS) == [dismissed(ALERTS), dismissed(ALERTS)]
    assert notifier.working is True
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_reason_that_cannot_be_sent_as_written_is_still_told() -> None:
    # A receiver may say anything, such as half of a character. It goes as a question mark.
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    notifier.report(mail.callback_failed(ABOUT, "the siren \ud800 did not answer", at=NOW))
    assert await notifier.tick()
    ((_, said),) = home_assistant.about(CALLBACK)
    assert "the siren ? did not answer" in said["message"]
    assert home_assistant.about(ALERTS) == [created(ALERTS, STALE)]
    await notifier.aclose()


@pytest.mark.anyio
async def test_one_that_cannot_be_made_is_given_up_and_holds_up_no_other(
    caplog: pytest.LogCaptureFixture,
) -> None:
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    notifier.report(mail.callback_missed(ABOUT, at=NOW))
    tell = notifier._tell
    tried: list[str] = []

    async def faulty(notification: str, message: str | None) -> str | None:
        tried.append(notification)
        if notification.startswith("stormhook.callback."):
            raise ValueError(f"about {TOKEN}")
        return await tell(notification, message)

    notifier._tell = faulty  # type: ignore[method-assign]
    # The automation's sorts first, and a source's must still be made after it.
    assert not await notifier.tick()
    assert home_assistant.about(ALERTS) == [created(ALERTS, STALE)]
    # Home Assistant took the one it was asked to, which is all that this says.
    assert notifier.working is True
    await notifier.tick()
    assert tried.count(CALLBACK) == 1
    # Another one lost the same way is another line: it is gone for good as well.
    siren = mail.About("siren", "Siren", "started", "Tornado Warning", "ha")
    notifier.report(mail.callback_missed(siren, at=NOW))
    await notifier.tick()
    said = [r.getMessage() for r in caplog.records if r.name == "stormhook.notifications"]
    lost = "A notification for Home Assistant could not be made (ValueError); it is lost"
    assert said == [lost, lost]
    assert all(r.levelno == logging.ERROR for r in caplog.records)
    assert TOKEN not in caplog.text
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_dismissal_that_cannot_be_made_is_tried_again_and_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Left as done, Home Assistant would go on showing a source as stale that is read.
    home_assistant = HomeAssistantStub()
    alerts = Stub("nws.alerts", trouble=STALE)
    notifier = notifier_for(home_assistant, alerts, Stub("spc.md", trouble="Made up."))
    await notifier.tick()
    alerts.trouble, alerts.sound = None, True
    tell = notifier._tell
    faults = [ValueError(f"about {TOKEN}"), ValueError(f"about {TOKEN}")]

    async def faulty(notification: str, message: str | None) -> str | None:
        if notification == ALERTS and faults:
            raise faults.pop()
        return await tell(notification, message)

    notifier._tell = faulty  # type: ignore[method-assign]
    assert not await notifier.tick()
    assert not await notifier.tick()
    assert dismissed(ALERTS) not in home_assistant.calls
    assert await notifier.tick()
    assert home_assistant.about(ALERTS)[-1] == dismissed(ALERTS)
    said = [r.getMessage() for r in caplog.records if r.name == "stormhook.notifications"]
    assert said == [
        "A notification for Home Assistant could not be dismissed (ValueError); trying again"
    ]
    assert TOKEN not in caplog.text
    await notifier.aclose()


@pytest.mark.anyio
async def test_each_new_reason_is_logged_and_the_same_one_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    home_assistant = HomeAssistantStub()
    home_assistant.answers = [httpx2.ConnectError, httpx2.ConnectError, 401, 401]
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    for _ in range(4):
        assert not await notifier.tick()
    said = [r.getMessage() for r in caplog.records if r.name == "stormhook.notifications"]
    assert said == [
        "Home Assistant did not take a notification (ConnectError); trying again",
        "Home Assistant did not take a notification (401); trying again",
    ]
    await notifier.aclose()


@pytest.mark.anyio
async def test_one_about_an_automation_is_never_made_again_by_itself() -> None:
    # The person may have dismissed it, and nothing would ever end the repeats.
    home_assistant = HomeAssistantStub()
    ticks = [0.0]
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE), ticks=ticks)
    notifier.report(mail.callback_missed(ABOUT, at=NOW))
    await notifier.tick()
    ticks[0] = notifications.REPEAT_SECONDS
    await notifier.tick()
    # A source's is counted from when it was last said, not from the first time.
    ticks[0] = notifications.REPEAT_SECONDS + notifications.LOOK_SECONDS
    await notifier.tick()
    assert len(home_assistant.about(CALLBACK)) == 1
    assert len(home_assistant.about(ALERTS)) == 2
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_home_assistant_that_refuses_is_asked_again_after_the_longer_wait() -> None:
    home_assistant = HomeAssistantStub()
    home_assistant.answers = [503]
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            raise asyncio.CancelledError

    notifier._sleep = sleep
    with pytest.raises(asyncio.CancelledError):
        await notifier.run()
    assert waits == [notifications.RETRY_SECONDS, notifications.LOOK_SECONDS]
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_fault_in_a_round_shows_as_not_working_until_a_round_is_done_again(
    caplog: pytest.LogCaptureFixture,
) -> None:
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant)
    broken = [True]

    def sources() -> list[Source]:
        if broken[0]:
            raise RuntimeError(f"about {TOKEN}")
        return []

    notifier.sources = sources
    waits: list[float] = []
    seen: list[bool | None] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        seen.append(notifier.working)
        if len(waits) == 3:
            broken[0] = False
        if len(waits) == 4:
            raise asyncio.CancelledError

    notifier._sleep = sleep
    with pytest.raises(asyncio.CancelledError):
        await notifier.run()
    # Not working while the rounds fail, and working again once one is done. The fourth
    # round dismissed what nothing polls, and Home Assistant took that.
    assert seen == [False, False, False, True]
    assert waits == [notifications.RETRY_SECONDS] * 3 + [notifications.LOOK_SECONDS]
    assert caplog.text.count("Notifications for Home Assistant failed (RuntimeError)") == 1
    assert TOKEN not in caplog.text
    await notifier.aclose()


@pytest.mark.anyio
async def test_a_round_done_again_with_nothing_to_say_is_not_left_as_not_working() -> None:
    # Nothing is due for days at a time, so the next notification taken cannot be what
    # clears it.
    home_assistant = HomeAssistantStub()
    notifier = notifier_for(home_assistant, Stub("nws.alerts", trouble=STALE))
    await notifier.tick()
    assert notifier.working is True
    real, rounds = notifier.tick, [RuntimeError("made up"), None, None]

    async def tick() -> bool:
        fault = rounds.pop(0)
        if fault is not None:
            raise fault
        return await real()

    seen: list[bool | None] = []

    async def sleep(seconds: float) -> None:
        seen.append(notifier.working)
        if len(seen) == 3:
            raise asyncio.CancelledError

    notifier.tick = tick  # type: ignore[method-assign]
    notifier._sleep = sleep
    with pytest.raises(asyncio.CancelledError):
        await notifier.run()
    assert seen == [False, True, True]
    assert len(home_assistant.about(ALERTS)) == 1
    await notifier.aclose()


@pytest.mark.anyio
async def test_with_nothing_polled_what_was_said_of_a_source_is_dismissed() -> None:
    # No location or contact address, so no service: a notification from before is over.
    home_assistant = HomeAssistantStub()
    notifier = Notifier(TOKEN, transport=httpx2.MockTransport(home_assistant))
    app = create_app(None, notifier=notifier)
    async with app.router.lifespan_context(app):
        for _ in range(200):
            if len(home_assistant.calls) == len(notifications.SOURCES):
                break
            await asyncio.sleep(0.01)
    wanted = [dismissed(notifications.source_id(name)) for name in notifications.SOURCES]
    assert sorted(home_assistant.calls, key=str) == sorted(wanted, key=str)
    assert notifier._client.is_closed


# With the service


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    (tmp_path / config.CONFIG_FILE).write_text(CONFIG_TOML, encoding="utf-8")
    (tmp_path / config.SECRETS_FILE).write_text(SECRETS_TOML, encoding="utf-8")
    return tmp_path


class Reports:
    """A stand-in for the failure email: records what it is told."""

    def __init__(self) -> None:
        """Start with nothing reported."""
        self.events: list[mail.Event] = []
        self.clock: Any = None
        self.failed = 0

    def report(self, event: mail.Event) -> None:
        self.events.append(event)


@pytest.mark.anyio
@pytest.mark.parametrize("emailed", [True, False])
async def test_the_service_tells_home_assistant_what_it_emails_about_callbacks(
    data_dir: Path, emailed: bool
) -> None:
    home_assistant = HomeAssistantStub()
    notifier = Notifier(TOKEN, transport=httpx2.MockTransport(home_assistant))
    mailer = Reports() if emailed else None
    service = Service(
        config.load(data_dir),
        data_dir,
        callback_key=b"k" * 32,
        mailer=cast(mail.Mailer | None, mailer),
        notifier=notifier,
    )
    event = mail.callback_missed(ABOUT, at=NOW)
    assert service.callbacks.report is not None
    service.callbacks.report(event)
    await notifier.tick()
    assert len(home_assistant.about(CALLBACK)) == 1
    assert mailer is None or mailer.events == [event]
    await service.aclose()
    # The service closes what the notifier holds, so it can ask nothing more.
    assert notifier._client.is_closed


@pytest.mark.anyio
async def test_the_service_runs_the_notifier_over_its_own_sources(data_dir: Path) -> None:
    home_assistant = HomeAssistantStub()
    notifier = Notifier(TOKEN, transport=httpx2.MockTransport(home_assistant))
    service = Service(config.load(data_dir), data_dir, callback_key=b"k" * 32, notifier=notifier)

    class Stand(Stub):
        sender = None

        async def run(self) -> None:
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            return None

    service.sources.append(cast(Source, Stand("nws.alerts", trouble=STALE)))
    running = asyncio.create_task(service.run())
    for _ in range(500):
        if home_assistant.about(ALERTS):
            break
        await asyncio.sleep(0.01)
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    await service.aclose()
    assert home_assistant.about(ALERTS) == [created(ALERTS, STALE)]


def test_the_events_say_whose_automation_is_not_confirmed() -> None:
    assert mail.callback_missed(ABOUT, at=NOW).unconfirmed == "tornado"
    assert mail.callback_failed(ABOUT, None, at=NOW, late=True).unconfirmed == "tornado"
    assert mail.delivery_failed(ABOUT, "refused", at=NOW).unconfirmed == "tornado"
    assert mail.callback_late(ABOUT, at=NOW).unconfirmed is None
    assert mail.stale("NWS alerts", 10, at=NOW).unconfirmed is None


def test_no_notification_says_where_or_how_to_reach_anything() -> None:
    # The messages are the failure email's own, which tests/test_mail.py holds to the same.
    for secret in ("35.2226", "-97.4395", "webhook", "example.com", "192.0.2", "cb_"):
        for event in (
            mail.callback_missed(ABOUT, at=NOW),
            mail.delivery_failed(ABOUT, "refused", at=NOW),
            mail.stale("NWS alerts", 10, at=NOW),
        ):
            assert secret not in event.detail


@pytest.mark.anyio
async def test_a_shutdown_cancelled_while_it_waits_for_the_notifier_is_cancelled() -> None:
    stopping, closed = asyncio.Event(), asyncio.Event()

    class Slow:
        """A notifier still at work when it is told to stop."""

        async def run(self) -> None:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                stopping.set()
                await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()

    app = create_app(None, notifier=cast(Notifier, Slow()))
    up, stop = asyncio.Event(), asyncio.Event()

    async def serve() -> None:
        async with app.router.lifespan_context(app):
            up.set()
            await stop.wait()

    serving = asyncio.create_task(serve())
    await up.wait()
    # The notifier's task has to be under way to be at work.
    await asyncio.sleep(0)
    stop.set()
    await stopping.wait()
    serving.cancel()
    # Its own cancellation, and not taken for the notifier's. The client is closed first.
    with pytest.raises(asyncio.CancelledError):
        await serving
    assert closed.is_set()
