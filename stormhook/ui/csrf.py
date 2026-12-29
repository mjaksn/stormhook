"""The CSRF token every form carries.

Home Assistant signs people in, so the pages have no login of their own. A form that
changes anything still has to come from one of stormhook's own pages: it carries a
token, and the browser holds the same one in a cookie no other site can read.
"""

from __future__ import annotations

import hmac
import secrets

COOKIE = "stormhook_app_csrf"


def new_token() -> str:
    """Return a fresh token, for the cookie and every form beside it."""
    return secrets.token_urlsafe(24)


def matches(cookie: str | None, form: str | None) -> bool:
    """Say whether a form's token is the one its cookie carries."""
    # As bytes: compare_digest refuses a str that is not ASCII.
    return (
        bool(cookie)
        and bool(form)
        and hmac.compare_digest(str(cookie).encode("utf-8"), str(form).encode("utf-8"))
    )
