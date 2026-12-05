"""Main FastAPI application and CLI entry point."""

import argparse
import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from api_proxy.approval.password import PASSWORD_HASH_ENV, parse_password_hash
from api_proxy.calendar.client import close_calendar_client
from api_proxy.calendar.handlers import router as calendar_router
from api_proxy.config import (
    Config,
    ConfirmationMode,
    get_config,
    parse_exempt_calendars,
    set_config,
)
from api_proxy.gmail.client import close_gmail_client
from api_proxy.gmail.handlers import router as gmail_router
from api_proxy.gmail.protected_labels import (
    PROTECTED_LABELS_ENV,
    count_labels,
    parse_protected_label_ids,
    unusable_ids,
)
from api_proxy.models import ErrorResponse, HealthResponse

# Default logging config (may be reconfigured in main() with file handler)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)


def configure_logging(log_file: Path | None = None) -> None:
    """Configure logging with optional file output."""
    root_logger = logging.getLogger()
    root_logger.setLevel(logging.INFO)

    formatter = logging.Formatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")

    if log_file:
        # Ensure parent directory exists
        log_file.parent.mkdir(parents=True, exist_ok=True)

        file_handler = logging.FileHandler(log_file)
        file_handler.setLevel(logging.INFO)
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

        logger.info(f"Logging to file: {log_file}")


# =============================================================================
# PATH MATCHING
# =============================================================================


def matches_path_pattern(path: str, pattern: str) -> bool:
    """
    Check if a path matches a pattern with {placeholder} wildcards.

    Args:
        path: The actual request path (e.g., "/gmail/v1/users/me/messages")
        pattern: The pattern to match (e.g., "/gmail/v1/users/{user_id}/messages")

    Returns:
        True if the path matches the pattern, False otherwise.
    """
    pattern_parts = pattern.lower().split("/")
    path_parts = path.lower().split("/")

    if len(path_parts) != len(pattern_parts):
        return False

    for pattern_part, path_part in zip(pattern_parts, path_parts, strict=True):
        # Placeholders like {user_id} match anything
        if pattern_part.startswith("{") and pattern_part.endswith("}"):
            continue
        if pattern_part != path_part:
            return False

    return True


# =============================================================================
# BLOCKED OPERATIONS - These paths are ALWAYS forbidden
# =============================================================================

BLOCKED_PATHS = [
    # Send operations
    "/gmail/v1/users/{user_id}/messages/send",
    "/gmail/v1/users/{user_id}/drafts/send",
    # Import/insert operations
    "/gmail/v1/users/{user_id}/messages/import",
    "/gmail/v1/users/{user_id}/messages/insert",
]

# Allowed operations with their HTTP methods
ALLOWED_OPERATIONS = [
    # ==========================================================================
    # Gmail operations
    # ==========================================================================
    # Read operations
    ("GET", "/gmail/v1/users/{user_id}/messages"),
    ("GET", "/gmail/v1/users/{user_id}/messages/{message_id}"),
    ("GET", "/gmail/v1/users/{user_id}/threads/{thread_id}"),
    ("GET", "/gmail/v1/users/{user_id}/labels"),
    ("GET", "/gmail/v1/users/{user_id}/labels/{label_id}"),
    # Modify operations
    ("POST", "/gmail/v1/users/{user_id}/messages/{message_id}/modify"),
    ("POST", "/gmail/v1/users/{user_id}/messages/{message_id}/trash"),
    ("POST", "/gmail/v1/users/{user_id}/messages/{message_id}/untrash"),
    # Draft operations (CRUD, send is blocked above)
    ("GET", "/gmail/v1/users/{user_id}/drafts"),
    ("GET", "/gmail/v1/users/{user_id}/drafts/{draft_id}"),
    ("POST", "/gmail/v1/users/{user_id}/drafts"),
    ("PUT", "/gmail/v1/users/{user_id}/drafts/{draft_id}"),
    ("DELETE", "/gmail/v1/users/{user_id}/drafts/{draft_id}"),
    # ==========================================================================
    # Calendar operations
    # ==========================================================================
    # Calendar list (read-only)
    ("GET", "/calendar/v3/users/me/calendarList"),
    ("GET", "/calendar/v3/calendars/{calendar_id}"),
    # Events - read operations
    ("GET", "/calendar/v3/calendars/{calendar_id}/events"),
    ("GET", "/calendar/v3/calendars/{calendar_id}/events/{event_id}"),
    # Events - create/update/delete operations
    ("POST", "/calendar/v3/calendars/{calendar_id}/events"),
    ("PUT", "/calendar/v3/calendars/{calendar_id}/events/{event_id}"),
    ("PATCH", "/calendar/v3/calendars/{calendar_id}/events/{event_id}"),
    ("DELETE", "/calendar/v3/calendars/{calendar_id}/events/{event_id}"),
    # Events - RSVP (respond to an invitation; only touches the owner's own status)
    ("POST", "/calendar/v3/calendars/{calendar_id}/events/{event_id}/respond"),
]


def is_blocked_path(path: str) -> bool:
    """
    Check if a path matches any blocked pattern.
    """
    path = path.rstrip("/")
    return any(matches_path_pattern(path, pattern) for pattern in BLOCKED_PATHS)


def is_allowed_path(path: str, method: str) -> bool:
    """
    Check if a path/method combination is explicitly allowed.
    Allowlist approach: if not in allowed list, it's blocked.
    """
    path = path.rstrip("/")
    path_lower = path.lower()

    # Health check is always allowed (handled separately, no auth)
    if path_lower == "/health":
        return True

    # Documentation endpoints are allowed without auth
    if path_lower in ("/docs", "/openapi.json", "/redoc"):
        return True

    # Approval UI endpoints: the approval router does its own login
    # (approval/handlers.py; CLAUDE.md invariant 5)
    if path_lower.startswith("/approval"):
        return True

    for allowed_method, pattern in ALLOWED_OPERATIONS:
        if method.upper() == allowed_method and matches_path_pattern(path, pattern):
            return True

    return False


# =============================================================================
# APPLICATION SETUP
# =============================================================================


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan handler."""
    logger.info("API Proxy starting up...")
    yield
    logger.info("API Proxy shutting down...")
    await close_gmail_client()
    await close_calendar_client()


app = FastAPI(
    title="API Proxy",
    description="A proxy server that enforces capability restrictions between AI agents and backend APIs",
    version="0.1.0",
    lifespan=lifespan,
)


# =============================================================================
# MIDDLEWARE FOR BLOCKED OPERATIONS
# =============================================================================


@app.middleware("http")
async def check_blocked_operations(request: Request, call_next):
    """Middleware to block forbidden operations before authentication."""
    path = request.url.path
    method = request.method

    # Skip check for health endpoint
    if path == "/health":
        return await call_next(request)

    # First check if explicitly blocked (fail fast)
    if is_blocked_path(path):
        logger.warning(f"Blocked operation attempted: {method} {path}")
        return JSONResponse(
            status_code=403,
            content=ErrorResponse.forbidden_error("This operation is not allowed").model_dump(),
        )

    # Then check if allowed (allowlist approach)
    if not is_allowed_path(path, method):
        logger.warning(f"Unknown endpoint accessed: {method} {path}")
        return JSONResponse(
            status_code=403,
            content=ErrorResponse.forbidden_error("This operation is not allowed").model_dump(),
        )

    return await call_next(request)


# =============================================================================
# REQUEST LOGGING
# =============================================================================


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Log all requests."""
    response = await call_next(request)

    # Get API key name if available
    key_name = getattr(request.state, "api_key_name", None)
    key_info = f" (key: {key_name})" if key_name else ""

    logger.info(f"{request.method} {request.url.path} - {response.status_code}{key_info}")

    return response


# =============================================================================
# EXCEPTION HANDLERS
# =============================================================================


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """Handle HTTP exceptions with consistent error format."""
    detail = exc.detail
    if isinstance(detail, dict):
        return JSONResponse(status_code=exc.status_code, content=detail)
    return JSONResponse(
        status_code=exc.status_code,
        content=ErrorResponse.proxy_error(str(detail)).model_dump(),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """Handle validation errors."""
    # Name the offending fields so callers can diagnose the rejection, but
    # only via location and error kind — never echo the submitted value,
    # which may contain message content.
    problems = []
    for error in exc.errors()[:5]:
        loc_parts = [str(part) for part in error.get("loc", ())]
        # Drop only the leading request-source marker; a field may itself
        # be named "body".
        if loc_parts and loc_parts[0] == "body":
            loc_parts = loc_parts[1:]
        # For malformed JSON the remaining loc is a byte offset, not a field
        if error.get("type") == "json_invalid":
            loc_parts = []
        loc = ".".join(loc_parts)
        msg = error.get("msg", "invalid value")
        problems.append(f"{loc}: {msg}" if loc else msg)
    message = "Invalid request parameters"
    if problems:
        message = f"{message}: {'; '.join(problems)}"
    return JSONResponse(
        status_code=422,
        content=ErrorResponse.proxy_error(message).model_dump(),
    )


# =============================================================================
# ROUTES
# =============================================================================


@app.get("/health", response_model=HealthResponse, tags=["health"])
async def health_check():
    """Health check endpoint. No authentication required."""
    try:
        config = get_config()
    except RuntimeError:
        # Asked before the configuration is set (not reachable through main()).
        return HealthResponse()
    return HealthResponse(
        protected_labels=count_labels(config.protected_label_ids),
        protected_labels_misconfigured=config.protected_labels_misconfigured,
    )


# Include API routes
app.include_router(gmail_router)
app.include_router(calendar_router)


# =============================================================================
# CLI
# =============================================================================


def parse_args() -> argparse.Namespace:
    """Parse command line arguments."""
    parser = argparse.ArgumentParser(
        prog="api-proxy",
        description="API Proxy server - enforces capability restrictions for AI agents",
    )

    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host to bind to (default: 127.0.0.1)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8000,
        help="Port to bind to (default: 8000)",
    )
    parser.add_argument(
        "--api-keys-file",
        type=Path,
        default=Path("api_keys.json"),
        help="Path to API keys file (default: api_keys.json)",
    )
    parser.add_argument(
        "--token-file",
        type=Path,
        default=Path("token.json"),
        help="Path to Google OAuth token file (default: token.json)",
    )

    # Confirmation mode (mutually exclusive)
    confirm_group = parser.add_mutually_exclusive_group()
    confirm_group.add_argument(
        "--confirm-all",
        action="store_true",
        help="Require confirmation for all requests",
    )
    confirm_group.add_argument(
        "--confirm-modify",
        action="store_true",
        help="Require confirmation for modify operations only (default)",
    )
    confirm_group.add_argument(
        "--no-confirm",
        action="store_true",
        help="Do not require any confirmation",
    )

    parser.add_argument(
        "--web-confirm",
        action="store_true",
        help="Use web-based confirmation UI instead of console prompts",
    )

    parser.add_argument(
        "--confirmation-timeout",
        type=float,
        default=300.0,
        help="Timeout for confirmation prompts in seconds (default: 300). "
        "Must stay shorter than every client's mutation timeout; see README.",
    )

    parser.add_argument(
        "--ntfy-url",
        default="https://ntfy.robergb.net/alerts-agent",
        help="ntfy topic URL for approval notifications "
        "(default: https://ntfy.robergb.net/alerts-agent). Notifications are "
        "sent only in web-confirmation mode and only when the NTFY_TOKEN "
        "environment variable is set.",
    )

    parser.add_argument(
        "--external-base-url",
        default=os.environ.get("EXTERNAL_BASE_URL", "").strip() or None,
        help="Externally reachable base URL of this proxy, used for the "
        "dashboard link in approval notifications (default: the EXTERNAL_BASE_URL "
        "environment variable, else http://HOST:PORT)",
    )

    parser.add_argument(
        "--approval-exempt-calendars",
        default=os.environ.get("APPROVAL_EXEMPT_CALENDARS", ""),
        help="Comma-separated calendar ids whose event writes (create/update/"
        "patch/delete) bypass the approval queue; matched by exact id. "
        "(default: the APPROVAL_EXEMPT_CALENDARS environment variable, else none)",
    )

    parser.add_argument(
        "--reload",
        action="store_true",
        help="Enable auto-reload for development",
    )

    parser.add_argument(
        "--log-file",
        type=Path,
        default=None,
        help="Path to log file (logs to file in addition to console)",
    )

    parser.add_argument(
        "--protected-label-ids",
        default=os.environ.get(PROTECTED_LABELS_ENV, ""),
        help="Comma-separated Gmail label ids that no caller may add through the "
        "proxy (removing one is allowed); matched by id, not by name. "
        f"(default: the {PROTECTED_LABELS_ENV} environment variable, else none)",
    )

    return parser.parse_args()


def _check_approval_password(encoded: str | None) -> None:
    """Log, without the value, when the approval page cannot let anyone in."""
    consequence = (
        "the approval page answers 503 to everyone, so no request can be approved, "
        "until it is fixed (make it with api-proxy-approval-password) and the proxy "
        "restarted"
    )
    if encoded is None:
        logger.error(f"{PASSWORD_HASH_ENV} is not set: {consequence}")
        return
    try:
        n, *_ = parse_password_hash(encoded)
    except ValueError as e:
        logger.error(f"{e}: {consequence}")
        return
    if n < 2**14:
        # Not refused, since the tests' own hashes use a low cost for speed; the command
        # makes n = 2**15 (review of #29, round 2, S5).
        logger.warning(
            f"{PASSWORD_HASH_ENV} has a low scrypt cost (n={n}, under 16384): make a new "
            "one with api-proxy-approval-password"
        )


def _protected_label_settings(raw: str | None) -> tuple[frozenset[str], bool]:
    """
    The protected label ids to enforce and whether the setting is misconfigured,
    with what startup says about both.

    An entry that is not of a label id's form (a label's name, most likely)
    cannot protect the label it was meant for. It is reported as an ERROR and
    the setting counts as misconfigured, which makes the modify route refuse
    every request that adds a label: the part this setting guards is shut and
    the rest of the proxy runs. The usable ids are enforced as well and listed
    in one INFO line, sorted, which is what a rollout checks.
    """
    ids = parse_protected_label_ids(raw)
    bad = unusable_ids(ids)
    if bad:
        logger.error(
            f"{PROTECTED_LABELS_ENV} has entries that are not Gmail label ids: "
            f"{', '.join(bad)}. A label is protected by its id (Label_…), not its "
            "name. Until this is fixed and the proxy restarted, every request "
            "that adds a label is refused"
        )
    usable = frozenset(ids - set(bad))
    if usable:
        logger.info(
            "Protected Gmail labels (cannot be added through the proxy): "
            + ", ".join(sorted(usable))
        )
    if not ids:
        logger.info(f"No Gmail labels are protected ({PROTECTED_LABELS_ENV} is unset or blank)")
    return usable, bool(bad)


def main() -> int:
    """Main entry point."""
    args = parse_args()

    # Configure file logging if requested
    if args.log_file:
        configure_logging(args.log_file)

    # Determine confirmation mode
    if args.confirm_all:
        confirmation_mode = ConfirmationMode.ALL
    elif args.no_confirm:
        confirmation_mode = ConfirmationMode.NONE
    else:
        # Default is MODIFY
        confirmation_mode = ConfirmationMode.MODIFY

    # Create and set configuration
    if (
        not (args.protected_label_ids or "").strip()
        and os.environ.get(PROTECTED_LABELS_ENV, "").strip()
    ):
        logger.warning(
            f"A blank --protected-label-ids overrides {PROTECTED_LABELS_ENV}, which is set: "
            "the flag wins, so nothing is protected"
        )
    protected_ids, protected_misconfigured = _protected_label_settings(args.protected_label_ids)

    config = Config(
        host=args.host,
        port=args.port,
        api_keys_file=args.api_keys_file,
        token_file=args.token_file,
        confirmation_mode=confirmation_mode,
        confirmation_timeout=args.confirmation_timeout if args.confirmation_timeout > 0 else None,
        web_confirmation=args.web_confirm,
        protected_label_ids=protected_ids,
        protected_labels_misconfigured=protected_misconfigured,
        ntfy_url=args.ntfy_url,
        external_base_url=args.external_base_url,
        approval_exempt_calendars=parse_exempt_calendars(args.approval_exempt_calendars),
        # Environment only, never a flag: a flag's value shows in the process list.
        approval_password_hash=os.environ.get(PASSWORD_HASH_ENV, "").strip() or None,
    )
    set_config(config)

    # Setup web-based confirmation if enabled
    if args.web_confirm:
        from api_proxy.approval.handlers import router as approval_router
        from api_proxy.confirmation import set_web_queue
        from api_proxy.web_confirmation import get_web_queue

        web_queue = get_web_queue()
        set_web_queue(web_queue)
        app.include_router(approval_router)

        approval_url = "http://{}:{}/approval/".format(
            "localhost" if config.host == "0.0.0.0" else config.host,
            config.port,
        )
        logger.info(f"Web-based confirmation enabled at {approval_url}")
        _check_approval_password(config.approval_password_hash)

    logger.info(f"Starting API Proxy on {config.host}:{config.port}")
    logger.info(f"Confirmation mode: {confirmation_mode.value}")
    if config.approval_exempt_calendars:
        logger.info(
            "Approval-exempt calendars (event writes bypass the queue): "
            + ", ".join(sorted(config.approval_exempt_calendars))
        )
    logger.info(f"API keys file: {config.api_keys_file}")
    logger.info(f"Token file: {config.token_file}")

    try:
        uvicorn.run(
            "api_proxy.main:app",
            host=config.host,
            port=config.port,
            reload=args.reload,
            # The client address is the connecting peer, never X-Forwarded-For: the
            # approval page's wrong-password throttle counts by it.
            proxy_headers=False,
        )
        return 0
    except KeyboardInterrupt:
        logger.info("Shutting down...")
        return 0
    except Exception as e:
        logger.error(f"Failed to start server: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
