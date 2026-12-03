"""Tests for web-based approval API handlers."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from api_proxy.approval.handlers import router
from api_proxy.approval.password import hash_password
from api_proxy.config import Config, ConfirmationMode, set_config
from api_proxy.confirmation import ConfirmationOutcome
from api_proxy.main import app
from api_proxy.web_confirmation import get_web_queue, reset_web_queue

# A fake password: these tests act as the logged-in approval page (the login
# itself is tested in test_approval_login.py).
FAKE_PASSWORD = "fake-approval-password-1"
FAKE_HASH = hash_password(FAKE_PASSWORD, n=2**4)


@pytest.fixture
def config_web_confirm(temp_dir, api_keys_file, token_file):
    """Configure for web confirmation."""
    config = Config(
        api_keys_file=api_keys_file,
        token_file=token_file,
        confirmation_mode=ConfirmationMode.MODIFY,
        confirmation_timeout=5.0,
        web_confirmation=True,
        approval_password_hash=FAKE_HASH,
    )
    set_config(config)
    return config


@pytest.fixture
def web_client(config_web_confirm):
    """Create test client with approval router enabled."""
    reset_web_queue()
    # Mount the approval router for this test only. The old guard
    # (`router not in app.routes`) compared an APIRouter with Route objects,
    # was always true, and left one more set of /approval routes on the shared
    # app after every test, so later tests saw them depending on order.
    routes_before = list(app.router.routes)
    app.include_router(router)
    # The page's own script sends X-Approval-UI on approve and reject.
    client = TestClient(app, headers={"X-Approval-UI": "1"})
    assert client.post("/approval/login", data={"password": FAKE_PASSWORD}).status_code == 200
    yield client
    app.router.routes[:] = routes_before


class TestApprovalQueueEndpoint:
    """Tests for GET /approval/api/queue endpoint."""

    def test_get_queue_empty(self, web_client):
        """Empty queue should return empty list."""
        response = web_client.get("/approval/api/queue")
        assert response.status_code == 200
        data = response.json()
        assert data["pending"] == []

    def test_get_queue_with_pending_request(self, web_client, config_web_confirm):
        """Queue with pending request should return request details."""
        queue = get_web_queue()

        # Add request in background
        async def add_request():
            return await queue.add_request(
                method="POST",
                path="/gmail/v1/users/me/messages/123/modify",
                labels_to_add=["STARRED"],
            )

        loop = asyncio.new_event_loop()
        task = loop.create_task(add_request())

        # Wait a moment for request to be added
        loop.run_until_complete(asyncio.sleep(0.05))

        try:
            response = web_client.get("/approval/api/queue")
            assert response.status_code == 200
            data = response.json()
            assert len(data["pending"]) == 1

            req = data["pending"][0]
            assert req["method"] == "POST"
            assert req["path"] == "/gmail/v1/users/me/messages/123/modify"
            assert req["labels_to_add"] == ["STARRED"]
            assert "id" in req
            assert "created_at" in req
        finally:
            task.cancel()
            try:
                loop.run_until_complete(task)
            except asyncio.CancelledError:
                pass
            loop.close()


class TestApproveEndpoint:
    """Tests for POST /approval/api/{request_id}/approve endpoint."""

    def test_approve_request(self, web_client, config_web_confirm):
        """Approving request should return success and resolve request."""
        queue = get_web_queue()
        result_holder = {}

        async def add_and_wait():
            result = await queue.add_request(
                method="POST",
                path="/test",
            )
            result_holder["result"] = result

        loop = asyncio.new_event_loop()
        task = loop.create_task(add_and_wait())
        loop.run_until_complete(asyncio.sleep(0.05))

        try:
            # Get request ID
            pending = loop.run_until_complete(queue.get_pending())
            request_id = pending[0]["id"]

            # Approve via API
            response = web_client.post(f"/approval/api/{request_id}/approve")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["message"] == "Request approved"

            # Wait for result
            loop.run_until_complete(task)
            assert result_holder["result"] is ConfirmationOutcome.APPROVED
        finally:
            loop.close()

    def test_approve_nonexistent_returns_404(self, web_client):
        """Approving non-existent request should return 404."""
        response = web_client.post("/approval/api/nonexistent-id/approve")
        assert response.status_code == 404


class TestRejectEndpoint:
    """Tests for POST /approval/api/{request_id}/reject endpoint."""

    def test_reject_request(self, web_client, config_web_confirm):
        """Rejecting request should return success and resolve request as REJECTED."""
        queue = get_web_queue()
        result_holder = {}

        async def add_and_wait():
            result = await queue.add_request(
                method="POST",
                path="/test",
            )
            result_holder["result"] = result

        loop = asyncio.new_event_loop()
        task = loop.create_task(add_and_wait())
        loop.run_until_complete(asyncio.sleep(0.05))

        try:
            # Get request ID
            pending = loop.run_until_complete(queue.get_pending())
            request_id = pending[0]["id"]

            # Reject via API
            response = web_client.post(f"/approval/api/{request_id}/reject")
            assert response.status_code == 200
            data = response.json()
            assert data["success"] is True
            assert data["message"] == "Request rejected"

            # Wait for result
            loop.run_until_complete(task)
            assert result_holder["result"] is ConfirmationOutcome.REJECTED
        finally:
            loop.close()

    def test_reject_nonexistent_returns_404(self, web_client):
        """Rejecting non-existent request should return 404."""
        response = web_client.post("/approval/api/nonexistent-id/reject")
        assert response.status_code == 404


class TestApprovalUI:
    """Tests for GET /approval/ UI endpoint."""

    def test_approval_ui_returns_html(self, web_client):
        """UI endpoint should return HTML page."""
        response = web_client.get("/approval/")
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "API Proxy Approval Queue" in response.text
