"""Command line entry point: `stormhook` or `python -m stormhook`."""

import argparse
import contextlib
import logging
import smtplib
import socket
import ssl
import sys
from datetime import UTC, datetime
from pathlib import Path

import uvicorn

from stormhook import __version__, config, forecast_poller, mail, md_poller, spc_poller
from stormhook.app import create_app, redact_access_log
from stormhook.callbacks import CallbackKeyError
from stormhook.forecast_poller import ForecastPoller
from stormhook.md_poller import SpcMdPoller
from stormhook.poller import AlertsPoller
from stormhook.service import Service
from stormhook.spc_poller import SpcOutlookPoller

# Not 5001, which readerboard uses and which is likely to be on the same Pi.
DEFAULT_PORT = 5002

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
        description="Watch NWS alerts and forecasts for the configured point and serve "
        "stormhook's HTTP interface.",
    )
    parser.add_argument("--version", action="version", version=f"stormhook {__version__}")
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="address to listen on (default: %(default)s; the container uses 0.0.0.0)",
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help="port to listen on (default: %(default)s)"
    )
    parser.add_argument(
        "--data-dir",
        type=_directory,
        default=Path(),
        help=(
            f"directory holding {config.CONFIG_FILE}, {config.SECRETS_FILE} and the alert "
            "state, none of which need exist yet (default: the current directory; the "
            "container uses /data)"
        ),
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


def main(argv: list[str] | None = None) -> None:
    """Parse the command line, load the configuration and serve in the foreground."""
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(message)s")
    try:
        settings = load_settings(args.data_dir)
    except config.ConfigError as e:
        # The message names the file and the setting, never a value.
        sys.exit(f"stormhook: {e}")
    if args.test_email:
        sys.exit(send_test_email(settings))
    stopped = False

    def stop() -> None:
        nonlocal stopped
        stopped = True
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
        service = make_service(settings, args.data_dir)
    except CallbackKeyError as e:
        # The message names the file, never a key.
        sys.exit(f"stormhook: {e}")
    app = create_app(service, on_stop=stop, needs_polling=needs_polling)
    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=args.port))
    # After the Config, which sets up uvicorn's loggers.
    redact_access_log()
    # uvicorn.run catches this after its graceful shutdown; Server.run does not.
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    if stopped:
        # An error exit, so a restart policy (Docker's included) starts it again.
        sys.exit("stormhook: polling stopped; exiting so it can be restarted")
    if not server.started:
        # As uvicorn.run checks: a server that never served must not end as if it had.
        # uvicorn exits on its own for the failures known; this is the backstop.
        sys.exit("stormhook: the server did not start")


def make_service(settings: config.Settings, directory: Path) -> Service | None:
    """Build the service with its pollers, or say why there is none.

    NWS alerts are always polled, and the NWS forecast, SPC outlooks and SPC
    mesoscale discussions while an
    enabled trigger reads them, or while their saved state holds something to finish
    for a trigger that no longer does. No source is polled without both a location and
    a contact address. The service sends the failure email if email is set up. A
    ``callback.key`` that cannot be used raises
    :class:`stormhook.callbacks.CallbackKeyError`.
    """
    if settings.secrets.location is None or settings.secrets.contact is None:
        log.warning("Not polling any source until a location and a contact address are set")
        return None
    service = Service(settings, directory, mailer=make_mailer(settings))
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
    log.info("Polling %s", ", ".join(source.source for source in service.sources))
    return service


def make_mailer(settings: config.Settings) -> mail.Mailer | None:
    """Build the failure email's sender, or None if email is not set up."""
    server, account = settings.config.email, settings.secrets.email
    if server is None or account is None:
        return None
    return mail.Mailer(server, account)


# What to check, by the error a test email ended with. Anything else is named by its
# type alone, as every error here is: the text can quote the server's reply.
_HINTS: tuple[tuple[type[BaseException], str], ...] = (
    (smtplib.SMTPAuthenticationError, "the server refused the username or password"),
    (smtplib.SMTPNotSupportedError, "the server does not offer what the security setting asks"),
    (smtplib.SMTPRecipientsRefused, "the server refused the to address"),
    (smtplib.SMTPSenderRefused, "the server refused the from address"),
    (ssl.SSLCertVerificationError, "the server's certificate could not be verified"),
    (ssl.SSLError, "TLS failed; check the port and the security setting"),
    (socket.gaierror, "the server's name could not be found"),
    (TimeoutError, "the server did not answer in time"),
    (ConnectionError, "the server could not be reached"),
)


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
        hint = next((h for t, h in _HINTS if isinstance(e, t)), None)
        if getattr(e, "smtp_code", None) == 530:
            # Refused for want of a login, whatever command it came at.
            hint = "the server needs a login; set username and password"
        return f"stormhook: could not send the test email ({type(e).__name__})" + (
            f": {hint}" if hint else ""
        )
    print("Sent a test email to the address in secrets.toml.")
    return 0


if __name__ == "__main__":
    main()
