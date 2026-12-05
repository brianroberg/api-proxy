"""Gmail API route handlers."""

import json
import logging
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse

from api_proxy.auth import verify_api_key
from api_proxy.config import get_config
from api_proxy.confirmation import (
    ConfirmationOutcome,
    ConfirmationRequest,
    get_confirmation_handler,
    requires_confirmation,
)
from api_proxy.gmail.client import get_gmail_client
from api_proxy.gmail.models import (
    DraftRequest,
    ModifyMessageRequest,
)
from api_proxy.gmail.protected_labels import PROTECTED_LABELS_ENV, protected_among

logger = logging.getLogger(__name__)

# Create router with authentication dependency
router = APIRouter(
    prefix="/gmail/v1/users",
    tags=["gmail"],
    dependencies=[Depends(verify_api_key)],
)

# Regex for validating userId - basic validation, let Gmail handle the rest
USER_ID_PATTERN = re.compile(r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$|^me$")

# Regex for validating message/label IDs - alphanumeric with some special chars
# Gmail IDs are typically base64-like strings
# \Z (not $) so a trailing newline can't sneak past the pattern
RESOURCE_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]+\Z")


def validate_user_id(user_id: str) -> str:
    """
    Basic validation of userId parameter.
    Accepts 'me' or email-like strings. Gmail will do further validation.
    """
    if not isinstance(user_id, str) or not user_id:
        raise HTTPException(
            status_code=400,
            detail={"error": "proxy_error", "message": "Invalid userId parameter"},
        )
    # Allow 'me' or basic email format
    if user_id != "me" and not USER_ID_PATTERN.match(user_id):
        raise HTTPException(
            status_code=400,
            detail={"error": "proxy_error", "message": "Invalid userId format"},
        )
    return user_id


def validate_resource_id(resource_id: str, resource_type: str = "resource") -> str:
    """
    Basic validation of message/label IDs.
    Accepts alphanumeric strings with underscores and hyphens.
    """
    if not isinstance(resource_id, str) or not resource_id:
        raise HTTPException(
            status_code=400,
            detail={"error": "proxy_error", "message": f"Invalid {resource_type} ID"},
        )
    if not RESOURCE_ID_PATTERN.match(resource_id):
        raise HTTPException(
            status_code=400,
            detail={"error": "proxy_error", "message": f"Invalid {resource_type} ID format"},
        )
    return resource_id


async def forward_response(response) -> JSONResponse:
    """Forward a Gmail API response to the caller."""
    try:
        content = response.json()
        # Check if this is a Gmail API error
        if response.status_code >= 400:
            return JSONResponse(
                status_code=response.status_code,
                content={
                    "error": "backend_error",
                    "message": content.get("error", {}).get("message", "Backend API error"),
                    "details": content,
                },
            )
        return JSONResponse(status_code=response.status_code, content=content)
    except json.JSONDecodeError:
        # If we can't parse JSON, return error with raw content info
        logger.warning(f"Failed to parse JSON response from Gmail API: {response.status_code}")
        return JSONResponse(
            status_code=response.status_code,
            content={"error": "backend_error", "message": "Invalid JSON response from backend"},
        )


async def handle_confirmation(
    request: Request,
    method: str,
    path: str,
    is_modify: bool,
    labels_to_add: list[str] | None = None,
    labels_to_remove: list[str] | None = None,
    message_sender: str | None = None,
    message_subject: str | None = None,
    draft_thread_id: str | None = None,
    operation_type: str | None = None,
) -> None:
    """
    Handle confirmation if required. Raises HTTPException if rejected or if
    the confirmation window expired with no operator response.
    """
    if not requires_confirmation(method, is_modify, operation_type):
        return

    handler = get_confirmation_handler()
    confirmation_request = ConfirmationRequest(
        method=method,
        path=path,
        query_params=dict(request.query_params) if request.query_params else None,
        labels_to_add=labels_to_add,
        labels_to_remove=labels_to_remove,
        message_sender=message_sender,
        message_subject=message_subject,
        draft_thread_id=draft_thread_id,
        operation_type=operation_type,
    )

    outcome = await handler.confirm(confirmation_request)
    if outcome is ConfirmationOutcome.APPROVED:
        return

    key_name = getattr(request.state, "api_key_name", "unknown")
    if outcome is ConfirmationOutcome.EXPIRED:
        # Nobody ever saw the prompt: distinguishable from a rejection so
        # callers know a retry (after notifying the operator) is reasonable.
        logger.warning(f"Confirmation expired unanswered: {method} {path} (key: {key_name})")
        raise HTTPException(
            status_code=403,
            detail={
                "error": "confirmation_expired",
                "message": "Confirmation request expired before an operator responded",
            },
        )

    logger.warning(f"Request rejected by operator: {method} {path} (key: {key_name})")
    raise HTTPException(
        status_code=403,
        detail={"error": "forbidden", "message": "Request rejected by operator"},
    )


async def _resolve_label_names(user_id: str, label_ids: list[str]) -> list[str]:
    """
    Resolve Gmail label IDs to human-readable names.

    System labels (INBOX, UNREAD, etc.) use their name as their ID.
    Custom labels have opaque IDs like Label_4896464829020374438.
    This fetches the full label list and maps IDs to names.

    Returns the original IDs for any that can't be resolved.
    """
    # Only bother fetching if there are custom label IDs to resolve
    needs_resolution = any(lid.startswith("Label_") for lid in label_ids)
    if not needs_resolution:
        return label_ids

    client = get_gmail_client()
    try:
        path = f"/gmail/v1/users/{user_id}/labels"
        response = await client.request("GET", path)
        if response.status_code != 200:
            logger.warning(f"Failed to fetch labels for name resolution: {response.status_code}")
            return label_ids

        data = response.json()
        id_to_name = {label["id"]: label["name"] for label in data.get("labels", [])}
        return [id_to_name.get(lid, lid) for lid in label_ids]
    except Exception as e:
        logger.warning(f"Exception resolving label names: {e}")
        return label_ids


async def _fetch_message_metadata(user_id: str, message_id: str) -> tuple[str | None, str | None]:
    """
    Fetch message metadata (sender, subject) for confirmation display.

    Returns:
        Tuple of (sender, subject). Returns (None, None) on non-fatal errors.

    Raises:
        HTTPException: If the message does not exist (404).
    """
    client = get_gmail_client()
    try:
        path = f"/gmail/v1/users/{user_id}/messages/{message_id}"
        response = await client.request(
            "GET",
            path,
            params={"format": "metadata", "metadataHeaders": ["From", "Subject"]},
        )

        if response.status_code == 404:
            raise HTTPException(
                status_code=404,
                detail={"error": "backend_error", "message": "Message not found"},
            )

        if response.status_code != 200:
            logger.warning(f"Failed to fetch message metadata: {response.status_code}")
            return None, None

        data = response.json()
        headers = data.get("payload", {}).get("headers", [])

        sender = None
        subject = None
        for header in headers:
            name = header.get("name", "")
            if name == "From":
                sender = header.get("value")
            elif name == "Subject":
                subject = header.get("value")

        return sender, subject
    except HTTPException:
        raise
    except Exception as e:
        logger.warning(f"Exception fetching message metadata: {e}")
        return None, None


# =============================================================================
# READ OPERATIONS
# =============================================================================


@router.get("/{user_id}/messages")
async def list_messages(
    request: Request,
    user_id: str,
    maxResults: Annotated[int | None, Query()] = None,
    pageToken: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    labelIds: Annotated[list[str] | None, Query()] = None,
    includeSpamTrash: Annotated[bool | None, Query()] = None,
):
    """List messages in the user's mailbox."""
    user_id = validate_user_id(user_id)
    path = f"/gmail/v1/users/{user_id}/messages"

    await handle_confirmation(request, "GET", path, is_modify=False)

    params = {}
    if maxResults is not None:
        params["maxResults"] = maxResults
    if pageToken is not None:
        params["pageToken"] = pageToken
    if q is not None:
        params["q"] = q
    if labelIds is not None:
        params["labelIds"] = labelIds
    if includeSpamTrash is not None:
        params["includeSpamTrash"] = includeSpamTrash

    client = get_gmail_client()
    try:
        response = await client.request("GET", path, params=params or None)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.get("/{user_id}/messages/{message_id}")
async def get_message(
    request: Request,
    user_id: str,
    message_id: str,
    format: Annotated[str | None, Query()] = None,
    metadataHeaders: Annotated[list[str] | None, Query()] = None,
):
    """Get a specific message by ID."""
    user_id = validate_user_id(user_id)
    message_id = validate_resource_id(message_id, "message")
    path = f"/gmail/v1/users/{user_id}/messages/{message_id}"

    await handle_confirmation(request, "GET", path, is_modify=False)

    params = {}
    if format is not None:
        params["format"] = format
    if metadataHeaders is not None:
        params["metadataHeaders"] = metadataHeaders

    client = get_gmail_client()
    try:
        response = await client.request("GET", path, params=params or None)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.get("/{user_id}/threads/{thread_id}")
async def get_thread(
    request: Request,
    user_id: str,
    thread_id: str,
    format: Annotated[str | None, Query()] = None,
    metadataHeaders: Annotated[list[str] | None, Query()] = None,
):
    """Get a specific thread by ID."""
    user_id = validate_user_id(user_id)
    thread_id = validate_resource_id(thread_id, "thread")
    path = f"/gmail/v1/users/{user_id}/threads/{thread_id}"

    await handle_confirmation(request, "GET", path, is_modify=False)

    params = {}
    if format is not None:
        params["format"] = format
    if metadataHeaders is not None:
        params["metadataHeaders"] = metadataHeaders

    client = get_gmail_client()
    try:
        response = await client.request("GET", path, params=params or None)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.get("/{user_id}/labels")
async def list_labels(request: Request, user_id: str):
    """List all labels in the user's mailbox."""
    user_id = validate_user_id(user_id)
    path = f"/gmail/v1/users/{user_id}/labels"

    await handle_confirmation(request, "GET", path, is_modify=False)

    client = get_gmail_client()
    try:
        response = await client.request("GET", path)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.get("/{user_id}/labels/{label_id}")
async def get_label(request: Request, user_id: str, label_id: str):
    """Get a specific label by ID."""
    user_id = validate_user_id(user_id)
    label_id = validate_resource_id(label_id, "label")
    path = f"/gmail/v1/users/{user_id}/labels/{label_id}"

    await handle_confirmation(request, "GET", path, is_modify=False)

    client = get_gmail_client()
    try:
        response = await client.request("GET", path)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


# =============================================================================
# MODIFY OPERATIONS
# =============================================================================

# System labels whose addition is trashing by another name: adding TRASH is what
# POST .../trash does, and Gmail deletes mail in TRASH or SPAM after 30 days.
# Removing one is the untrash. Matched case-insensitively.
TRASH_LIKE_LABELS = frozenset({"TRASH", "SPAM"})


def label_operation_type(add_ids: list[str] | None, remove_ids: list[str] | None) -> str:
    """
    Classify a modify for the approval gate: "trash" when it adds TRASH or SPAM,
    "untrash" when it removes one, else "label". Only "label" skips the gate in
    the default mode, so a label change cannot trash what the trash route gates.
    """

    def touches(ids: list[str] | None) -> bool:
        return any(label.upper() in TRASH_LIKE_LABELS for label in ids or [])

    if touches(add_ids):
        return "trash"
    if touches(remove_ids):
        return "untrash"
    return "label"


def _refuse_protected_label_adds(
    request: Request, message_id: str, add_ids: list[str] | None
) -> None:
    """
    Refuse, with a 403, a modify that would add a protected label.

    When the setting is misconfigured (config.protected_labels_misconfigured),
    refuse with a 503 a modify that adds any label at all.

    Called before anything else is done with the request: no call to Gmail
    (not even the reads that fill in an approval prompt) and no approval
    prompt, so no confirmation mode and no operator approval lets it through.
    The message says "policy" and avoids the word "operator": callers read
    "rejected by operator" as a declined approval, which this is not.

    This is the one allowed route that can put a label on a message. A route
    added later that can do the same needs this check too
    (tests/test_protected_labels.py pins the routes that are not allowed).
    """
    config = get_config()
    refused = protected_among(add_ids, config.protected_label_ids)
    key_name = getattr(request.state, "api_key_name", "unknown")
    if not refused:
        if add_ids and config.protected_labels_misconfigured:
            # Startup found an entry that is not a label id. Which label it was
            # meant for is unknown, so no add can be shown to be safe.
            logger.error(
                f"Refused to add label(s) to message {message_id} (key: {key_name}): "
                f"{PROTECTED_LABELS_ENV} is misconfigured, see the startup log"
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "proxy_error",
                    "message": f"The proxy's {PROTECTED_LABELS_ENV} setting is "
                    "misconfigured, so it is refusing every request that adds a "
                    "label until its operator fixes it. Removing labels still works.",
                },
            )
        return
    logger.warning(
        f"Refused to add protected label(s) {', '.join(refused)} to message "
        f"{message_id} (key: {key_name})"
    )
    raise HTTPException(
        status_code=403,
        detail={
            "error": "forbidden",
            "message": "Refused by policy: adding a protected label "
            f"({', '.join(refused)}) is not allowed through the proxy. "
            "It is applied by hand in Gmail. This is not a declined approval "
            "and asking again will not change it.",
        },
    )


@router.post("/{user_id}/messages/{message_id}/modify")
async def modify_message(
    request: Request,
    user_id: str,
    message_id: str,
    body: ModifyMessageRequest,
):
    """Modify labels on a message."""
    user_id = validate_user_id(user_id)
    message_id = validate_resource_id(message_id, "message")
    path = f"/gmail/v1/users/{user_id}/messages/{message_id}/modify"
    # Label IDs have the form path IDs have (TRASH, CATEGORY_SOCIAL, Label_12), and
    # anything else is refused: whether Gmail would read a near-miss such as TRASH with
    # a zero-width space as TRASH is undocumented, and the gate below must not depend
    # on it (review of #29, B2).
    # First, so that a malformed id elsewhere in the request cannot turn an
    # attempt on a protected label into an unremarked 400. What it repeats in
    # the log and the answer is only ids equal to a protected one.
    _refuse_protected_label_adds(request, message_id, body.addLabelIds)
    for label in (body.addLabelIds or []) + (body.removeLabelIds or []):
        validate_resource_id(label, "label")

    # Only fetch display metadata when confirmation will actually be shown
    add_names = body.addLabelIds
    remove_names = body.removeLabelIds
    sender = None
    subject = None
    operation_type = label_operation_type(body.addLabelIds, body.removeLabelIds)

    if requires_confirmation("POST", True, operation_type):
        # Resolve label IDs to human-readable names
        all_ids = (body.addLabelIds or []) + (body.removeLabelIds or [])
        if all_ids:
            resolved = await _resolve_label_names(user_id, all_ids)
            id_to_name = dict(zip(all_ids, resolved, strict=True))
            add_names = [id_to_name[lid] for lid in body.addLabelIds] if body.addLabelIds else None
            remove_names = (
                [id_to_name[lid] for lid in body.removeLabelIds] if body.removeLabelIds else None
            )

        # Fetch message metadata (sender/subject)
        sender, subject = await _fetch_message_metadata(user_id, message_id)

    # Label operations don't require confirmation in default (MODIFY) mode,
    # except one that adds or removes TRASH or SPAM (see label_operation_type)
    await handle_confirmation(
        request,
        "POST",
        path,
        is_modify=True,
        labels_to_add=add_names,
        labels_to_remove=remove_names,
        message_sender=sender,
        message_subject=subject,
        operation_type=operation_type,
    )

    client = get_gmail_client()
    try:
        response = await client.request(
            "POST",
            path,
            json_body=body.model_dump(exclude_none=True),
        )
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.post("/{user_id}/messages/{message_id}/trash")
async def trash_message(request: Request, user_id: str, message_id: str):
    """Move a message to trash."""
    user_id = validate_user_id(user_id)
    message_id = validate_resource_id(message_id, "message")
    path = f"/gmail/v1/users/{user_id}/messages/{message_id}/trash"

    # Fetch message metadata for confirmation display (only when needed)
    sender, subject = None, None
    if requires_confirmation("POST", True, "trash"):
        sender, subject = await _fetch_message_metadata(user_id, message_id)

    await handle_confirmation(
        request,
        "POST",
        path,
        is_modify=True,
        message_sender=sender,
        message_subject=subject,
        operation_type="trash",
    )

    client = get_gmail_client()
    try:
        response = await client.request("POST", path)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.post("/{user_id}/messages/{message_id}/untrash")
async def untrash_message(request: Request, user_id: str, message_id: str):
    """Remove a message from trash."""
    user_id = validate_user_id(user_id)
    message_id = validate_resource_id(message_id, "message")
    path = f"/gmail/v1/users/{user_id}/messages/{message_id}/untrash"

    # Fetch message metadata for confirmation display (only when needed)
    sender, subject = None, None
    if requires_confirmation("POST", True, "untrash"):
        sender, subject = await _fetch_message_metadata(user_id, message_id)

    await handle_confirmation(
        request,
        "POST",
        path,
        is_modify=True,
        message_sender=sender,
        message_subject=subject,
        operation_type="untrash",
    )

    client = get_gmail_client()
    try:
        response = await client.request("POST", path)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


# =============================================================================
# DRAFT OPERATIONS
# =============================================================================


@router.get("/{user_id}/drafts")
async def list_drafts(
    request: Request,
    user_id: str,
    maxResults: Annotated[int | None, Query()] = None,
    pageToken: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
):
    """List drafts in the user's mailbox."""
    user_id = validate_user_id(user_id)
    path = f"/gmail/v1/users/{user_id}/drafts"

    await handle_confirmation(request, "GET", path, is_modify=False)

    params = {}
    if maxResults is not None:
        params["maxResults"] = maxResults
    if pageToken is not None:
        params["pageToken"] = pageToken
    if q is not None:
        params["q"] = q

    client = get_gmail_client()
    try:
        response = await client.request("GET", path, params=params or None)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.get("/{user_id}/drafts/{draft_id}")
async def get_draft(
    request: Request,
    user_id: str,
    draft_id: str,
    format: Annotated[str | None, Query()] = None,
):
    """Get a specific draft by ID."""
    user_id = validate_user_id(user_id)
    draft_id = validate_resource_id(draft_id, "draft")
    path = f"/gmail/v1/users/{user_id}/drafts/{draft_id}"

    await handle_confirmation(request, "GET", path, is_modify=False)

    params = {}
    if format is not None:
        params["format"] = format

    client = get_gmail_client()
    try:
        response = await client.request("GET", path, params=params or None)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.post("/{user_id}/drafts")
async def create_draft(
    request: Request,
    user_id: str,
    body: DraftRequest,
):
    """Create a new draft."""
    user_id = validate_user_id(user_id)
    if body.message.threadId is not None:
        validate_resource_id(body.message.threadId, "thread")
    path = f"/gmail/v1/users/{user_id}/drafts"

    await handle_confirmation(
        request,
        "POST",
        path,
        is_modify=False,
        draft_thread_id=body.message.threadId,
    )

    client = get_gmail_client()
    try:
        response = await client.request(
            "POST",
            path,
            json_body=body.gmail_payload(),
        )
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.put("/{user_id}/drafts/{draft_id}")
async def update_draft(
    request: Request,
    user_id: str,
    draft_id: str,
    body: DraftRequest,
):
    """Update an existing draft."""
    user_id = validate_user_id(user_id)
    draft_id = validate_resource_id(draft_id, "draft")
    if body.message.threadId is not None:
        validate_resource_id(body.message.threadId, "thread")
    path = f"/gmail/v1/users/{user_id}/drafts/{draft_id}"

    await handle_confirmation(
        request,
        "PUT",
        path,
        is_modify=False,
        draft_thread_id=body.message.threadId,
    )

    client = get_gmail_client()
    try:
        response = await client.request(
            "PUT",
            path,
            json_body=body.gmail_payload(),
        )
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e


@router.delete("/{user_id}/drafts/{draft_id}")
async def delete_draft(
    request: Request,
    user_id: str,
    draft_id: str,
):
    """Delete a draft."""
    user_id = validate_user_id(user_id)
    draft_id = validate_resource_id(draft_id, "draft")
    path = f"/gmail/v1/users/{user_id}/drafts/{draft_id}"

    await handle_confirmation(request, "DELETE", path, is_modify=False)

    client = get_gmail_client()
    try:
        response = await client.request("DELETE", path)
        if response.status_code == 204:
            return JSONResponse(status_code=204, content=None)
        return await forward_response(response)
    except RuntimeError as e:
        logger.error(f"Backend communication error: {e}")
        raise HTTPException(
            status_code=502,
            detail={"error": "backend_error", "message": str(e)},
        ) from e
