"""Create-only approval exemption for calendar events (issue #28): the gate.

A calendar listed in APPROVAL_EXEMPT_CREATE_CALENDARS lets ``POST
/calendars/{id}/events`` skip the approval gate, and nothing else: updates,
patches, deletes and RSVPs on that calendar still wait for the operator. The
exemption exists only together with the create log (tests/test_create_log.py),
so without a log path it does nothing.

All ids, titles and addresses here are synthetic.
"""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api_proxy.config import Config, ConfirmationMode, set_config
from api_proxy.confirmation import ConfirmationOutcome

CREATE_EXEMPT_ID = "primary"
OTHER_ID = "c_900000synthetic@group.calendar.google.com"

EVENT_BODY = {
    "summary": "Synthetic planning block",
    "start": {"dateTime": "2031-03-04T14:00:00-05:00"},
    "end": {"dateTime": "2031-03-04T15:00:00-05:00"},
}


def _config(
    api_keys_file,
    token_file,
    tmp_path,
    create_exempt=(CREATE_EXEMPT_ID,),
    mode=ConfirmationMode.MODIFY,
    with_log=True,
):
    config = Config(
        api_keys_file=api_keys_file,
        token_file=token_file,
        confirmation_mode=mode,
        confirmation_timeout=1.0,
        approval_exempt_create_calendars=frozenset(create_exempt),
        event_create_log=(tmp_path / "event-creates.jsonl") if with_log else None,
    )
    set_config(config)
    return config


@pytest.fixture
def gate():
    """Backend client mock and a confirmation handler mock that rejects."""
    with (
        patch("api_proxy.calendar.handlers.get_calendar_client") as mock_get_client,
        patch("api_proxy.calendar.handlers.get_confirmation_handler") as mock_get_handler,
    ):
        mock_client = AsyncMock()
        mock_client.request.return_value = MagicMock(
            status_code=200, json=lambda: {"id": "evt900001"}
        )
        mock_get_client.return_value = mock_client
        mock_handler = AsyncMock()
        mock_handler.confirm = AsyncMock(return_value=ConfirmationOutcome.REJECTED)
        mock_get_handler.return_value = mock_handler
        yield mock_client, mock_handler


def _methods_sent(mock_client):
    return [c.args[0] for c in mock_client.request.await_args_list]


class TestCreateSkipsTheGate:
    def test_create_on_a_listed_calendar_is_sent_without_asking(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate
    ):
        _config(api_keys_file, token_file, tmp_path)
        mock_client, mock_handler = gate

        response = client.post(
            f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events",
            json=EVENT_BODY,
            headers=auth_headers,
        )

        assert response.status_code == 200
        mock_handler.confirm.assert_not_awaited()
        assert _methods_sent(mock_client) == ["POST"]

    def test_create_skips_the_gate_in_confirm_all_mode_too(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate
    ):
        _config(api_keys_file, token_file, tmp_path, mode=ConfirmationMode.ALL)
        mock_client, mock_handler = gate

        response = client.post(
            f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events",
            json=EVENT_BODY,
            headers=auth_headers,
        )

        assert response.status_code == 200
        mock_handler.confirm.assert_not_awaited()


class TestEverythingElseStillWaits:
    @pytest.mark.parametrize(
        ("method", "kwargs"),
        [
            pytest.param("put", {"json": EVENT_BODY}, id="update"),
            pytest.param("patch", {"json": EVENT_BODY}, id="patch"),
            pytest.param("delete", {}, id="delete"),
        ],
    )
    def test_edit_or_delete_on_a_create_exempt_calendar_still_queues(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate, method, kwargs
    ):
        _config(api_keys_file, token_file, tmp_path)
        mock_client, mock_handler = gate

        response = getattr(client, method)(
            f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events/evt900001",
            headers=auth_headers,
            **kwargs,
        )

        assert response.status_code == 403
        mock_handler.confirm.assert_awaited_once()
        # The write itself never went out (DELETE reads the event first).
        assert method.upper() not in _methods_sent(mock_client)

    def test_rsvp_on_a_create_exempt_calendar_still_queues(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate
    ):
        """/respond is a POST as well, so the exemption must not go by method."""
        _config(api_keys_file, token_file, tmp_path)
        mock_client, mock_handler = gate
        event = {
            "id": "evt900001",
            "summary": "Synthetic invitation",
            "attendees": [{"email": "owner@example.com", "responseStatus": "needsAction"}],
        }
        mock_client.request.side_effect = [
            MagicMock(status_code=200, json=lambda: event),
            MagicMock(status_code=200, json=lambda: {"id": "owner@example.com"}),
            MagicMock(status_code=200, json=lambda: event),
        ]

        response = client.post(
            f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events/evt900001/respond",
            json={"responseStatus": "accepted"},
            headers=auth_headers,
        )

        assert response.status_code == 403
        mock_handler.confirm.assert_awaited_once()
        assert _methods_sent(mock_client) == ["GET", "GET"]

    def test_create_on_a_calendar_not_listed_still_queues(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate
    ):
        _config(api_keys_file, token_file, tmp_path)
        mock_client, mock_handler = gate

        response = client.post(
            f"/calendar/v3/calendars/{OTHER_ID}/events", json=EVENT_BODY, headers=auth_headers
        )

        assert response.status_code == 403
        mock_handler.confirm.assert_awaited_once()
        mock_client.request.assert_not_awaited()

    def test_an_empty_list_exempts_nothing(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate
    ):
        _config(api_keys_file, token_file, tmp_path, create_exempt=())
        mock_client, mock_handler = gate

        response = client.post(
            f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events",
            json=EVENT_BODY,
            headers=auth_headers,
        )

        assert response.status_code == 403
        mock_handler.confirm.assert_awaited_once()
        mock_client.request.assert_not_awaited()

    @pytest.mark.parametrize(
        "near_miss",
        [
            pytest.param("Primary", id="case"),
            pytest.param("x" + OTHER_ID, id="superstring"),
            pytest.param(OTHER_ID.removeprefix("c_"), id="substring"),
        ],
    )
    def test_matching_is_exact(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate, near_miss
    ):
        _config(api_keys_file, token_file, tmp_path, create_exempt=(CREATE_EXEMPT_ID, OTHER_ID))
        mock_client, mock_handler = gate

        response = client.post(
            f"/calendar/v3/calendars/{near_miss}/events", json=EVENT_BODY, headers=auth_headers
        )

        # "Primary" fails calendar-id validation (400); the others queue (403).
        assert response.status_code in (400, 403)
        mock_client.request.assert_not_awaited()

    def test_a_create_that_would_send_invitations_still_queues(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate
    ):
        _config(api_keys_file, token_file, tmp_path)
        mock_client, mock_handler = gate

        response = client.post(
            f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events?sendUpdates=all",
            json=EVENT_BODY,
            headers=auth_headers,
        )

        assert response.status_code == 403
        mock_handler.confirm.assert_awaited_once()
        mock_client.request.assert_not_awaited()

    def test_a_create_with_attendees_is_still_refused_outright(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate
    ):
        _config(api_keys_file, token_file, tmp_path)
        mock_client, mock_handler = gate

        response = client.post(
            f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events",
            json={**EVENT_BODY, "attendees": [{"email": "guest@example.com"}]},
            headers=auth_headers,
        )

        assert response.status_code == 403
        assert "attendees" in response.json()["message"]
        mock_handler.confirm.assert_not_awaited()
        mock_client.request.assert_not_awaited()


class TestACalendarInBothLists:
    @pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
    def test_the_full_exemption_still_covers_every_write(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate, method
    ):
        """Listing a calendar for creates must not narrow a full exemption it already has."""
        config = _config(api_keys_file, token_file, tmp_path)
        config.approval_exempt_calendars = frozenset({CREATE_EXEMPT_ID})
        mock_client, mock_handler = gate
        url = f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events"
        if method != "post":
            url += "/evt900001"
        kwargs = {} if method == "delete" else {"json": EVENT_BODY}

        response = getattr(client, method)(url, headers=auth_headers, **kwargs)

        assert response.status_code == 200
        mock_handler.confirm.assert_not_awaited()
        assert _methods_sent(mock_client)[-1] == method.upper()


class TestNoRecordNoExemption:
    def test_without_a_create_log_the_listed_calendar_still_queues(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, gate
    ):
        """The exemption is conditional on the record: no log path, no bypass."""
        _config(api_keys_file, token_file, tmp_path, with_log=False)
        mock_client, mock_handler = gate

        response = client.post(
            f"/calendar/v3/calendars/{CREATE_EXEMPT_ID}/events",
            json=EVENT_BODY,
            headers=auth_headers,
        )

        assert response.status_code == 403
        mock_handler.confirm.assert_awaited_once()
        mock_client.request.assert_not_awaited()


class TestACalendarIdEndsWhereItEnds:
    """`$` also matches before a final newline, so `id\\n` passed validation
    and reached the approval prompt and the log with the newline in it."""

    @pytest.mark.parametrize("calendar_id", ["team@example.com\n", "primary\n"])
    def test_a_trailing_newline_is_not_a_calendar_id(self, calendar_id):
        from fastapi import HTTPException

        from api_proxy.calendar.handlers import validate_calendar_id

        with pytest.raises(HTTPException) as refused:
            validate_calendar_id(calendar_id)
        assert refused.value.status_code == 400

    @pytest.mark.parametrize("calendar_id", ["team@example.com", "primary"])
    def test_an_ordinary_id_still_passes(self, calendar_id):
        from api_proxy.calendar.handlers import validate_calendar_id

        assert validate_calendar_id(calendar_id) == calendar_id
