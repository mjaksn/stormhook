"""The settings page's test email: one at a time, with its outcome kept to show.

It sends with the saved settings, through the same send as the failure email, on a
thread nothing waits for at exit. It is not a report: it is never batched, never
counted in ``failed_emails`` and never written to the delivery history.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Literal

from stormhook import mail
from stormhook.config import EmailAccount, SmtpServer

log = logging.getLogger("stormhook.ui")

type State = Literal["sending", "sent", "failed"]


class EmailTest:
    """One test email at a time, and how the last one went."""

    def __init__(self, *, send: mail.SendEmail | None = None) -> None:
        """Send with ``send``, or with :func:`stormhook.mail.send` looked up at each send."""
        self._send = send
        self._task: asyncio.Task[None] | None = None
        self.state: State | None = None
        self.message = ""

    def start(self, server: SmtpServer, account: EmailAccount) -> bool:
        """Start sending one test email; return False while one is still sending."""
        if self.state == "sending":
            return False
        self.state = "sending"
        self.message = "Sending…"
        self._task = asyncio.create_task(self._run(server, account))
        return True

    async def wait(self) -> None:
        """Wait until the test now sending ends; return at once if none is."""
        if self._task is not None:
            await asyncio.shield(self._task)

    async def aclose(self) -> None:
        """Stop waiting on a send. Its thread is left to end by itself."""
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def _run(self, server: SmtpServer, account: EmailAccount) -> None:
        try:
            message = mail.compose([], account, now=datetime.now(UTC), test=True)
            await mail.send_detached(self._send or mail.send, message, server, account)
        except Exception as e:
            hint = mail.failure_hint(e)
            self.state = "failed"
            self.message = f"Not sent ({type(e).__name__})" + (f": {hint}." if hint else ".")
            # The type alone: the text can quote the server's reply, and an address in it.
            log.warning("A test email from the settings page was not sent (%s)", type(e).__name__)
            return
        self.state = "sent"
        self.message = "Sent. Check the inbox of the To address."
        log.info("A test email was sent from the settings page")
