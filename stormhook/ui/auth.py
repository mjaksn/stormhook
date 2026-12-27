"""The UI's login: the password, the setup code, the session cookie and the CSRF token.

One local user. The password is hashed with :func:`hashlib.scrypt` and kept in
``secrets.toml``. Until one is set, the UI shows only the page that sets it, and that
page asks for a one-time setup code printed to the log at start, so whoever reaches
the port first on the LAN cannot claim it.

The session is a cookie signed with HMAC-SHA256. Its key is derived from
``callback.key``, so no new file is kept, and the signature also covers the stored
password hash, so setting a new password signs every older session out.

Nothing here logs a password, a hash, a code or a cookie.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field

# scrypt's cost: 16 MiB of memory and about a tenth of a second on a Raspberry Pi 3,
# which is enough for one user's login and small enough for the Pi.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_BYTES = 32
SALT_BYTES = 16
PASSWORD_MIN = 10
# More than anyone types, and a bound on the work one login can ask of scrypt.
PASSWORD_MAX = 256

SESSION_COOKIE = "stormhook_session"
CSRF_COOKIE = "stormhook_csrf"
# The Home Assistant app's, apart from that of a stormhook in Docker on the same machine:
# cookies go by the host and not by the port.
APP_CSRF_COOKIE = "stormhook_app_csrf"
SESSION_SECONDS = 7 * 24 * 60 * 60
_KEY_LABEL = b"stormhook ui session v1"

# Failed logins from one address before it must wait, from all addresses together
# before every one must, and the longest wait.
FREE_TRIES = 5
ALL_FREE_TRIES = 25
LONGEST_WAIT_SECONDS = 15 * 60
_ALL = "*"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    """Return the stored form of ``password``: scrypt, its cost, the salt and the hash."""
    salt = secrets.token_bytes(SALT_BYTES)
    digest = _scrypt(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=n,
        r=r,
        p=p,
        maxmem=256 * n * r,
        dklen=SCRYPT_BYTES,
    )


def check_password(password: str, stored: str) -> bool:
    """Say whether ``password`` matches ``stored``, the form :func:`hash_password` gives."""
    if len(password) > PASSWORD_MAX:
        return False
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        cost = int(n), int(r), int(p)
        expected = _unb64(digest)
        salt_bytes = _unb64(salt)
    except ValueError:
        return False
    # Bounded, with room above what hash_password writes, so a hand-edited file cannot
    # ask for hours of work or more memory than the Pi has.
    if scheme != "scrypt" or not (2 <= cost[0] <= 2**17 and 1 <= cost[1] <= 16 and cost[2] == 1):
        return False
    return hmac.compare_digest(_scrypt(password, salt_bytes, *cost), expected)


def password_problem(password: str, again: str) -> str | None:
    """Say what is wrong with a new password, or None if it can be set."""
    if password != again:
        return "The two passwords are not the same."
    if len(password) < PASSWORD_MIN:
        return f"The password needs at least {PASSWORD_MIN} characters."
    if len(password) > PASSWORD_MAX:
        return f"The password can have at most {PASSWORD_MAX} characters."
    return None


def session_key(callback_key: bytes) -> bytes:
    """Return the key sessions are signed with, derived from the callback key."""
    return hmac.new(callback_key, _KEY_LABEL, hashlib.sha256).digest()


def _sign(key: bytes, password_hash: str, payload: bytes) -> bytes:
    return hmac.new(key, password_hash.encode("utf-8") + b"\0" + payload, hashlib.sha256).digest()


def make_session(key: bytes, password_hash: str, *, now: float | None = None) -> str:
    """Return a session cookie's value, good for :data:`SESSION_SECONDS`."""
    expires = int((time.time() if now is None else now) + SESSION_SECONDS)
    payload = json.dumps({"exp": expires}, separators=(",", ":")).encode("ascii")
    return f"{_b64(payload)}.{_b64(_sign(key, password_hash, payload))}"


def check_session(key: bytes, password_hash: str, value: str, *, now: float | None = None) -> bool:
    """Say whether ``value`` is a session this key and password signed and still current."""
    try:
        payload_text, signature = value.split(".")
        payload = _unb64(payload_text)
        given = _unb64(signature)
    except ValueError:
        return False
    if not hmac.compare_digest(_sign(key, password_hash, payload), given):
        return False
    try:
        expires = json.loads(payload)["exp"]
    except ValueError, KeyError, TypeError:
        return False
    return isinstance(expires, int) and (time.time() if now is None else now) < expires


def new_csrf_token() -> str:
    """Return a fresh CSRF token, for the cookie and every form beside it."""
    return secrets.token_urlsafe(24)


def csrf_matches(cookie: str | None, form: str | None) -> bool:
    """Say whether a form's CSRF token is the one its cookie carries."""
    # As bytes: compare_digest refuses a str that is not ASCII.
    return (
        bool(cookie)
        and bool(form)
        and hmac.compare_digest(str(cookie).encode("utf-8"), str(form).encode("utf-8"))
    )


def new_setup_code() -> str:
    """Return a setup code: ten digits, written as two groups of five."""
    digits = "".join(secrets.choice("0123456789") for _ in range(10))
    return f"{digits[:5]}-{digits[5:]}"


def setup_code_matches(code: str, given: str) -> bool:
    """Say whether ``given`` is ``code``, ignoring spaces and hyphens."""
    # ASCII digits only: str.isdigit takes other scripts' digits too.
    plain = "".join(c for c in given if c in "0123456789")
    return hmac.compare_digest(code.replace("-", "").encode("ascii"), plain.encode("ascii"))


@dataclass
class Throttle:
    """Slows down guessing: after :data:`FREE_TRIES` failures an address must wait.

    Each failure past those doubles the wait, up to :data:`LONGEST_WAIT_SECONDS`.
    Failures from every address together count too, past :data:`ALL_FREE_TRIES`, so
    a host with many addresses gains little. A success clears the address and the
    total. Kept in memory: a restart forgets it, which costs a guesser a restart they
    cannot cause.

    Count a try with :meth:`failed` before checking it and clear it with
    :meth:`succeeded` after, so tries sent all at once are counted before any ends.
    """

    clock: Callable[[], float] = time.monotonic
    _failures: dict[str, int] = field(default_factory=dict)
    _until: dict[str, float] = field(default_factory=dict)

    def wait(self, who: str) -> int:
        """Return the whole seconds ``who`` must still wait before trying again."""
        until = max(self._until.get(who, 0.0), self._until.get(_ALL, 0.0))
        return max(0, int(until - self.clock() + 0.999))

    def failed(self, who: str) -> None:
        """Count a failure, or a try not yet checked, from ``who``."""
        self._count(who, FREE_TRIES)
        self._count(_ALL, ALL_FREE_TRIES)
        # A bound on what a scan of many addresses can make this hold.
        if len(self._failures) > 1000:
            oldest = next(k for k in self._failures if k != _ALL)
            self._failures.pop(oldest)
            self._until.pop(oldest, None)

    def _count(self, key: str, free: int) -> None:
        count = self._failures.get(key, 0) + 1
        self._failures[key] = count
        if count >= free:
            seconds = min(LONGEST_WAIT_SECONDS, 2 ** (count - free + 1))
            self._until[key] = self.clock() + seconds

    def succeeded(self, who: str) -> None:
        """Clear ``who``'s failures, and the total."""
        for key in (who, _ALL):
            self._failures.pop(key, None)
            self._until.pop(key, None)
