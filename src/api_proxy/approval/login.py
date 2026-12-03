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
while its address is throttled. A login posted by another site's page is refused
before it is counted (handlers.py).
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
    """Logins: token -> expiry, in memory. At most `limit`, dropping the oldest."""

    def __init__(
        self,
        lifetime: float = SESSION_LIFETIME_SECONDS,
        limit: int = MAX_SESSIONS,
        clock: Clock = time.monotonic,
    ):
        self._lifetime = lifetime
        self._limit = limit
        self._clock = clock
        self._expiry: dict[str, float] = {}

    def create(self) -> str:
        now = self._clock()
        self._expiry = {t: e for t, e in self._expiry.items() if e > now}
        while len(self._expiry) >= self._limit:
            del self._expiry[min(self._expiry, key=self._expiry.__getitem__)]
        token = secrets.token_urlsafe(32)
        self._expiry[token] = now + self._lifetime
        return token

    def valid(self, token: str | None) -> bool:
        if not token:
            return False
        expiry = self._expiry.get(token)
        if expiry is None:
            return False
        if self._clock() >= expiry:
            del self._expiry[token]
            return False
        return True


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
