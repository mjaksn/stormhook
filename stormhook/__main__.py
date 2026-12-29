"""Command line entry point: `stormhook` or `python -m stormhook`."""

import argparse
import contextlib
import logging
import os
import secrets
import sys
from datetime import UTC, datetime
from pathlib import Path

import uvicorn

from stormhook import (
    DEFAULT_PORT,
    __version__,
    config,
    forecast_poller,
    logs,
    mail,
    md_poller,
    mqtt,
    spc_poller,
)
from stormhook.app import create_app, redact_access_log
from stormhook.callbacks import CallbackKeyError, load_key
from stormhook.forecast_poller import ForecastPoller
from stormhook.home_assistant import HomeAssistant, own_address
from stormhook.md_poller import SpcMdPoller
from stormhook.poller import AlertsPoller
from stormhook.sensors import Sensors
from stormhook.service import Service
from stormhook.spc_poller import SpcOutlookPoller
from stormhook.storage import remove_stale
from stormhook.ui import UiContext

log = logging.getLogger("stormhook")


def _directory(value: str) -> Path:
    path = Path(value)
    if not path.is_dir():
        # A mistyped path must not start as an empty first run.
        raise argparse.ArgumentTypeError(f"{value} is not a directory")
    return path


def build_parser() -> argparse.ArgumentParser:
    """Describe the command line."""
    parser = argparse.ArgumentParser(
        prog="stormhook",
        description="Watch public weather data for the configured point and serve "
        "stormhook's HTTP interface.",
    )
    parser.add_argument("--version", action="version", version=f"stormhook {__version__}")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to listen on (default: %(default)s; the app uses 0.0.0.0)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="port to listen on (default: %(default)s)"
    )
    parser.add_argument(
        "--data-dir",
        type=_directory,
        default=Path(),
        help=(
            f"directory holding {config.CONFIG_FILE}, {config.SECRETS_FILE} and stormhook's saved "
            "state, none of which need exist yet (default: the current directory; the "
            "app uses /data)"
        ),
    )
    parser.add_argument(
        "--home-assistant",
        action="store_true",
        help="taken for the app's start script and changes nothing: the settings pages "
        "always answer only Home Assistant's proxy, for an administrator",
    )
    parser.add_argument(
        "--test-email",
        action="store_true",
        help="send one test of the failure email with the saved settings, say whether it "
        "worked, and exit",
    )
    return parser


def load_settings(directory: Path) -> config.Settings:
    """Load the configuration and log what is missing, never what is set."""
    settings = config.load(directory)
    present = [n for n in (config.CONFIG_FILE, config.SECRETS_FILE) if (directory / n).exists()]
    if present:
        log.info("Read %s from %s", " and ".join(present), directory.resolve())
    else:
        log.info("No configuration in %s yet; starting with nothing set", directory.resolve())
    for problem in settings.problems():
        log.warning("%s", problem)
    return settings


def remove_leftovers(directory: Path) -> None:
    """Remove the temporary files earlier writes left, and log how many, never which."""
    try:
        removed, stuck = remove_stale(directory)
    except OSError as e:
        # Its text names the directory; its type says enough.
        log.warning(
            "Could not look for temporary files an earlier write left behind (%s)",
            type(e).__name__,
        )
        return
    if removed:
        log.info(
            "Removed %d temporary %s an earlier write left behind",
            removed,
            "file" if removed == 1 else "files",
        )
    if stuck:
        log.warning(
            "Could not remove %d temporary %s an earlier write left behind; each may "
            "hold a copy of what was being saved, secrets included",
            stuck,
            "file" if stuck == 1 else "files",
        )


def main(argv: list[str] | None = None) -> None:
    """Parse the command line, load the configuration and serve in the foreground.

    A save in the settings UI starts everything again with the new configuration, in
    this process: the server stops, the files are read again and a new service and
    server start.
    """
    args = build_parser().parse_args(argv)
    logs.set_up()
    try:
        settings = load_settings(args.data_dir)
    except config.ConfigError as e:
        # The message names the file and the setting, never a value.
        logs.stop(f"stormhook: {e}")
    if args.test_email:
        sys.exit(send_test_email(settings))
    # After the test email's exit: that runs beside a stormhook that is serving, whose
    # writes are not its to judge.
    remove_leftovers(args.data_dir)
    try:
        # Made at the first start, and looked at here so that one that cannot be read
        # stops stormhook whether or not anything polls yet.
        load_key(args.data_dir)
    except CallbackKeyError as e:
        # The message names the file, never a key.
        logs.stop(f"stormhook: {e}")
    home_assistant = HomeAssistant(
        os.environ.get("SUPERVISOR_TOKEN"), address=own_address(args.port)
    )
    if not home_assistant.has_token:
        # Failing quietly is the worst failure, and this takes away one way of saying so.
        log.warning(
            "Home Assistant gave stormhook no token, so it will show no notification when "
            "stormhook itself fails, and cannot say which MQTT broker it uses"
        )
    while True:
        if not serve(args, settings, home_assistant):
            return
        log.info("Starting again with the saved settings")
        try:
            settings = load_settings(args.data_dir)
        except config.ConfigError as e:
            logs.stop(f"stormhook: {e}")


def serve(
    args: argparse.Namespace, settings: config.Settings, home_assistant: HomeAssistant
) -> bool:
    """Serve until stopped; return True if the settings UI asked to start again."""
    stopped = False
    again = False

    def stop() -> None:
        nonlocal stopped
        stopped = True
        server.should_exit = True

    def restart() -> None:
        nonlocal again
        again = True
        server.should_exit = True

    needs_polling = any(
        isinstance(
            t,
            config.NwsAlertsTrigger
            | config.NwsForecastTrigger
            | config.SpcCategoricalTrigger
            | config.SpcProbabilityTrigger
            | config.SpcMdTrigger,
        )
        and t.enabled
        for t in settings.config.triggers
    )
    try:
        service = make_service(settings, args.data_dir, home_assistant)
    except CallbackKeyError as e:
        # The message names the file, never a key.
        logs.stop(f"stormhook: {e}")
    # With nothing polled there is no service to run a notifier, and what Home Assistant
    # still shows about a source from before is over.
    idle = home_assistant.notifier() if service is None else None
    ui = UiContext(
        data_dir=args.data_dir,
        home_assistant=home_assistant,
        restart=restart,
        boot=secrets.token_urlsafe(8),
        service=service,
        idle_notifier=idle,
    )
    app = create_app(service, on_stop=stop, needs_polling=needs_polling, ui=ui, notifier=idle)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host=args.host,
            port=args.port,
            # The pages answer by the address a request comes from, which no header
            # may change.
            proxy_headers=False,
            # The time before each of the server's own lines, as before stormhook's.
            log_config=logs.for_uvicorn(),
        )
    )
    # After the Config, which sets up uvicorn's loggers.
    redact_access_log()
    # uvicorn.run catches this after its graceful shutdown; Server.run does not.
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    if stopped:
        # An error exit, so Home Assistant's watchdog, where it is on, starts it again.
        logs.stop("stormhook: polling stopped; exiting so it can be restarted")
    if not server.started:
        # As uvicorn.run checks: a server that never served must not end as if it had.
        # uvicorn exits on its own for the failures known; this is the backstop.
        logs.stop("stormhook: the server did not start")
    return again


def make_service(
    settings: config.Settings, directory: Path, home_assistant: HomeAssistant | None = None
) -> Service | None:
    """Build the service with its pollers, or say why there is none.

    NWS alerts are always polled, and the NWS forecast, SPC outlooks and SPC mesoscale
    discussions while an enabled trigger reads them, or while their saved state holds
    something to finish for a trigger that no longer does. No source is polled without
    both a location and a contact address. The service sends the failure email if email
    is set up, publishes the sensors if an MQTT broker is, and in ``home_assistant``, the
    one the app runs in, shows a notification while stormhook is failing. A
    ``callback.key`` that cannot be used raises
    :class:`stormhook.callbacks.CallbackKeyError`.
    """
    if settings.secrets.location is None or settings.secrets.contact is None:
        log.warning("Not polling any source until a location and a contact address are set")
        return None
    service = Service(
        settings,
        directory,
        mailer=make_mailer(settings),
        notifier=home_assistant.notifier() if home_assistant is not None else None,
    )
    AlertsPoller(settings, directory, service=service)
    triggers = settings.config.triggers
    if forecast_poller.has_unfinished(directory, settings) or any(
        isinstance(t, config.NwsForecastTrigger) and t.enabled for t in triggers
    ):
        ForecastPoller(settings, directory, service=service)
    if spc_poller.has_unfinished(directory, settings) or any(
        isinstance(t, config.SpcCategoricalTrigger | config.SpcProbabilityTrigger) and t.enabled
        for t in triggers
    ):
        SpcOutlookPoller(settings, directory, service=service)
    if md_poller.has_unfinished(directory, settings) or any(
        isinstance(t, config.SpcMdTrigger) and t.enabled for t in triggers
    ):
        SpcMdPoller(settings, directory, service=service)
    service.publisher = make_publisher(service)
    log.info("Polling %s", ", ".join(source.source for source in service.sources))
    return service


def make_publisher(service: Service) -> mqtt.Publisher | None:
    """Build what publishes the sensors, or None if no MQTT broker is set."""
    broker, login = service.settings.config.mqtt, service.settings.secrets.mqtt
    if broker is None:
        return None
    sensors = Sensors(service, broker)
    return mqtt.Publisher(sensors, lambda: mqtt.PahoLink(broker, login, sensors.status))


def make_mailer(settings: config.Settings) -> mail.Mailer | None:
    """Build the failure email's sender, or None if email is not set up."""
    server, account = settings.config.email, settings.secrets.email
    if server is None or account is None:
        return None
    return mail.Mailer(server, account)


def send_test_email(settings: config.Settings, send: mail.SendEmail | None = None) -> int | str:
    """Send one test email; return 0, or the message to exit with.

    Neither address is printed: both are in ``secrets.toml``.
    """
    server, account = settings.config.email, settings.secrets.email
    if server is None or account is None:
        return (
            "stormhook: email is not set up; it needs [email] in both "
            f"{config.CONFIG_FILE} and {config.SECRETS_FILE}"
        )
    message = mail.compose([], account, now=datetime.now(UTC), test=True)
    try:
        (send or mail.send)(message, server, account)
    except Exception as e:
        hint = mail.failure_hint(e)
        return f"stormhook: could not send the test email ({type(e).__name__})" + (
            f": {hint}" if hint else ""
        )
    print("Sent a test email to the address in secrets.toml.")
    return 0


if __name__ == "__main__":
    main()
