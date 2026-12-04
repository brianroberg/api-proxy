"""Pytest fixtures for API proxy tests."""

import errno
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient
from httpx import Response

from api_proxy.config import Config, ConfirmationMode, set_config
from api_proxy.main import app


@pytest.fixture(autouse=True)
def _no_real_ntfy_sends(monkeypatch):
    """
    Never let a test push a real ntfy notification.

    With NTFY_TOKEN unset, notifications are disabled entirely; patching the
    network-touching _send is belt-and-braces for tests that opt back in by
    setting the token.
    """
    monkeypatch.delenv("NTFY_TOKEN", raising=False)
    monkeypatch.setattr("api_proxy.notifications._send", AsyncMock())


@pytest.fixture(autouse=True)
def _fresh_approval_state():
    """Reset the module-level confirmation handler, web queue and notification
    state around every test. Nothing did: one set_web_queue() call (what main()
    does under --web-confirm) made 8 later calendar tests fail."""
    from api_proxy import confirmation, notifications, web_confirmation
    from api_proxy.approval import login

    def _reset():
        confirmation.reset_confirmation_handler()
        web_confirmation.reset_web_queue()
        notifications.reset_notification_state()
        login.reset_login_state()

    _reset()
    yield
    _reset()


@pytest.fixture(autouse=True)
def _fresh_backend_clients(monkeypatch):
    """Start every test without a cached Gmail/Calendar client.

    Both modules keep a process-wide client whose credentials load once, so
    without this each test silently reused credentials loaded from an earlier
    test's token file: backend-auth failures could not be tested, and anything
    that did test them would pass or fail depending on test order.
    """
    monkeypatch.setattr("api_proxy.gmail.client._client", None)
    monkeypatch.setattr("api_proxy.calendar.client._client", None)


@pytest.fixture
def temp_dir():
    """Create a temporary directory for test files."""
    with tempfile.TemporaryDirectory() as tmpdir:
        yield Path(tmpdir)


# Holds the keys-file lock from a separate process, as the api-proxy-keys CLI
# does against the server. Prints "held" once it has the lock.
_HOLD_LOCK = """
import sys, time
from pathlib import Path
from api_proxy.auth import APIKeyManager
with APIKeyManager(Path(sys.argv[1]))._locked():
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""


@pytest.fixture
def lock_holder():
    """Start a separate process holding the keys-file lock for `seconds`."""
    procs = []

    def start(keys_file, seconds):
        proc = subprocess.Popen(
            [sys.executable, "-c", _HOLD_LOCK, str(keys_file), str(seconds)],
            stdout=subprocess.PIPE,
            text=True,
        )
        procs.append(proc)
        assert proc.stdout.readline().strip() == "held"
        return proc

    yield start
    for proc in procs:
        proc.kill()
        proc.wait()
        proc.stdout.close()


@pytest.fixture(
    params=[
        "directory",
        pytest.param(
            "read-only",
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes"),
        ),
        "flock-unsupported",
    ]
)
def break_keys_lock(request, monkeypatch):
    """Make the keys-file lock impossible to take, three ways: the lock path
    is a directory, the lock file is not writable by this user, or flock()
    itself fails as it does on a filesystem without lock support."""

    def _break(keys_file):
        lock_file = keys_file.with_name(keys_file.name + ".lock")
        if request.param == "directory":
            lock_file.unlink(missing_ok=True)
            lock_file.mkdir()
        elif request.param == "read-only":
            lock_file.touch()
            lock_file.chmod(0o400)
        else:

            def no_locks(fd, operation):
                raise OSError(errno.ENOLCK, "No locks available")

            monkeypatch.setattr("api_proxy.auth.fcntl.flock", no_locks)

    return _break


@pytest.fixture
def api_keys_file(temp_dir):
    """Create a temporary API keys file with a test key."""
    keys_file = temp_dir / "api_keys.json"
    keys_data = {
        "keys": {
            "aproxy_testkey1234567890abcdefghij": {
                "name": "test-key",
                "created_at": "2025-01-15T10:30:00Z",
                "last_used_at": None,
                "enabled": True,
            },
            "aproxy_disabledkey890abcdefghijklm": {
                "name": "disabled-key",
                "created_at": "2025-01-15T10:30:00Z",
                "last_used_at": None,
                "enabled": False,
            },
        }
    }
    keys_file.write_text(json.dumps(keys_data))
    return keys_file


@pytest.fixture
def token_file(temp_dir):
    """Create a temporary token file with mock credentials."""
    token_path = temp_dir / "token.json"
    token_data = {
        "token": "mock_access_token",
        "refresh_token": "mock_refresh_token",
        "token_uri": "https://oauth2.googleapis.com/token",
        "client_id": "mock_client_id",
        "client_secret": "mock_client_secret",
        "scopes": ["https://www.googleapis.com/auth/gmail.modify"],
    }
    token_path.write_text(json.dumps(token_data))
    return token_path


@pytest.fixture
def test_config(api_keys_file, token_file):
    """Create and set a test configuration."""
    config = Config(
        host="127.0.0.1",
        port=8000,
        api_keys_file=api_keys_file,
        token_file=token_file,
        confirmation_mode=ConfirmationMode.NONE,  # Disable confirmation for most tests
        confirmation_timeout=1.0,
    )
    set_config(config)
    return config


@pytest.fixture
def client(test_config):
    """Create a test client for the FastAPI app."""
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def valid_api_key():
    """Return a valid API key for testing."""
    return "aproxy_testkey1234567890abcdefghij"


@pytest.fixture
def disabled_api_key():
    """Return a disabled API key for testing."""
    return "aproxy_disabledkey890abcdefghijklm"


@pytest.fixture
def auth_headers(valid_api_key):
    """Return headers with valid authentication."""
    return {"Authorization": f"Bearer {valid_api_key}"}


# =============================================================================
# GMAIL API MOCK FIXTURES
# =============================================================================


@pytest.fixture
def mock_gmail_response():
    """Factory fixture for creating mock Gmail API responses."""

    def _create_response(status_code: int = 200, json_data: dict | None = None):
        response = MagicMock(spec=Response)
        response.status_code = status_code
        response.json.return_value = json_data or {}
        return response

    return _create_response


@pytest.fixture
def mock_messages_list():
    """Mock response for messages.list."""
    return {
        "messages": [
            {"id": "msg1", "threadId": "thread1"},
            {"id": "msg2", "threadId": "thread2"},
        ],
        "resultSizeEstimate": 2,
    }


@pytest.fixture
def mock_message():
    """Mock response for messages.get."""
    return {
        "id": "msg1",
        "threadId": "thread1",
        "labelIds": ["INBOX", "UNREAD"],
        "snippet": "This is a test message...",
        "payload": {
            "headers": [
                {"name": "From", "value": "sender@example.com"},
                {"name": "To", "value": "recipient@example.com"},
                {"name": "Subject", "value": "Test Subject"},
            ]
        },
    }


@pytest.fixture
def mock_labels_list():
    """Mock response for labels.list."""
    return {
        "labels": [
            {"id": "INBOX", "name": "INBOX", "type": "system"},
            {"id": "SENT", "name": "SENT", "type": "system"},
            {"id": "Label_1", "name": "Custom Label", "type": "user"},
        ]
    }


@pytest.fixture
def mock_label():
    """Mock response for labels.get."""
    return {
        "id": "Label_1",
        "name": "Custom Label",
        "type": "user",
        "messagesTotal": 10,
        "messagesUnread": 3,
    }


@pytest.fixture
def mock_modify_response():
    """Mock response for messages.modify."""
    return {
        "id": "msg1",
        "threadId": "thread1",
        "labelIds": ["INBOX", "STARRED"],
    }


# =============================================================================
# CONFIRMATION MODE FIXTURES
# =============================================================================


@pytest.fixture
def config_confirm_all(api_keys_file, token_file):
    """Configuration with confirmation required for all operations."""
    config = Config(
        api_keys_file=api_keys_file,
        token_file=token_file,
        confirmation_mode=ConfirmationMode.ALL,
        confirmation_timeout=1.0,
    )
    set_config(config)
    return config


@pytest.fixture
def config_confirm_modify(api_keys_file, token_file):
    """Configuration with confirmation required for modify operations only."""
    config = Config(
        api_keys_file=api_keys_file,
        token_file=token_file,
        confirmation_mode=ConfirmationMode.MODIFY,
        confirmation_timeout=1.0,
    )
    set_config(config)
    return config


@pytest.fixture
def config_no_confirm(api_keys_file, token_file):
    """Configuration with no confirmation required."""
    config = Config(
        api_keys_file=api_keys_file,
        token_file=token_file,
        confirmation_mode=ConfirmationMode.NONE,
        confirmation_timeout=1.0,
    )
    set_config(config)
    return config


# =============================================================================
# CALENDAR API MOCK FIXTURES
# =============================================================================


@pytest.fixture
def mock_calendar_response():
    """Factory fixture for creating mock Calendar API responses."""

    def _create_response(status_code: int = 200, json_data: dict | None = None):
        response = MagicMock(spec=Response)
        response.status_code = status_code
        response.json.return_value = json_data or {}
        return response

    return _create_response


@pytest.fixture
def mock_calendar_list():
    """Mock response for calendarList.list."""
    return {
        "kind": "calendar#calendarList",
        "items": [
            {
                "id": "primary",
                "summary": "My Calendar",
                "timeZone": "America/New_York",
                "accessRole": "owner",
                "primary": True,
            },
            {
                "id": "work@group.calendar.google.com",
                "summary": "Work Calendar",
                "timeZone": "America/New_York",
                "accessRole": "writer",
            },
        ],
    }


@pytest.fixture
def mock_calendar():
    """Mock response for calendars.get."""
    return {
        "id": "primary",
        "summary": "My Calendar",
        "description": "Personal calendar",
        "timeZone": "America/New_York",
    }


@pytest.fixture
def mock_events_list():
    """Mock response for events.list."""
    return {
        "kind": "calendar#events",
        "summary": "My Calendar",
        "timeZone": "America/New_York",
        "items": [
            {
                "id": "event1",
                "summary": "Meeting",
                "start": {"dateTime": "2025-01-20T10:00:00-05:00"},
                "end": {"dateTime": "2025-01-20T11:00:00-05:00"},
            },
            {
                "id": "event2",
                "summary": "Lunch",
                "start": {"date": "2025-01-20"},
                "end": {"date": "2025-01-20"},
            },
        ],
    }


@pytest.fixture
def mock_event():
    """Mock response for events.get."""
    return {
        "id": "event1",
        "status": "confirmed",
        "summary": "Meeting",
        "description": "Weekly sync",
        "location": "Conference Room A",
        "start": {"dateTime": "2025-01-20T10:00:00-05:00", "timeZone": "America/New_York"},
        "end": {"dateTime": "2025-01-20T11:00:00-05:00", "timeZone": "America/New_York"},
        "attendees": [
            {"email": "alice@example.com", "responseStatus": "accepted"},
            {"email": "bob@example.com", "responseStatus": "needsAction"},
        ],
    }


@pytest.fixture
def mock_created_event():
    """Mock response for events.insert."""
    return {
        "id": "newevent123",
        "status": "confirmed",
        "summary": "New Meeting",
        "htmlLink": "https://calendar.google.com/calendar/event?eid=xxx",
        "start": {"dateTime": "2025-01-21T14:00:00-05:00"},
        "end": {"dateTime": "2025-01-21T15:00:00-05:00"},
    }
