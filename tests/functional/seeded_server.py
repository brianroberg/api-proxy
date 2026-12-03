"""A seeded, throwaway api-proxy for the browser regression pass.

Web confirmation on, a fake approval-page password, and one pending request per
kind the approval page renders, all fictional. There are no Google credentials, and
the server drops NTFY_TOKEN from its own environment before it starts, however it
is started: approving or rejecting a seeded request resolves it and sends nothing
anywhere (tests/test_seeded_server.py). Started by tests/functional/conftest.py through regression-kit's
live_app fixture; never pointed at a real deployment.

    python -m tests.functional.seeded_server --port 8765 --dir /tmp/scratch
"""

import argparse
import asyncio
import os
from pathlib import Path

import uvicorn

from api_proxy.approval.handlers import router as approval_router
from api_proxy.approval.password import hash_password
from api_proxy.config import Config, ConfirmationMode, set_config
from api_proxy.confirmation import set_web_queue
from api_proxy.main import app
from api_proxy.notifications import NTFY_TOKEN_ENV
from api_proxy.web_confirmation import get_web_queue

FAKE_PASSWORD = "fake-approval-password-1"

# One per kind of card, fictional names and ids (900000 and up).
SEED = [
    {
        "method": "DELETE",
        "path": "/calendar/v3/calendars/primary/events/evt900001",
        "event_summary": "Fictional planning meeting",
        "event_attendees": ["avery.anderson@example.com"],
        "send_updates": "all",
    },
    {
        "method": "POST",
        "path": "/gmail/v1/users/me/messages/msg900002/trash",
        "message_sender": "Blake Brown <blake.brown@example.com>",
        "message_subject": "Fictional newsletter",
    },
    {
        "method": "POST",
        "path": "/gmail/v1/users/me/messages/msg900003/modify",
        "labels_to_add": ["TRASH"],
        "message_sender": "Casey Clark <casey.clark@example.com>",
        "message_subject": "Fictional receipt",
    },
    {
        # Read by the trash-row test only, so no other test's approve or reject can
        # remove it first, whatever order the tests run in.
        "method": "POST",
        "path": "/gmail/v1/users/me/messages/msg900004/modify",
        "labels_to_add": ["TRASH"],
        "message_sender": "Drew Diaz <drew.diaz@example.com>",
        "message_subject": "Fictional invoice",
    },
]


async def serve(port: int, scratch: Path) -> None:
    # Started by hand from a shell that holds the real token, the seeded requests
    # would otherwise go out as approval pushes (review of #29, C5).
    os.environ.pop(NTFY_TOKEN_ENV, None)
    set_config(
        Config(
            host="127.0.0.1",
            port=port,
            api_keys_file=scratch / "api_keys.json",
            token_file=scratch / "token.json",
            confirmation_mode=ConfirmationMode.MODIFY,
            confirmation_timeout=None,  # seeded requests wait for the whole pass
            web_confirmation=True,
            approval_password_hash=hash_password(FAKE_PASSWORD, n=2**4),
        )
    )
    queue = get_web_queue()
    set_web_queue(queue)
    app.include_router(approval_router)
    server = uvicorn.Server(
        uvicorn.Config(app, host="127.0.0.1", port=port, proxy_headers=False, log_level="info")
    )
    seeded = [asyncio.create_task(queue.add_request(**request)) for request in SEED]
    try:
        await server.serve()
    finally:
        for task in seeded:
            task.cancel()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--dir", type=Path, required=True)
    args = parser.parse_args()
    asyncio.run(serve(args.port, args.dir))


if __name__ == "__main__":
    main()
