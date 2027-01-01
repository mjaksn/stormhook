import ctypes
import os
import sys
import threading
from ctypes import wintypes
from pathlib import Path

import pytest

from stormhook import config
from stormhook.config import ConfigError, load, save

# Invented throughout: example.com hosts, made-up webhook ids, a password nobody uses.
WEBHOOK_ID = "stormhook-test-8c1e5b2f0a9d4c7e"
SMTP_PASSWORD = "correct-horse-battery-staple"

CONFIG_TOML = """
[callbacks]
base_url = "http://192.0.2.10:5002"
timeout_seconds = 300

[email]
smtp_host = "smtp.example.com"
smtp_port = 587
security = "starttls"

[units]
temperature = "F"

[[targets]]
id = "ha-tornado"
name = "Home Assistant: tornado automation"

[[targets]]
id = "ha-prep-reminders"
name = "Home Assistant: severe weather prep reminders"

[[targets]]
id = "ha-freeze"
name = "Home Assistant: freeze warning"

[[triggers]]
id = "tornado-warning"
name = "Tornado warning at home"
target = "ha-tornado"
expect_callback = true
report = ["started", "updated", "ended"]
source = "nws.alerts"
events = ["Tornado Warning"]

[[triggers]]
id = "severe-tomorrow"
name = "Enhanced risk or higher tomorrow"
target = "ha-prep-reminders"
report = ["started", "ended"]
source = "spc.outlook"
product = "categorical"
day = "tomorrow"
at_least = "ENH"

[[triggers]]
id = "freeze-24h"
name = "Freeze in the next 24 hours"
target = "ha-freeze"
report = ["started"]
source = "nws.forecast"
metric = "min_temperature"
below = 32
unit = "F"
within_hours = 24

[[triggers]]
id = "tornado-tomorrow"
name = "Ten percent tornado risk tomorrow, inside an intensity group"
target = "ha-prep-reminders"
report = ["started", "updated", "ended"]
source = "spc.outlook"
product = "tornado"
day = "tomorrow"
at_least_percent = 10
require_conditional_intensity = true

[[triggers]]
id = "md-watch-possible"
name = "Mesoscale discussion here, watch possible"
target = "ha-tornado"
report = ["started", "ended"]
source = "spc.md"
min_watch_probability_percent = 40
"""

SECRETS_TOML = f"""
[location]
latitude = 35.2226
longitude = -97.4395

[contact]
email = "someone@example.com"

[email]
to = "someone@example.com"
from = "stormhook@example.com"
username = "stormhook@example.com"
password = "{SMTP_PASSWORD}"

[targets.ha-tornado]
url = "http://homeassistant.example.com:8123/api/webhook/{WEBHOOK_ID}"

[targets.ha-prep-reminders]
url = "http://homeassistant.example.com:8123/api/webhook/prep-0000"

[targets.ha-freeze]
url = "http://homeassistant.example.com:8123/api/webhook/freeze-0000"
"""


def write(
    directory: Path, config_text: str = CONFIG_TOML, secrets_text: str = SECRETS_TOML
) -> Path:
    (directory / config.CONFIG_FILE).write_text(config_text, encoding="utf-8")
    (directory / config.SECRETS_FILE).write_text(secrets_text, encoding="utf-8")
    return directory


def error_for(directory: Path) -> ConfigError:
    with pytest.raises(ConfigError) as caught:
        load(directory)
    return caught.value


def test_no_files_is_a_valid_first_run(tmp_path: Path) -> None:
    settings = load(tmp_path)
    assert settings.config.triggers == []
    assert settings.problems() == [
        "No location is set.",
        "No contact address is set; no source can be polled without one.",
    ]


def test_the_full_example_loads_with_nothing_missing(tmp_path: Path) -> None:
    settings = load(write(tmp_path))
    assert [t.source for t in settings.config.triggers] == [
        "nws.alerts",
        "spc.outlook",
        "nws.forecast",
        "spc.outlook",
        "spc.md",
    ]
    url = settings.target_url("ha-tornado")
    assert url is not None
    assert url.endswith(WEBHOOK_ID)
    assert settings.secrets.email is not None
    assert settings.secrets.email.from_ == "stormhook@example.com"
    assert settings.problems() == []


def test_save_then_load_gives_back_the_same_settings(tmp_path: Path) -> None:
    original = load(write(tmp_path))
    out = tmp_path / "out"
    out.mkdir()
    save(out, original)
    again = load(out)
    assert again.config == original.config
    assert again.secrets == original.secrets
    assert again.target_url("ha-tornado") == original.target_url("ha-tornado")
    assert again.secrets.email is not None
    assert again.secrets.email.password is not None
    assert again.secrets.email.password.get_secret_value() == SMTP_PASSWORD


def test_save_writes_real_secrets_not_masks(tmp_path: Path) -> None:
    save(tmp_path, load(write(tmp_path)))
    written = (tmp_path / config.SECRETS_FILE).read_text(encoding="utf-8")
    assert SMTP_PASSWORD in written
    assert WEBHOOK_ID in written
    assert "*****" not in written
    assert 'from = "stormhook@example.com"' in written


def test_save_keeps_every_secret_out_of_config_toml(tmp_path: Path) -> None:
    save(tmp_path, load(write(tmp_path)))
    public = (tmp_path / config.CONFIG_FILE).read_text(encoding="utf-8")
    for private in (SMTP_PASSWORD, WEBHOOK_ID, "someone@example.com", "35.2226"):
        assert private not in public


def test_save_leaves_no_temporary_files(tmp_path: Path) -> None:
    save(tmp_path, load(write(tmp_path)))
    assert sorted(p.name for p in tmp_path.iterdir()) == [config.CONFIG_FILE, config.SECRETS_FILE]


def test_a_failed_save_leaves_the_old_file_and_no_temporary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write(tmp_path)
    settings = load(tmp_path)
    before = (tmp_path / config.SECRETS_FILE).read_bytes()

    def refuse(*args: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", refuse)
    with pytest.raises(OSError, match="disk full"):
        save(tmp_path, settings)
    assert (tmp_path / config.SECRETS_FILE).read_bytes() == before
    assert sorted(p.name for p in tmp_path.iterdir()) == [config.CONFIG_FILE, config.SECRETS_FILE]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_secrets_file_is_readable_by_its_owner_only(tmp_path: Path) -> None:
    save(tmp_path, load(write(tmp_path)))
    assert (tmp_path / config.SECRETS_FILE).stat().st_mode & 0o777 == 0o600


def test_errors_never_carry_a_secret_value(tmp_path: Path) -> None:
    bad = SECRETS_TOML.replace(
        f"/api/webhook/{WEBHOOK_ID}", f"/api/webhook/{WEBHOOK_ID}?leak=1"
    ).replace(
        f'password = "{SMTP_PASSWORD}"', f'password = "{SMTP_PASSWORD}"\nextra = "{SMTP_PASSWORD}"'
    )
    error = error_for(write(tmp_path, secrets_text=bad))
    assert error.file == config.SECRETS_FILE
    text = str(error)
    assert WEBHOOK_ID not in text
    assert SMTP_PASSWORD not in text
    assert "targets.ha-tornado.url" in text
    assert "email.extra" in text


def test_nothing_from_secrets_toml_is_in_repr(tmp_path: Path) -> None:
    text = repr(load(write(tmp_path)))
    for private in (WEBHOOK_ID, SMTP_PASSWORD, "someone@example.com", "stormhook@", "35.2226"):
        assert private not in text


# The second host holds a fullwidth number sign, which urllib refuses under NFKC.
@pytest.mark.parametrize(
    "host", ["[not-an-address-SECRETHOST]", "user:SECRETPASS@ho" + chr(0xFF03) + "st"]
)
def test_urllib_errors_do_not_leak_the_url(tmp_path: Path, host: str) -> None:
    text = SECRETS_TOML.replace("homeassistant.example.com:8123", host, 1)
    error = str(error_for(write(tmp_path, secrets_text=text)))
    assert "targets.ha-tornado.url" in error
    assert "SECRET" not in error


def test_a_first_run_saves_and_loads_empty_settings(tmp_path: Path) -> None:
    empty = load(tmp_path)
    save(tmp_path, empty)
    assert (tmp_path / config.SECRETS_FILE).exists()
    assert load(tmp_path) == empty


def test_a_secret_in_config_toml_is_refused(tmp_path: Path) -> None:
    misplaced = CONFIG_TOML.replace(
        'security = "starttls"', 'security = "starttls"\npassword = "x"'
    )
    error = error_for(write(tmp_path, config_text=misplaced))
    assert error.file == config.CONFIG_FILE
    assert "email.password" in str(error)


def test_invalid_toml_names_the_file(tmp_path: Path) -> None:
    error = error_for(write(tmp_path, secrets_text='[location\nlatitude = "'))
    assert error.file == config.SECRETS_FILE
    assert "not valid TOML" in str(error)


def test_base_url_is_kept_exactly_as_written(tmp_path: Path) -> None:
    settings = load(write(tmp_path))
    assert settings.config.callbacks.base_url == "http://192.0.2.10:5002"


@pytest.mark.parametrize(
    "base_url",
    ["ftp://192.0.2.10", "http://", "http://192.0.2.10:5002/?x=1", "http://192.0.2.10/callbacks"],
)
def test_bad_base_urls_are_refused(tmp_path: Path, base_url: str) -> None:
    text = CONFIG_TOML.replace("http://192.0.2.10:5002", base_url)
    assert "callbacks.base_url" in str(error_for(write(tmp_path, config_text=text)))


def test_a_trigger_must_name_a_known_target(tmp_path: Path) -> None:
    text = CONFIG_TOML.replace('target = "ha-freeze"', 'target = "nowhere"')
    assert "unknown target nowhere" in str(error_for(write(tmp_path, config_text=text)))


def test_ids_must_be_unique(tmp_path: Path) -> None:
    text = CONFIG_TOML.replace('id = "freeze-24h"', 'id = "tornado-warning"')
    assert "trigger id used more than once" in str(error_for(write(tmp_path, config_text=text)))


def test_a_callback_trigger_needs_a_way_to_call_back(tmp_path: Path) -> None:
    text = CONFIG_TOML.replace('base_url = "http://192.0.2.10:5002"\n', "")
    assert "base_url or [mqtt] is required" in str(error_for(write(tmp_path, config_text=text)))
    # Or a broker to call back through.
    broker = text + '\n[mqtt]\nhost = "192.0.2.30"\ntopic = "trial"\n'
    found = config.load(write(tmp_path, config_text=broker)).config.mqtt
    assert found is not None and found.callbacks == "trial/callback"


@pytest.mark.parametrize("report", ["[]", '["started", "started"]', '["begun"]'])
def test_report_must_be_distinct_known_transitions(tmp_path: Path, report: str) -> None:
    text = CONFIG_TOML.replace('report = ["started"]\n', f"report = {report}\n")
    assert "triggers.2" in str(error_for(write(tmp_path, config_text=text)))


@pytest.mark.parametrize("threshold", ["", "below = 32\nabove = 90"])
def test_a_forecast_trigger_needs_exactly_one_threshold(tmp_path: Path, threshold: str) -> None:
    text = CONFIG_TOML.replace("below = 32", threshold)
    assert "exactly one of below or above" in str(error_for(write(tmp_path, config_text=text)))


@pytest.mark.parametrize(
    ("old", "where"),
    [
        ('source = "nws.alerts"', "triggers.0: 'source' must be one of 'nws.alerts', "),
        ('product = "tornado"', "triggers.3.spc.outlook: 'product' must be one of "),
    ],
)
def test_an_unknown_kind_is_refused_without_echoing_it(
    tmp_path: Path, old: str, where: str
) -> None:
    text = CONFIG_TOML.replace(old, old.split("=")[0] + '= "lightning"')
    error = str(error_for(write(tmp_path, config_text=text)))
    assert where in error
    assert "lightning" not in error


def test_a_target_without_a_url_is_a_problem_not_an_error(tmp_path: Path) -> None:
    text = SECRETS_TOML.split("[targets.ha-freeze]")[0]
    settings = load(write(tmp_path, secrets_text=text))
    assert settings.target_url("ha-freeze") is None
    assert settings.problems() == ["Target Home Assistant: freeze warning has no URL."]


def test_a_url_without_a_target_is_ignored_and_not_saved(tmp_path: Path) -> None:
    text = (
        SECRETS_TOML
        + '\n[targets.gone]\nurl = "http://homeassistant.example.com/api/webhook/gone-0000"\n'
    )
    settings = load(write(tmp_path, secrets_text=text))
    assert settings.target_url("gone") is None
    save(tmp_path, settings)
    assert "gone-0000" not in (tmp_path / config.SECRETS_FILE).read_text(encoding="utf-8")


def test_triggers_without_email_is_a_problem(tmp_path: Path) -> None:
    text = SECRETS_TOML.split("[email]")[0] + "[targets" + SECRETS_TOML.split("[targets", 1)[1]
    settings = load(write(tmp_path, secrets_text=text))
    general, named = settings.problems()
    # It claims nothing of Home Assistant's notifications: whether stormhook can make
    # them is not in the files this is worked out from.
    assert general == (
        "Email is not set up, so stormhook cannot email you about its own failures: a stale"
        " source, a missed callback or a failed delivery for a trigger that expects one."
    )
    # And by name, for a trigger whose whole point is to hear about a miss.
    assert named == (
        "Trigger Tornado warning at home expects a callback, but without email a missed one"
        " is not emailed. It shows in the log, in the delivery history and in the missed"
        " callbacks count on the status page and in /health, and as a notification in Home"
        " Assistant where stormhook can make one."
    )


def test_a_login_without_tls_is_a_problem(tmp_path: Path) -> None:
    plain = CONFIG_TOML.replace('security = "starttls"', 'security = "none"', 1)
    problems = load(write(tmp_path, config_text=plain)).problems()
    assert problems == [
        'Email uses security = "none" with a login, so the SMTP password would be sent'
        " unencrypted; use starttls or tls."
    ]
    assert SMTP_PASSWORD not in problems[0]
    # A relay that takes no password has nothing to give away.
    no_login = SECRETS_TOML.replace(f'password = "{SMTP_PASSWORD}"\n', "", 1).replace(
        'username = "stormhook@example.com"\n', "", 1
    )
    assert load(write(tmp_path, config_text=plain, secrets_text=no_login)).problems() == []


@pytest.mark.parametrize("left", ["username", "password"])
def test_a_login_half_set_is_refused_by_name(tmp_path: Path, left: str) -> None:
    lines = {
        "username": 'username = "stormhook@example.com"\n',
        "password": f'password = "{SMTP_PASSWORD}"\n',
    }
    gone = "password" if left == "username" else "username"
    error = str(error_for(write(tmp_path, secrets_text=SECRETS_TOML.replace(lines[gone], "", 1))))
    assert "secrets.toml: email" in error
    assert "username and password go together" in error
    assert SMTP_PASSWORD not in error
    assert "stormhook@example.com" not in error


def test_a_bad_contact_address_is_refused(tmp_path: Path) -> None:
    text = SECRETS_TOML.replace('email = "someone@example.com"', 'email = "someone"', 1)
    assert "contact.email" in str(error_for(write(tmp_path, secrets_text=text)))


def test_the_spc_triggers_keep_their_settings(tmp_path: Path) -> None:
    triggers = {t.id: t for t in load(write(tmp_path)).config.triggers}
    tornado = triggers["tornado-tomorrow"]
    assert isinstance(tornado, config.SpcProbabilityTrigger)
    assert (tornado.product, tornado.at_least_percent) == ("tornado", 10)
    assert tornado.require_conditional_intensity
    md = triggers["md-watch-possible"]
    assert isinstance(md, config.SpcMdTrigger)
    assert md.min_watch_probability_percent == 40


def test_conditional_intensity_and_watch_probability_are_optional(tmp_path: Path) -> None:
    text = CONFIG_TOML.replace("require_conditional_intensity = true\n", "").replace(
        "min_watch_probability_percent = 40\n", ""
    )
    triggers = {t.id: t for t in load(write(tmp_path, config_text=text)).config.triggers}
    tornado = triggers["tornado-tomorrow"]
    md = triggers["md-watch-possible"]
    assert isinstance(tornado, config.SpcProbabilityTrigger)
    assert isinstance(md, config.SpcMdTrigger)
    assert not tornado.require_conditional_intensity
    assert md.min_watch_probability_percent is None


def test_no_single_hazard_probability_for_day_3(tmp_path: Path) -> None:
    text = CONFIG_TOML.replace(
        'day = "tomorrow"\nat_least_percent', 'day = "day_after_tomorrow"\nat_least_percent'
    )
    error = str(error_for(write(tmp_path, config_text=text)))
    assert "triggers.3" in error
    assert "no single-hazard probability for Day 3" in error


def test_the_categorical_outlook_still_covers_day_3(tmp_path: Path) -> None:
    text = CONFIG_TOML.replace(
        'day = "tomorrow"\nat_least = "ENH"', 'day = "day_after_tomorrow"\nat_least = "ENH"'
    )
    assert load(write(tmp_path, config_text=text)).problems() == []


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("at_least_percent = 10", "at_least_percent = 0"),
        ("at_least_percent = 10", "at_least_percent = 101"),
        ("at_least_percent = 10", 'at_least = "ENH"'),
        ('at_least = "ENH"', 'at_least = "ENH"\nat_least_percent = 15'),
        ("min_watch_probability_percent = 40", "min_watch_probability_percent = 0"),
        ("min_watch_probability_percent = 40", 'day = "today"'),
    ],
)
def test_spc_trigger_mistakes_are_refused(tmp_path: Path, old: str, new: str) -> None:
    assert CONFIG_TOML.count(old) == 1
    text = CONFIG_TOML.replace(old, new)
    assert "triggers." in str(error_for(write(tmp_path, config_text=text)))


def hold_exclusively(path: Path, seconds: float) -> threading.Timer:
    """Open ``path`` with no sharing, so nothing else can open it, and let go later."""
    # An if, not an assert: mypy skips the rest on Linux only for an if.
    if sys.platform != "win32":
        raise NotImplementedError
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    generic_read, open_existing = 0x80000000, 3
    handle = kernel32.CreateFileW(str(path), generic_read, 0, None, open_existing, 0, None)
    assert handle is not None and handle != ctypes.c_void_p(-1).value
    release = threading.Timer(seconds, kernel32.CloseHandle, [handle])
    release.start()
    return release


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows refuses to open a file")
def test_a_file_that_cannot_be_opened_for_a_moment_is_still_loaded(tmp_path: Path) -> None:
    write(tmp_path)
    # As Windows holds a file for the moment a save renames over it.
    release = hold_exclusively(tmp_path / config.SECRETS_FILE, 0.02)
    try:
        settings = load(tmp_path)
    finally:
        release.join()
    assert settings.target_url("ha-tornado") is not None


def test_an_unreadable_file_is_a_config_error(tmp_path: Path) -> None:
    # A directory in the file's place fails to read on every platform, as a
    # permission problem does on a bind mount.
    (tmp_path / config.SECRETS_FILE).mkdir()
    error = error_for(tmp_path)
    assert error.file == config.SECRETS_FILE
    assert "could not be read" in str(error)


def test_a_contact_address_must_be_ascii(tmp_path: Path) -> None:
    text = SECRETS_TOML.replace('email = "someone@example.com"', 'email = "josé@example.com"', 1)
    error = str(error_for(write(tmp_path, secrets_text=text)))
    assert "contact.email" in error
    assert "ASCII" in error


# TOML escapes, so the file itself stays plain text.
@pytest.mark.parametrize("bad", [r"someone@example.com\n", r"some\u0000one@example.com"])
def test_a_contact_address_with_a_control_character_is_refused(tmp_path: Path, bad: str) -> None:
    text = SECRETS_TOML.replace('email = "someone@example.com"', f'email = "{bad}"', 1)
    assert "contact.email" in str(error_for(write(tmp_path, secrets_text=text)))


# The MQTT broker


def mqtt_config(**changed: object) -> dict[str, object]:
    return {"mqtt": {"host": "192.0.2.30", **changed}}


def test_a_broker_needs_only_its_host() -> None:
    broker = config.parse_config(mqtt_config()).mqtt
    assert broker is not None
    assert (broker.host, broker.port, broker.security) == ("192.0.2.30", 1883, "none")
    assert (broker.topic, broker.discovery_prefix) == ("stormhook", "homeassistant")
    assert config.parse_config({}).mqtt is None


@pytest.mark.parametrize(
    "host",
    [
        "",
        "mqtt://broker",
        "broker:1883",
        "[2001:db8::30]",
        "user@broker",
        "bro ker",
        "broker/x",
        "bro\nker",
    ],
)
def test_a_broker_host_is_a_name_or_address_alone(host: str) -> None:
    with pytest.raises(ConfigError, match=r"mqtt\.host"):
        config.parse_config(mqtt_config(host=host))


@pytest.mark.parametrize("host", ["core-mosquitto", "broker.example.com", "2001:db8::30"])
def test_a_broker_host_can_be_a_name_or_either_kind_of_address(host: str) -> None:
    broker = config.parse_config(mqtt_config(host=host)).mqtt
    assert broker is not None and broker.host == host


@pytest.mark.parametrize(
    ("field", "value"),
    [
        # A wildcard, another level or a space would publish somewhere unexpected.
        ("topic", "storm/hook"),
        ("topic", "storm#"),
        ("topic", "+"),
        ("topic", ""),
        ("topic", "Storm hook"),
        ("topic", "storm\n"),
        ("discovery_prefix", "home/#"),
        ("discovery_prefix", "/homeassistant"),
        ("discovery_prefix", ""),
        ("discovery_prefix", "homeassistant\n"),
        ("security", "starttls"),
        ("port", 0),
    ],
)
def test_a_broker_setting_that_would_misplace_the_sensors_is_refused(
    field: str, value: object
) -> None:
    with pytest.raises(ConfigError, match=rf"mqtt\.{field}"):
        config.parse_config(mqtt_config(**{field: value}))


def test_a_broker_login_is_kept_out_of_reprs_and_survives_a_save(tmp_path: Path) -> None:
    settings = config.Settings(
        config.parse_config(mqtt_config()),
        config.parse_secrets({"mqtt": {"username": "storm-user", "password": "broker-secret"}}),
    )
    assert "storm-user" not in repr(settings) and "broker-secret" not in repr(settings)
    config.save(tmp_path, settings)
    loaded = config.load(tmp_path)
    assert loaded == settings
    assert "broker-secret" not in (tmp_path / config.CONFIG_FILE).read_text(encoding="utf-8")


def test_a_broker_login_needs_both_halves() -> None:
    for half in ({"username": "storm-user"}, {"password": "broker-secret"}):
        with pytest.raises(ConfigError, match="set both or neither") as e:
            config.parse_secrets({"mqtt": half})
        assert "storm-user" not in str(e.value) and "broker-secret" not in str(e.value)


def test_a_broker_without_a_login_section_has_none() -> None:
    assert config.parse_secrets({}).mqtt is None


@pytest.mark.parametrize(
    "names",
    [{"topic": "homeassistant"}, {"topic": "ha", "discovery_prefix": "ha/found"}],
)
def test_a_topic_cannot_be_home_assistants_own(names: dict[str, str]) -> None:
    # <topic>/status would be the one Home Assistant says its own status on.
    with pytest.raises(ConfigError, match="topic must not be Home Assistant's own"):
        config.parse_config(mqtt_config(**names))
