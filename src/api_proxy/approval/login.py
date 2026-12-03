"""Who may use the approval page: a password login held as a session cookie.

The page and its API answer 401 until the operator logs in with the password whose
hash is APPROVAL_PASSWORD_HASH (see password.py). A login is a random token kept
in this process's memory and in an HttpOnly, SameSite=Lax cookie scoped to
/approval. It lasts SESSION_LIFETIME, and a restart of the proxy ends every login.
A caller that holds an API key for the proxy's Gmail and Calendar routes gets
nothing here: the key is not a login.

Wrong passwords are throttled per connecting address: while MAX_FAILURES of its
attempts within the last FAILURE_WINDOW failed, that address's logins are refused,
so a caller that keeps failing keeps it blocked. A login already made keeps working
while its address is throttled. Logins posted by another site's page count in a
bucket of their own (handlers.py, _throttle_key).
"""

import secrets
import time
from collections.abc import Callable

SESSION_COOKIE = "approval_session"
SESSION_LIFETIME_SECONDS = 30 * 24 * 3600
MAX_SESSIONS = 20

# Approve and reject must carry this header. A form on another site cannot set a
# header, and a script on another origin cannot send one without a CORS preflight
# the proxy never grants, so only the approval page's own script can act.
UI_HEADER = "X-Approval-UI"

MAX_FAILURES = 5
FAILURE_WINDOW_SECONDS = 15 * 60

Clock = Callable[[], float]


class SessionStore:
    """
    Logins: token -> (expiry, address), in memory. At most `limit`, dropping the
    oldest. A login is valid only from the address it was made from: cookies are not
    isolated by port, so another listener on the page's hostname can receive the
    cookie, and must not be able to replay it (review of #29, A1).
    """

    def __init__(
        self,
        lifetime: float = SESSION_LIFETIME_SECONDS,
        limit: int = MAX_SESSIONS,
        clock: Clock = time.monotonic,
    ):
        self._lifetime = lifetime
        self._limit = limit
        self._clock = clock
        self._logins: dict[str, tuple[float, str]] = {}

    def create(self, peer: str) -> str:
        now = self._clock()
        self._logins = {t: v for t, v in self._logins.items() if v[0] > now}
        while len(self._logins) >= self._limit:
            del self._logins[min(self._logins, key=lambda t: self._logins[t][0])]
        token = secrets.token_urlsafe(32)
        self._logins[token] = (now + self._lifetime, peer)
        return token

    def drop(self, token: str | None) -> None:
        """Forget a login (the one a browser presents when it logs in again)."""
        if token:
            self._logins.pop(token, None)

    def valid(self, token: str | None, peer: str) -> bool:
        if not token:
            return False
        login = self._logins.get(token)
        if login is None:
            return False
        expiry, made_from = login
        if self._clock() >= expiry:
            del self._logins[token]
            return False
        return made_from == peer


class LoginThrottle:
    """Wrong passwords per connecting address, over a sliding window."""

    def __init__(
        self,
        max_failures: int = MAX_FAILURES,
        window: float = FAILURE_WINDOW_SECONDS,
        clock: Clock = time.monotonic,
    ):
        self._max = max_failures
        self._window = window
        self._clock = clock
        self._failures: dict[str, list[float]] = {}

    def _recent(self, peer: str) -> list[float]:
        cutoff = self._clock() - self._window
        for key in list(self._failures):
            kept = [t for t in self._failures[key] if t > cutoff]
            if kept:
                self._failures[key] = kept
            else:
                del self._failures[key]
        return self._failures.get(peer, [])

    def blocked(self, peer: str) -> bool:
        return len(self._recent(peer)) >= self._max

    def failed(self, peer: str) -> None:
        self._failures[peer] = [*self._recent(peer), self._clock()]

    def attempt(self, peer: str) -> bool:
        """
        Check and count one login attempt in a single step: False when the peer is
        blocked, else True with the attempt already counted as a failure (cleared by
        succeeded()). The caller awaits nothing between the check and the count, so
        parallel attempts cannot all pass before the first is counted.
        """
        if self.blocked(peer):
            return False
        self.failed(peer)
        return True

    def succeeded(self, peer: str) -> None:
        self._failures.pop(peer, None)


_sessions = SessionStore()
_throttle = LoginThrottle()


def get_sessions() -> SessionStore:
    return _sessions


def get_throttle() -> LoginThrottle:
    return _throttle


def reset_login_state(clock: Clock = time.monotonic) -> None:
    """Forget every login and every failure: what a new process starts with."""
    global _sessions, _throttle
    _sessions = SessionStore(clock=clock)
    _throttle = LoginThrottle(clock=clock)
