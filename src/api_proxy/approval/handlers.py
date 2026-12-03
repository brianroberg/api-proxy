"""FastAPI routes for web-based approval.

Every route here needs a login (see login.py) except the login form and the login
itself. Without a usable APPROVAL_PASSWORD_HASH the whole page answers 503.
"""

import asyncio
import html
import logging
import re
from collections.abc import AsyncIterator
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel

from api_proxy.approval.login import (
    SESSION_COOKIE,
    SESSION_LIFETIME_SECONDS,
    UI_HEADER,
    get_sessions,
    get_throttle,
)
from api_proxy.approval.password import PASSWORD_HASH_ENV, parse_password_hash, verify_password
from api_proxy.config import get_config
from api_proxy.web_confirmation import get_web_queue

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
MAX_LOGIN_BODY_BYTES = 4096

# A request id from the ntfy deep link (/approval/#<id>), carried through the login.
_REQUEST_ID = re.compile(r"[0-9A-Za-z-]{1,64}")

# Sent with every page so a stale login page or approval list is never shown from a
# cache, and so no other site can frame the page and steer a tap onto Approve.
PAGE_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY"}


class QueueResponse(BaseModel):
    """Response model for queue listing."""

    pending: list[dict]


class ActionResponse(BaseModel):
    """Response model for approve/reject actions."""

    success: bool
    message: str


# Note: include_in_schema=False to exclude from OpenAPI docs
# These are internal UI endpoints, not part of the proxy's external API
router = APIRouter(prefix="/approval", tags=["approval"], include_in_schema=False)


# =============================================================================
# WHO MAY USE THE PAGE
# =============================================================================


def _password_hash() -> str | None:
    """The configured hash, or None when it is unset or unusable."""
    encoded = get_config().approval_password_hash
    if not encoded or not encoded.strip():
        return None
    try:
        parse_password_hash(encoded)
    except ValueError:
        return None
    return encoded


def _logged_in(request: Request) -> bool:
    return get_sessions().valid(request.cookies.get(SESSION_COOKIE), _peer(request))


def _peer(request: Request) -> str:
    return request.client.host if request.client else "unknown"


NOT_CONFIGURED = (
    f"The approval page has no password set. Set {PASSWORD_HASH_ENV} in the proxy's "
    "environment (make it with api-proxy-approval-password) and restart the proxy."
)


async def require_login(request: Request) -> None:
    """Dependency for the page's API: 503 with no password set, 401 without a login."""
    if _password_hash() is None:
        raise HTTPException(
            status_code=503, detail={"error": "proxy_error", "message": NOT_CONFIGURED}
        )
    if not _logged_in(request):
        raise HTTPException(
            status_code=401,
            detail={"error": "auth_error", "message": "Log in to the approval page first"},
        )


async def require_page_header(request: Request) -> None:
    """Dependency for approve and reject: only the page's own script sends this."""
    if request.headers.get(UI_HEADER) != "1":
        raise HTTPException(
            status_code=403,
            detail={
                "error": "forbidden",
                "message": "Approve and reject are accepted only from the approval page",
            },
        )


def _login_page(message: str = "", status_code: int = 401, next_id: str = "") -> HTMLResponse:
    page = (STATIC_DIR / "login.html").read_text()
    notice = f'<p class="notice">{html.escape(message)}</p>' if message else ""
    if _REQUEST_ID.fullmatch(next_id):
        # The form shown again after a wrong password is at /approval/login, with no
        # fragment for its script to read, so the deep link rides in the form itself.
        page = page.replace(
            'id="next" name="next" value=""', f'id="next" name="next" value="{next_id}"'
        )
    return HTMLResponse(
        page.replace("<!--NOTICE-->", notice), status_code=status_code, headers=PAGE_HEADERS
    )


async def _read_limited(request: Request, limit: int) -> bytes | None:
    """The request body, or None once it passes `limit` bytes (the rest unread)."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > limit:
            return None
    return body


_DEFAULT_PORTS = {"http": 80, "https": 443}


def _origin_of(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an http(s) URL or Origin, default ports filled in; None
    for anything else, including a value urlsplit can't parse."""
    try:
        parts = urlsplit(url.strip())
        scheme, host, port = parts.scheme.lower(), (parts.hostname or "").lower(), parts.port
    except ValueError:
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    return scheme, host, port or _DEFAULT_PORTS[scheme]


def _posted_by_the_page(request: Request) -> bool:
    """
    Whether a login was posted by the approval page itself, as far as its Origin
    shows: the external base URL's origin when that is set, else the host the request
    was sent to. A client that sends no Origin (curl) counts as the page.

    This only chooses which throttle bucket the attempt counts in (review of #29): a
    proxy that rewrites Host, a no-referrer policy (Origin: null) or a page opened
    under another name makes the page's own form look foreign, so it must never
    refuse a login.
    """
    origin = request.headers.get("origin")
    if origin is None:
        return True
    posted = _origin_of(origin)
    if posted is None:
        return False
    own = _origin_of(get_config().external_base_url or "")
    if own is not None:
        return posted == own
    return f"{posted[1]}:{posted[2]}" == _host_and_port(request, posted[0])


def _host_and_port(request: Request, scheme: str) -> str:
    host = request.headers.get("host", "").lower()
    name, _, port = host.rpartition(":") if host.rpartition(":")[2].isdigit() else (host, "", "")
    return f"{name.strip('[]')}:{port or _DEFAULT_PORTS[scheme]}"


def _throttle_key(request: Request, peer: str) -> tuple[str, str]:
    """The throttle bucket, and how the log names it: one per address for the page's
    own logins, and one per address for logins any other site's page posts."""
    if _posted_by_the_page(request):
        return peer, peer
    origin = request.headers.get("origin", "")
    shown = origin if len(origin) <= 80 else origin[:80] + "..."
    return f"{peer} (another site)", f"{peer} (posted by another site's page, Origin {shown!r})"


def _not_configured_page() -> HTMLResponse:
    return HTMLResponse(
        "<!DOCTYPE html><html><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        f"<title>Approval page not set up</title></head><body><p>{html.escape(NOT_CONFIGURED)}"
        "</p></body></html>",
        status_code=503,
        headers=PAGE_HEADERS,
    )


# =============================================================================
# THE PAGE AND THE LOGIN
# =============================================================================


@router.get("/", include_in_schema=False)
async def approval_ui(request: Request):
    """The approval page when logged in; otherwise the login form, with a 401."""
    if _password_hash() is None:
        return _not_configured_page()
    if not _logged_in(request):
        return _login_page()
    html_file = STATIC_DIR / "index.html"
    if not html_file.exists():
        logger.error(f"Approval UI HTML file not found: {html_file}")
        raise HTTPException(
            status_code=404,
            detail={"error": "proxy_error", "message": "Approval UI not found"},
        )
    return FileResponse(html_file, media_type="text/html", headers=PAGE_HEADERS)


@router.post("/login", include_in_schema=False)
async def log_in(request: Request):
    """Check the password from the login form; on success set the session cookie."""
    encoded = _password_hash()
    if encoded is None:
        return _not_configured_page()

    peer = _peer(request)
    # Counted apart: a page on another site, open in the operator's browser, can then
    # block only logins like its own, not the page's (review of #29, A2).
    bucket, who = _throttle_key(request, peer)
    throttle = get_throttle()
    if not throttle.attempt(bucket):
        logger.warning(f"Approval page login refused: too many wrong passwords from {who}")
        return _login_page(
            "Too many wrong passwords from this address in the last 15 minutes. Try again later.",
            status_code=429,
        )

    body = await _read_limited(request, MAX_LOGIN_BODY_BYTES)
    if body is None:
        logger.warning(
            f"Approval page login refused (body over {MAX_LOGIN_BODY_BYTES} bytes) from {who}"
        )
        return _login_page("That request was too large.", status_code=413)
    try:
        fields = parse_qs(body.decode("utf-8", errors="replace"), max_num_fields=4)
    except ValueError:
        # More fields than the form has (parse_qs's max_num_fields): not a login form.
        logger.warning(f"Approval page login refused (not a login form) from {who}")
        return _login_page("That request was not the login form.", status_code=400)
    password = fields.get("password", [""])[0]
    next_id = fields.get("next", [""])[0]

    if not await asyncio.to_thread(verify_password, password, encoded):
        # Already counted by attempt().
        logger.warning(f"Approval page login failed (wrong password) from {who}")
        return _login_page("Wrong password.", next_id=next_id)

    throttle.succeeded(bucket)
    # A browser logging in again, after its address changed say, presents its old
    # cookie: drop that login, so moving between networks doesn't fill the store and
    # push other devices out (review of #29, T3).
    get_sessions().drop(request.cookies.get(SESSION_COOKIE))
    logger.info(f"Approval page login succeeded from {peer}")
    target = f"/approval/#{next_id}" if _REQUEST_ID.fullmatch(next_id) else "/approval/"
    response = RedirectResponse(target, status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        get_sessions().create(peer),
        max_age=SESSION_LIFETIME_SECONDS,
        path="/approval",
        httponly=True,
        samesite="lax",
        secure=(get_config().external_base_url or "").lower().startswith("https://"),
    )
    return response


# =============================================================================
# THE PAGE'S API
# =============================================================================


@router.get("/api/queue", response_model=QueueResponse, dependencies=[Depends(require_login)])
async def get_queue():
    """Get list of pending confirmation requests."""
    queue = get_web_queue()
    pending = await queue.get_pending()
    return QueueResponse(pending=pending)


@router.post(
    "/api/{request_id}/approve",
    response_model=ActionResponse,
    dependencies=[Depends(require_login), Depends(require_page_header)],
)
async def approve_request(request_id: str):
    """Approve a pending request."""
    queue = get_web_queue()
    success = await queue.approve(request_id)
    if not success:
        logger.warning(f"Approve request failed: {request_id} not found or already processed")
        raise HTTPException(
            status_code=404,
            detail={"error": "proxy_error", "message": "Request not found or already processed"},
        )
    return ActionResponse(success=True, message="Request approved")


@router.post(
    "/api/{request_id}/reject",
    response_model=ActionResponse,
    dependencies=[Depends(require_login), Depends(require_page_header)],
)
async def reject_request(request_id: str):
    """Reject a pending request."""
    queue = get_web_queue()
    success = await queue.reject(request_id)
    if not success:
        logger.warning(f"Reject request failed: {request_id} not found or already processed")
        raise HTTPException(
            status_code=404,
            detail={"error": "proxy_error", "message": "Request not found or already processed"},
        )
    return ActionResponse(success=True, message="Request rejected")


async def while_logged_in(events: AsyncIterator[str], token: str | None, peer: str):
    """
    Pass the stream's events on while its login lasts. require_login checks only at
    connect, and the stream stays open, so each event checks again: once the login has
    expired, or been dropped by newer ones, nothing more is sent.
    """
    async for event in events:
        if not get_sessions().valid(token, peer):
            return
        yield event


@router.get("/api/events", dependencies=[Depends(require_login)])
async def event_stream(request: Request):
    """SSE stream of queue changes, for as long as the login lasts."""
    queue = get_web_queue()
    return StreamingResponse(
        while_logged_in(queue.stream_events(), request.cookies.get(SESSION_COOKIE), _peer(request)),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
        },
    )
