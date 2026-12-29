"""The configuration: two TOML files the UI owns, read, validated and written back.

``config.toml`` holds nothing secret or personal and is safe to back up or share.
``secrets.toml`` holds target URLs, SMTP and MQTT credentials, the contact and email
addresses and the location. Each setting lives in exactly one of them, so a key in the
wrong file is an error rather than something to merge.

The two files are written one after the other, so a crash can leave them out of step.
The loader tolerates both ways that can happen: a URL for a target that no longer
exists is ignored and dropped on the next save, and a target with no URL is reported
by :meth:`Settings.problems` rather than refused. ``secrets.toml`` is written first,
so adding a target, the common case, can only ever leave the harmless one.

Nothing in this module may put a secret into an exception, a ``repr`` or a log line.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Self
from urllib.parse import urlsplit

import tomli_w
from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from stormhook.storage import read_bytes, write_atomic

CONFIG_FILE = "config.toml"
SECRETS_FILE = "secrets.toml"

Id = Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")]
"""A target or trigger id: lower case letters, digits and hyphens, as used in URLs."""

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Transition = Literal["started", "updated", "ended"]

# Whole string, with no whitespace and no control character. The contact address goes
# in an HTTP header, where a line break or a NUL would stop every request; whitespace
# is no part of an address, and is refused as a likely mistake.
_EMAIL = re.compile(r"[^@\s\x00-\x1f\x7f]+@[^@\s\x00-\x1f\x7f]+\.[^@\s\x00-\x1f\x7f]+")


class ConfigError(Exception):
    """A configuration file could not be read or is not valid.

    The message names the file and each problem's place in it, never the value found
    there, because the value may be a secret.
    """

    def __init__(self, file: str, problems: list[str]) -> None:
        """Record which file failed and why."""
        self.file = file
        self.problems = problems
        super().__init__(f"{file}: " + "; ".join(problems))


def _check_http_url(value: str, *, allow_path: bool) -> str:
    """Check that a URL is http or https with a host, and return it unchanged."""
    try:
        parts = urlsplit(value)
        host = parts.hostname
    except ValueError:
        # urllib's own messages quote the URL, credentials included.
        raise ValueError("is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("must be an http or https URL with a host")
    if parts.query or parts.fragment:
        raise ValueError("must not have a query or fragment")
    if not allow_path and parts.path not in ("", "/"):
        raise ValueError("must not have a path")
    return value


def _check_email(value: str) -> str:
    if not _EMAIL.fullmatch(value):
        raise ValueError("must be an email address")
    return value


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# config.toml


class Callbacks(_Model):
    """How receivers reach stormhook to call back, and how long it waits."""

    base_url: str | None = None
    timeout_seconds: int = Field(default=300, ge=30, le=86_400)

    @field_validator("base_url")
    @classmethod
    def _url(cls, value: str | None) -> str | None:
        return None if value is None else _check_http_url(value, allow_path=False)


class SmtpServer(_Model):
    """Where failure email is sent from. The credentials are in ``secrets.toml``."""

    smtp_host: Annotated[str, StringConstraints(min_length=1)]
    smtp_port: int = Field(default=587, ge=1, le=65_535)
    security: Literal["starttls", "tls", "none"] = "starttls"


# One word of a topic. Lower case, as it is also the sensors' ids in Home Assistant.
_TOPIC = r"[a-z0-9][a-z0-9_-]{0,62}"
# One or more levels, none of them a wildcard.
_PREFIX = r"[A-Za-z0-9_-]{1,63}(?:/[A-Za-z0-9_-]{1,63}){0,3}"


class MqttBroker(_Model):
    """The broker the triggers are published to as Home Assistant sensors.

    An automation can also call back through it, on a topic under ``callbacks``.
    The login is in ``secrets.toml``. ``topic`` is the first level of every topic
    stormhook publishes to, and names its device in Home Assistant, so two copies on one
    broker need different ones. ``discovery_prefix`` is where Home Assistant looks for
    new devices.
    """

    host: Annotated[str, StringConstraints(max_length=253)]
    port: int = Field(default=1883, ge=1, le=65_535)
    security: Literal["none", "tls"] = "none"
    topic: str = "stormhook"
    discovery_prefix: str = "homeassistant"

    @property
    def callbacks(self) -> str:
        """The topic callbacks come under, each on one named by its token."""
        return f"{self.topic}/callback"

    @field_validator("host")
    @classmethod
    def _host(cls, value: str) -> str:
        # One colon is a port written with the host; an IPv6 address has at least two.
        if not re.fullmatch(r"[^\s\x00-\x1f\x7f/@\[\]]+", value) or value.count(":") == 1:
            raise ValueError(
                "must be a host name or address alone, with no scheme, port or brackets"
            )
        return value

    @field_validator("topic")
    @classmethod
    def _topic(cls, value: str) -> str:
        if not re.fullmatch(_TOPIC, value):
            raise ValueError(
                "must be one word of up to 63 lower case letters, digits, hyphens and underscores"
            )
        return value

    @field_validator("discovery_prefix")
    @classmethod
    def _discovery_prefix(cls, value: str) -> str:
        if not re.fullmatch(_PREFIX, value):
            raise ValueError("must be letters, digits, hyphens and underscores, between slashes")
        return value

    @model_validator(mode="after")
    def _own_topic(self) -> Self:
        # Home Assistant says its own status on homeassistant/status unless told
        # otherwise, and other devices act on it.
        if self.topic in ("homeassistant", self.discovery_prefix.split("/")[0]):
            raise ValueError("topic must not be Home Assistant's own")
        return self


class Units(_Model):
    """Default units for values in payloads; US customary unless changed.

    Only ``temperature`` is used so far. ``speed`` and ``length`` are saved, but nothing
    reads them yet: alerts give gusts in mph and hail in inches.
    """

    temperature: Literal["F", "C"] = "F"
    speed: Literal["mph", "km/h", "kt"] = "mph"
    length: Literal["in", "mm"] = "in"


# The shortest limit for NWS alerts. Two failed fetches in a row put up to 165
# seconds between good ones (three waits of 30 seconds, each followed by a fetch of
# up to 25), which is a couple of dropped requests and not a stale source. A wait
# counts from the end of the request, so saving the state after a good one does not
# add to it while the save takes less than the wait.
NWS_ALERTS_MINUTES_MIN = 3
# The longest limit for any source: a week. Far past any use, and an integer too
# large for a float would pass and then fail every staleness check.
STALENESS_MINUTES_MAX = 7 * 24 * 60


class Staleness(_Model):
    """How long each source may go without being fetched and read whole before it is reported."""

    nws_alerts_minutes: int = Field(default=10, ge=NWS_ALERTS_MINUTES_MIN, le=STALENESS_MINUTES_MAX)
    nws_forecast_minutes: int = Field(default=180, ge=1, le=STALENESS_MINUTES_MAX)
    spc_outlook_minutes: int = Field(default=120, ge=1, le=STALENESS_MINUTES_MAX)
    spc_md_minutes: int = Field(default=30, ge=1, le=STALENESS_MINUTES_MAX)


class Target(_Model):
    """A webhook a trigger calls. Its URL is a secret and lives in ``secrets.toml``."""

    id: Id
    name: Name


class _Trigger(_Model):
    id: Id
    name: Name
    enabled: bool = True
    target: Id
    expect_callback: bool = False
    report: list[Transition] = Field(min_length=1)

    @field_validator("report")
    @classmethod
    def _no_repeats(cls, value: list[Transition]) -> list[Transition]:
        if len(set(value)) != len(value):
            raise ValueError("lists a transition more than once")
        return value


class NwsAlertsTrigger(_Trigger):
    """Fires on NWS alerts covering the location whose event is one of ``events``.

    The names are NWS event names, such as "Tornado Warning", matched ignoring case.
    """

    source: Literal["nws.alerts"]
    events: list[Name] = Field(min_length=1)


# How many conditions a trigger can have besides its own, under ``or``.
OTHER_CONDITIONS_MAX = 5


def _others() -> Any:
    """Return the field for a trigger's other conditions: ``or`` in the file, left out if empty.

    A trigger with one condition is then saved exactly as it was before there were more.
    """
    return Field(
        default_factory=list,
        alias="or",
        max_length=OTHER_CONDITIONS_MAX,
        exclude_if=lambda value: not value,
    )


OutlookDay = Literal["today", "tomorrow", "day_after_tomorrow"]
Level = Literal["TSTM", "MRGL", "SLGT", "ENH", "MDT", "HIGH"]


class SpcCategoricalCondition(_Model):
    """One more day and level for a categorical trigger: see its ``or``."""

    day: OutlookDay
    at_least: Level


class SpcCategoricalTrigger(_Trigger):
    """Fires when the SPC categorical outlook for a day reaches ``at_least``.

    Each condition under ``or`` is another day and level. A day's period starts for the
    trigger when it meets a condition on that day, and is then held to that day's. Once
    it meets none of those, a condition for the day it has become keeps it.
    """

    source: Literal["spc.outlook"]
    product: Literal["categorical"]
    day: OutlookDay
    at_least: Level
    or_: list[SpcCategoricalCondition] = _others()

    @property
    def conditions(self) -> list[SpcCategoricalTrigger | SpcCategoricalCondition]:
        """The trigger's own day and level, then each under ``or``."""
        return [self, *self.or_]


def _published(value: OutlookDay) -> OutlookDay:
    # The Day 3 outlook has a categorical and a combined severe probability,
    # but no tornado, wind or hail probability of its own.
    if value == "day_after_tomorrow":
        raise ValueError("SPC publishes no single-hazard probability for Day 3")
    return value


Hazard = Literal["tornado", "wind", "hail"]
HazardDay = Annotated[OutlookDay, AfterValidator(_published)]
Percent = Annotated[int, Field(ge=1, le=100)]


class SpcProbabilityCondition(_Model):
    """One more hazard, day and percent for a probability trigger: see its ``or``."""

    product: Hazard
    day: HazardDay
    at_least_percent: Percent
    require_conditional_intensity: bool = False


class SpcProbabilityTrigger(_Trigger):
    """Fires when one hazard's SPC probability for a day reaches ``at_least_percent``.

    With ``require_conditional_intensity`` it also needs the point to be inside a
    conditional intensity group (CIG1 or higher), drawn as hatching on SPC's maps.

    Each condition under ``or`` is another hazard, day and percent. A hazard's period
    starts for the trigger when it meets a condition on that hazard and day, and is then
    held to that hazard's and day's. Once it meets none of those, a condition on the
    hazard for the day it has become keeps it. Each period is an item of its own, so a
    tornado risk and a hail risk that both hold are reported separately.
    """

    source: Literal["spc.outlook"]
    product: Hazard
    day: HazardDay
    at_least_percent: Percent
    require_conditional_intensity: bool = False
    or_: list[SpcProbabilityCondition] = _others()

    @property
    def conditions(self) -> list[SpcProbabilityTrigger | SpcProbabilityCondition]:
        """The trigger's own hazard, day and percent, then each under ``or``."""
        return [self, *self.or_]


SpcOutlookTrigger = Annotated[
    SpcCategoricalTrigger | SpcProbabilityTrigger, Field(discriminator="product")
]


class SpcMdTrigger(_Trigger):
    """Fires while an SPC mesoscale discussion covers the location.

    With ``min_watch_probability_percent`` it needs the discussion to give at least
    that probability of a watch; one that gives none, such as one about a watch
    already in force, does not match.
    """

    source: Literal["spc.md"]
    min_watch_probability_percent: int | None = Field(default=None, ge=1, le=100)


Metric = Literal["min_temperature", "max_temperature"]
Degrees = Annotated[float | None, Field(allow_inf_nan=False)]
Hours = Annotated[int, Field(ge=1, le=168)]


def _one_threshold(condition: NwsForecastCondition | NwsForecastTrigger) -> None:
    if (condition.below is None) == (condition.above is None):
        raise ValueError("needs exactly one of below or above")


class NwsForecastCondition(_Model):
    """One more low or high for a forecast trigger: see its ``or``."""

    metric: Metric
    below: Degrees = None
    above: Degrees = None
    within_hours: Hours

    @model_validator(mode="after")
    def _threshold(self) -> Self:
        _one_threshold(self)
        return self


class NwsForecastTrigger(_Trigger):
    """Fires when the forecast crosses a threshold within the next ``within_hours``.

    Each condition under ``or`` is another low or high, threshold and window, in the
    trigger's one ``unit``. A day's low or high starts for the trigger when it meets a
    condition on its metric.
    """

    source: Literal["nws.forecast"]
    metric: Metric
    below: Degrees = None
    above: Degrees = None
    unit: Literal["F", "C"] | None = None
    within_hours: Hours
    or_: list[NwsForecastCondition] = _others()

    @model_validator(mode="after")
    def _threshold(self) -> Self:
        _one_threshold(self)
        return self

    @property
    def conditions(self) -> list[NwsForecastTrigger | NwsForecastCondition]:
        """The trigger's own metric, threshold and window, then each under ``or``."""
        return [self, *self.or_]


Trigger = Annotated[
    NwsAlertsTrigger | SpcOutlookTrigger | SpcMdTrigger | NwsForecastTrigger,
    Field(discriminator="source"),
]


class Config(_Model):
    """Everything in ``config.toml``."""

    callbacks: Callbacks = Field(default_factory=Callbacks)
    email: SmtpServer | None = None
    mqtt: MqttBroker | None = None
    units: Units = Field(default_factory=Units)
    staleness: Staleness = Field(default_factory=Staleness)
    targets: list[Target] = Field(default_factory=list)
    triggers: list[Trigger] = Field(default_factory=list)

    @model_validator(mode="after")
    def _consistent(self) -> Self:
        target_ids = [t.id for t in self.targets]
        trigger_ids = [t.id for t in self.triggers]
        for kind, ids in (("target", target_ids), ("trigger", trigger_ids)):
            repeated = sorted({i for i in ids if ids.count(i) > 1})
            if repeated:
                raise ValueError(f"{kind} id used more than once: {', '.join(repeated)}")
        for trigger in self.triggers:
            if trigger.target not in target_ids:
                raise ValueError(f"trigger {trigger.id} names unknown target {trigger.target}")
        reachable = self.callbacks.base_url is not None or self.mqtt is not None
        if not reachable and any(t.expect_callback for t in self.triggers):
            raise ValueError(
                "callbacks.base_url or [mqtt] is required when a trigger expects a callback"
            )
        return self


# secrets.toml


class Location(_Model):
    """The point watched. Personal data: it is the user's home."""

    latitude: float = Field(ge=-90, le=90, repr=False)
    longitude: float = Field(ge=-180, le=180, repr=False)


class Contact(_Model):
    """The address sent to sources that ask for one (the NWS API, in its User-Agent)."""

    email: str = Field(repr=False)

    @field_validator("email")
    @classmethod
    def _address(cls, value: str) -> str:
        # It travels in an HTTP header, which carries ASCII only; anything else would
        # stop every request before it was sent.
        if not value.isascii():
            raise ValueError("must be plain ASCII, since it is sent in an HTTP header")
        return _check_email(value)


class EmailAccount(_Model):
    """Who failure email goes to and the account it is sent with."""

    to: str = Field(repr=False)
    from_: str = Field(alias="from", repr=False)
    username: str | None = Field(default=None, repr=False)
    password: SecretStr | None = None

    @field_validator("to", "from_")
    @classmethod
    def _address(cls, value: str) -> str:
        return _check_email(value)

    @model_validator(mode="after")
    def _login(self) -> Self:
        # One without the other would skip the login, and a server that needs one
        # would refuse the email with an error that points somewhere else.
        if (self.username is None) != (self.password is None):
            raise ValueError("username and password go together: set both or neither")
        return self


class MqttLogin(_Model):
    """The account stormhook signs in to the MQTT broker with."""

    username: Annotated[str, StringConstraints(min_length=1)] | None = Field(
        default=None, repr=False
    )
    password: SecretStr | None = None

    @model_validator(mode="after")
    def _login(self) -> Self:
        if (self.username is None) != (self.password is None):
            raise ValueError("username and password go together: set both or neither")
        return self


class TargetSecret(_Model):
    """A target's URL. For Home Assistant the webhook id in it is the whole of its key."""

    url: SecretStr

    @field_validator("url")
    @classmethod
    def _url(cls, value: SecretStr) -> SecretStr:
        _check_http_url(value.get_secret_value(), allow_path=True)
        return value


class UiLogin(_Model):
    """The password hash of a stormhook that had a login of its own.

    Read so that settings copied from one still load. Nothing uses it, and
    :func:`stormhook.home_assistant.take_settings` leaves it out.
    """

    password_hash: SecretStr


class Secrets(_Model):
    """Everything in ``secrets.toml``."""

    location: Location | None = None
    contact: Contact | None = None
    email: EmailAccount | None = None
    mqtt: MqttLogin | None = None
    targets: dict[Id, TargetSecret] = Field(default_factory=dict)
    ui: UiLogin | None = None


# Both files together


@dataclass(frozen=True)
class Settings:
    """The two files, loaded and validated together."""

    config: Config
    secrets: Secrets

    def target_url(self, target_id: str) -> str | None:
        """Return a target's URL, or None if ``secrets.toml`` has none for it."""
        secret = self.secrets.targets.get(target_id)
        return None if secret is None else secret.url.get_secret_value()

    def polling_problems(self) -> list[str]:
        """Say what is missing without which nothing is polled at all."""
        found = []
        if self.secrets.location is None:
            found.append("No location is set.")
        if self.secrets.contact is None:
            found.append("No contact address is set; no source can be polled without one.")
        return found

    def problems(self) -> list[str]:
        """Say what stops stormhook working fully, in words fit for the UI.

        An empty list means nothing is missing. None of these stop the files loading:
        a first run has no files at all, and the UI is how they get filled in.
        """
        found = self.polling_problems()
        for target in self.config.targets:
            if target.id not in self.secrets.targets:
                found.append(f"Target {target.name} has no URL.")
        if self.config.triggers and (self.config.email is None or self.secrets.email is None):
            found.append(
                "Email is not set up, so stormhook cannot email you about its own failures: "
                "a stale source, a missed callback or a failed delivery for a trigger "
                "that expects one."
            )
            for trigger in self.config.triggers:
                if trigger.enabled and getattr(trigger, "expect_callback", False):
                    found.append(
                        f"Trigger {trigger.name} expects a callback, but without email a "
                        "missed one is not emailed. It shows in the log, in the delivery "
                        "history and in the missed callbacks count on the status page and in "
                        "/health, and as a notification in Home Assistant where stormhook can "
                        "make one."
                    )
        server, account = self.config.email, self.secrets.email
        if (
            server is not None
            and server.security == "none"
            and account is not None
            and account.username is not None
            and account.password is not None
        ):
            found.append(
                'Email uses security = "none" with a login, so the SMTP password would be '
                "sent unencrypted; use starttls or tls."
            )
        return found


def load(directory: Path) -> Settings:
    """Read and validate both files in ``directory``. A missing file counts as empty."""
    config = _validate(Config, CONFIG_FILE, _read(directory / CONFIG_FILE))
    secrets = _validate(Secrets, SECRETS_FILE, _read(directory / SECRETS_FILE))
    # A URL whose target is gone is what a crash between the two writes of a removal
    # leaves behind. It is dropped here, and so is not written back on the next save.
    known = {t.id for t in config.targets}
    kept = {k: v for k, v in secrets.targets.items() if k in known}
    return Settings(config=config, secrets=secrets.model_copy(update={"targets": kept}))


def save(directory: Path, settings: Settings) -> None:
    """Write both files, each atomically, ``secrets.toml`` first.

    URLs for targets that are not in the configuration are not written.
    """
    known = {t.id for t in settings.config.targets}
    secrets = settings.secrets.model_copy(
        update={"targets": {k: v for k, v in settings.secrets.targets.items() if k in known}}
    )
    write_atomic(directory / SECRETS_FILE, _dump(secrets), private=True)
    write_atomic(directory / CONFIG_FILE, _dump(settings.config), private=False)


def _read(path: Path) -> dict[str, Any]:
    try:
        text = read_bytes(path).decode("utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        # strerror only ("Permission denied"); the path is the caller's to state.
        raise ConfigError(
            path.name, [f"could not be read: {e.strerror or type(e).__name__}"]
        ) from None
    except UnicodeDecodeError:
        raise ConfigError(path.name, ["is not UTF-8 text"]) from None
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as e:
        # tomllib's messages give a position and the kind of mistake, not the text.
        raise ConfigError(path.name, [f"is not valid TOML: {e}"]) from None


def parse_config(data: Mapping[str, Any]) -> Config:
    """Validate ``config.toml``'s content, as :func:`load` does, raising :class:`ConfigError`."""
    return _validate(Config, CONFIG_FILE, data)


def parse_secrets(data: Mapping[str, Any]) -> Secrets:
    """Validate ``secrets.toml``'s content, as :func:`load` does, raising :class:`ConfigError`."""
    return _validate(Secrets, SECRETS_FILE, data)


def _validate[M: BaseModel](model: type[M], file: str, data: Mapping[str, Any]) -> M:
    try:
        return model.model_validate(data)
    except ValidationError as e:
        problems = []
        for error in e.errors(include_input=False, include_url=False):
            where = ".".join(str(part) for part in error["loc"]) or "(top level)"
            message = error["msg"]
            if error["type"] == "union_tag_invalid":
                # pydantic's message here quotes the unknown tag that was found.
                ctx = error.get("ctx", {})
                message = f"{ctx['discriminator']} must be one of {ctx['expected_tags']}"
            problems.append(f"{where}: {message}")
        raise ConfigError(file, problems) from None


def _dump(model: BaseModel) -> str:
    # Python mode, not JSON mode: JSON mode replaces every SecretStr with asterisks,
    # and saving that would overwrite the real secret.
    return tomli_w.dumps(plain(model.model_dump(by_alias=True, exclude_none=True)))


def plain(value: Any) -> Any:
    """Return dumped configuration with every secret in the clear, to write or change."""
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, dict):
        return {k: plain(v) for k, v in value.items()}
    if isinstance(value, list):
        return [plain(v) for v in value]
    return value
