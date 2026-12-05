"""The event create log (issue #28): a record of every calendar event create.

Two JSON lines per create in an append-only file: an ``intent`` line written
before the request goes to Google, and a ``result`` line after it, joined by
``create_id``. The file is what the operator reads, perhaps months later, to
find and remove events that should not have been created.

All ids, titles and addresses here are synthetic.
"""

import asyncio
import json
import logging
import stat
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from api_proxy.calendar import create_log
from api_proxy.config import Config, ConfirmationMode, set_config
from api_proxy.confirmation import ConfirmationOutcome

LISTED = "primary"
FULLY_EXEMPT = "c_900001synthetic@group.calendar.google.com"
UNLISTED = "c_900002synthetic@group.calendar.google.com"

EVENT_BODY = {
    "summary": "Synthetic planning block",
    "start": {"dateTime": "2031-03-04T14:00:00-05:00"},
    "end": {"dateTime": "2031-03-04T15:00:00-05:00"},
}
NOW = datetime(2031, 3, 1, 12, 30, 45, tzinfo=UTC)


# =============================================================================
# The record shapes (pure)
# =============================================================================


class TestRecords:
    def test_a_recorded_time_names_its_zone_when_one_was_given(self):
        assert create_log.recorded_time("2031-03-04T14:00:00", "America/Chicago") == (
            "2031-03-04T14:00:00 America/Chicago"
        )
        assert create_log.recorded_time("2031-03-04T14:00:00-05:00", None) == (
            "2031-03-04T14:00:00-05:00"
        )
        assert create_log.recorded_time("2031-03-04", None) == "2031-03-04"
        assert create_log.recorded_time(None, "America/Chicago") is None
        assert create_log.recorded_time("2031-03-04T14:00:00", 7) == "2031-03-04T14:00:00"

    def test_intent_record_carries_what_identifies_the_event(self):
        record = create_log.intent_record(
            now=NOW,
            create_id="abc123",
            calendar_id=LISTED,
            summary="Synthetic planning block",
            start="2031-03-04T14:00:00-05:00",
            end="2031-03-04T15:00:00-05:00",
            recurring=False,
            key_name="synthetic-agent",
            gate="exempt_create",
        )
        assert record == {
            "ts": "2031-03-01T12:30:45Z",
            "phase": "intent",
            "create_id": "abc123",
            "calendar_id": LISTED,
            "summary": "Synthetic planning block",
            "start": "2031-03-04T14:00:00-05:00",
            "end": "2031-03-04T15:00:00-05:00",
            "recurring": False,
            "key_name": "synthetic-agent",
            "gate": "exempt_create",
        }

    def test_result_record_for_a_created_event(self):
        record = create_log.result_record(
            now=NOW, create_id="abc123", calendar_id=LISTED, status=200, event_id="evt900001"
        )
        assert record == {
            "ts": "2031-03-01T12:30:45Z",
            "phase": "result",
            "create_id": "abc123",
            "calendar_id": LISTED,
            "outcome": "created",
            "status": 200,
            "event_id": "evt900001",
            "error": None,
        }

    @pytest.mark.parametrize(
        ("status", "outcome"),
        [
            (200, "created"),
            (201, "created"),
            (400, "failed"),
            (403, "failed"),
            (404, "failed"),
            # A server-side failure does not say whether the event was stored.
            (500, "unknown"),
            (503, "unknown"),
            (302, "unknown"),
        ],
    )
    def test_outcome_follows_the_backend_status(self, status, outcome):
        record = create_log.result_record(
            now=NOW, create_id="a", calendar_id=LISTED, status=status, event_id=None
        )
        assert record["outcome"] == outcome

    def test_no_response_at_all_is_unknown_and_names_the_error(self):
        record = create_log.result_record(
            now=NOW, create_id="a", calendar_id=LISTED, status=None, error="ReadTimeout"
        )
        assert record["outcome"] == "unknown"
        assert record["status"] is None
        assert record["event_id"] is None
        assert record["error"] == "ReadTimeout"

    def test_long_values_are_clipped_and_non_strings_dropped(self):
        record = create_log.intent_record(
            now=NOW,
            create_id="a",
            calendar_id=LISTED,
            summary="x" * 5000,
            start="9" * 500,
            end=None,
            recurring=True,
            key_name="k" * 500,
            gate="approved",
        )
        assert len(record["summary"]) == 1024
        assert len(record["start"]) == 64
        assert record["end"] is None
        assert len(record["key_name"]) == 200

    def test_create_ids_are_distinct(self):
        assert create_log.new_create_id() != create_log.new_create_id()


# =============================================================================
# Writing the file
# =============================================================================


class TestAppendRecord:
    def test_each_record_is_one_json_line_appended(self, tmp_path):
        path = tmp_path / "creates.jsonl"
        create_log.append_record(path, {"n": 1})
        create_log.append_record(path, {"n": 2})
        assert path.read_text() == '{"n": 1}\n{"n": 2}\n'

    def test_a_line_break_in_a_title_cannot_start_a_new_line(self, tmp_path):
        path = tmp_path / "creates.jsonl"
        create_log.append_record(path, {"summary": 'first\n{"phase": "result"}\r x'})
        text = path.read_text()
        assert text.count("\n") == 1
        assert len(text.splitlines()) == 1
        assert json.loads(text)["summary"].startswith("first\n")

    def test_the_file_is_created_readable_by_its_owner_only(self, tmp_path):
        path = tmp_path / "creates.jsonl"
        create_log.append_record(path, {"n": 1})
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    def test_a_path_that_cannot_be_written_raises_oserror(self, tmp_path):
        with pytest.raises(OSError):
            create_log.append_record(tmp_path, {"n": 1})  # a directory


class TestAppendRecordShortWrite:
    def test_a_write_that_takes_only_part_of_the_line_is_an_error(self, tmp_path):
        """A full disk can make write() take part of the data and report no
        error. The caller must hear of it: an ungated create is refused on it."""
        path = tmp_path / "event-creates.jsonl"
        real_write = create_log.os.write

        def half(fd, data):
            return real_write(fd, data[: len(data) // 2])

        with patch("api_proxy.calendar.create_log.os.write", side_effect=half):
            with pytest.raises(OSError):
                create_log.append_record(path, {"phase": "intent", "summary": "Synthetic"})

    def test_the_line_is_flushed_before_append_returns(self, tmp_path):
        path = tmp_path / "event-creates.jsonl"
        with patch("api_proxy.calendar.create_log.os.fsync", wraps=create_log.os.fsync) as fsync:
            create_log.append_record(path, {"phase": "intent"})
        fsync.assert_called_once()


class TestCreateRecord:
    def _begin(self, path):
        return create_log.CreateRecord.begin(
            path,
            calendar_id=LISTED,
            summary="Synthetic planning block",
            start="2031-03-04",
            end="2031-03-05",
            recurring=False,
            key_name="synthetic-agent",
            gate="exempt_create",
        )

    def test_a_cancelled_request_still_leaves_a_result_line(self, tmp_path):
        """CancelledError is not an Exception; the result line must not depend
        on which exceptions the route handler catches."""
        path = tmp_path / "creates.jsonl"
        record = self._begin(path)

        with pytest.raises(asyncio.CancelledError), record:
            raise asyncio.CancelledError()

        intent, result = (json.loads(line) for line in path.read_text().splitlines())
        assert (result["outcome"], result["error"]) == ("unknown", "CancelledError")
        assert result["create_id"] == intent["create_id"]

    def test_a_finished_record_gets_exactly_one_result_line(self, tmp_path):
        path = tmp_path / "creates.jsonl"
        record = self._begin(path)

        with pytest.raises(ValueError), record:
            record.finish(200, {"id": "evt900001"})
            raise ValueError("synthetic: raised after the answer was recorded")

        phases = [json.loads(line)["phase"] for line in path.read_text().splitlines()]
        assert phases == ["intent", "result"]

    def test_a_disabled_record_writes_nothing(self, tmp_path):
        record = create_log.CreateRecord.disabled()
        with record:
            record.finish(200, {"id": "evt900001"})
        assert list(tmp_path.iterdir()) == []


# =============================================================================
# Through the HTTP route
# =============================================================================


def _config(api_keys_file, token_file, log_path, mode=ConfirmationMode.MODIFY):
    config = Config(
        api_keys_file=api_keys_file,
        token_file=token_file,
        confirmation_mode=mode,
        confirmation_timeout=1.0,
        approval_exempt_calendars=frozenset({FULLY_EXEMPT}),
        approval_exempt_create_calendars=frozenset({LISTED}),
        event_create_log=log_path,
    )
    set_config(config)
    return config


def _records(path):
    return [json.loads(line) for line in path.read_text().splitlines()]


@pytest.fixture
def log_path(tmp_path):
    return tmp_path / "event-creates.jsonl"


@pytest.fixture
def backend():
    """Backend client mock (answers 200 with an event id) and a gate mock that approves."""
    with (
        patch("api_proxy.calendar.handlers.get_calendar_client") as mock_get_client,
        patch("api_proxy.calendar.handlers.get_confirmation_handler") as mock_get_handler,
    ):
        mock_client = AsyncMock()
        mock_client.request.return_value = MagicMock(
            status_code=200, json=lambda: {"id": "evt900001", "summary": "ignored"}
        )
        mock_get_client.return_value = mock_client
        mock_handler = AsyncMock()
        mock_handler.confirm = AsyncMock(return_value=ConfirmationOutcome.APPROVED)
        mock_get_handler.return_value = mock_handler
        yield mock_client, mock_handler


def _create(client, auth_headers, calendar_id=LISTED, body=EVENT_BODY):
    return client.post(
        f"/calendar/v3/calendars/{calendar_id}/events", json=body, headers=auth_headers
    )


class TestEveryCreateIsRecorded:
    def test_an_ungated_create_leaves_an_intent_and_a_result_line(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, mock_handler = backend

        response = _create(client, auth_headers)

        assert response.status_code == 200
        mock_handler.confirm.assert_not_awaited()
        intent, result = _records(log_path)
        assert intent["phase"] == "intent"
        assert intent["calendar_id"] == LISTED
        assert intent["summary"] == "Synthetic planning block"
        assert intent["start"] == "2031-03-04T14:00:00-05:00"
        assert intent["end"] == "2031-03-04T15:00:00-05:00"
        assert intent["recurring"] is False
        assert intent["key_name"] == "test-key"
        assert intent["gate"] == "exempt_create"
        assert result["phase"] == "result"
        assert result["outcome"] == "created"
        assert result["status"] == 200
        assert result["event_id"] == "evt900001"
        assert result["calendar_id"] == LISTED
        assert result["create_id"] == intent["create_id"]
        for record in (intent, result):
            # Parses as a UTC timestamp.
            assert datetime.strptime(record["ts"], "%Y-%m-%dT%H:%M:%SZ")

    def test_a_time_given_with_a_zone_is_recorded_with_it(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        """A time with no offset means nothing without its zone, and the intent
        line may be all there is to find the event by."""
        _config(api_keys_file, token_file, log_path)
        body = {
            "summary": "Synthetic planning block",
            "start": {"dateTime": "2031-03-04T14:00:00", "timeZone": "America/Chicago"},
            "end": {"dateTime": "2031-03-04T15:00:00", "timeZone": "America/Chicago"},
        }

        response = _create(client, auth_headers, body=body)

        assert response.status_code == 200
        intent, _ = _records(log_path)
        assert intent["start"] == "2031-03-04T14:00:00 America/Chicago"
        assert intent["end"] == "2031-03-04T15:00:00 America/Chicago"

    @pytest.mark.parametrize(
        ("calendar_id", "mode", "gate"),
        [
            pytest.param(UNLISTED, ConfirmationMode.MODIFY, "approved", id="approved-by-operator"),
            pytest.param(
                FULLY_EXEMPT, ConfirmationMode.MODIFY, "exempt_calendar", id="exempt-calendar"
            ),
            pytest.param(UNLISTED, ConfirmationMode.NONE, "not_required", id="no-confirm-mode"),
            pytest.param(LISTED, ConfirmationMode.ALL, "exempt_create", id="confirm-all-mode"),
        ],
    )
    def test_every_other_route_to_a_create_is_recorded_too(
        self,
        client,
        auth_headers,
        api_keys_file,
        token_file,
        log_path,
        backend,
        calendar_id,
        mode,
        gate,
    ):
        _config(api_keys_file, token_file, log_path, mode=mode)

        response = _create(client, auth_headers, calendar_id=calendar_id)

        assert response.status_code == 200
        intent, result = _records(log_path)
        assert (intent["phase"], intent["gate"], intent["calendar_id"]) == (
            "intent",
            gate,
            calendar_id,
        )
        assert (result["phase"], result["outcome"], result["event_id"]) == (
            "result",
            "created",
            "evt900001",
        )

    def test_the_intent_line_is_on_disk_before_the_request_goes_out(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, _ = backend
        seen = []

        async def _request(*args, **kwargs):
            seen.extend(_records(log_path))
            return MagicMock(status_code=200, json=lambda: {"id": "evt900001"})

        mock_client.request.side_effect = _request

        _create(client, auth_headers)

        assert [r["phase"] for r in seen] == ["intent"]

    def test_a_recurring_event_is_marked(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)

        _create(client, auth_headers, body={**EVENT_BODY, "recurrence": ["RRULE:FREQ=DAILY"]})

        assert _records(log_path)[0]["recurring"] is True

    def test_an_all_day_event_records_its_dates(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        body = {
            "summary": "Synthetic day off",
            "start": {"date": "2031-03-04"},
            "end": {"date": "2031-03-05"},
        }

        _create(client, auth_headers, body=body)

        intent = _records(log_path)[0]
        assert (intent["start"], intent["end"]) == ("2031-03-04", "2031-03-05")

    def test_the_log_holds_no_description_or_location(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        body = {**EVENT_BODY, "description": "SYNTHETIC-BODY-TEXT", "location": "SYNTHETIC-PLACE"}

        _create(client, auth_headers, body=body)

        text = log_path.read_text()
        assert "SYNTHETIC-BODY-TEXT" not in text
        assert "SYNTHETIC-PLACE" not in text


class TestWhatIsNotACreate:
    @pytest.mark.parametrize(
        "outcome", [ConfirmationOutcome.REJECTED, ConfirmationOutcome.EXPIRED], ids=lambda o: o.name
    )
    def test_a_create_stopped_at_the_gate_writes_nothing(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend, outcome
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, mock_handler = backend
        mock_handler.confirm.return_value = outcome

        response = _create(client, auth_headers, calendar_id=UNLISTED)

        assert response.status_code == 403
        assert not log_path.exists()
        mock_client.request.assert_not_awaited()

    def test_a_create_refused_for_attendees_writes_nothing(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)

        response = _create(
            client,
            auth_headers,
            body={**EVENT_BODY, "attendees": [{"email": "guest@example.com"}]},
        )

        assert response.status_code == 403
        assert not log_path.exists()

    @pytest.mark.parametrize("method", ["put", "patch", "delete"])
    def test_edits_and_deletes_write_nothing(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend, method
    ):
        _config(api_keys_file, token_file, log_path)
        kwargs = {} if method == "delete" else {"json": EVENT_BODY}

        response = getattr(client, method)(
            f"/calendar/v3/calendars/{LISTED}/events/evt900001", headers=auth_headers, **kwargs
        )

        assert response.status_code == 200
        assert not log_path.exists()


class TestFailedAndUncertainCreates:
    def test_a_create_the_backend_refuses_is_logged_as_failed(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, _ = backend
        mock_client.request.return_value = MagicMock(
            status_code=403, json=lambda: {"error": {"message": "Forbidden"}}
        )

        response = _create(client, auth_headers)

        assert response.status_code == 403
        intent, result = _records(log_path)
        assert (result["outcome"], result["status"], result["event_id"]) == ("failed", 403, None)
        assert result["create_id"] == intent["create_id"]

    def test_a_backend_server_error_is_logged_as_unknown(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, _ = backend
        mock_client.request.return_value = MagicMock(
            status_code=503, json=lambda: {"error": {"message": "Backend Error"}}
        )

        _create(client, auth_headers)

        result = _records(log_path)[1]
        assert (result["outcome"], result["status"]) == ("unknown", 503)

    @pytest.mark.parametrize(
        ("exc", "name"),
        [
            pytest.param(httpx.ReadTimeout("synthetic timeout"), "ReadTimeout", id="timeout"),
            pytest.param(RuntimeError("Backend authentication failed"), "RuntimeError", id="auth"),
        ],
    )
    def test_a_create_with_no_answer_is_logged_as_unknown(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend, exc, name
    ):
        """The case the intent line exists for: the request may have reached
        Google and created the event, and no id ever came back."""
        _config(api_keys_file, token_file, log_path)
        mock_client, _ = backend
        mock_client.request.side_effect = exc

        response = _create(client, auth_headers)

        assert response.status_code >= 500
        intent, result = _records(log_path)
        assert intent["summary"] == "Synthetic planning block"
        assert (result["outcome"], result["status"], result["event_id"], result["error"]) == (
            "unknown",
            None,
            None,
            name,
        )
        assert result["create_id"] == intent["create_id"]

    def test_a_reply_that_is_not_json_still_gets_a_result_line(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, _ = backend

        def _bad_json():
            raise json.JSONDecodeError("synthetic", "", 0)

        mock_client.request.return_value = MagicMock(status_code=200, json=_bad_json)

        _create(client, auth_headers)

        result = _records(log_path)[1]
        assert (result["outcome"], result["status"], result["event_id"]) == ("created", 200, None)


class TestWhenTheRecordCannotBeWritten:
    def test_an_ungated_create_is_refused_and_never_sent(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, backend, caplog
    ):
        """No record, no ungated create: the request is not sent to Google."""
        _config(api_keys_file, token_file, tmp_path)  # a directory: cannot be appended to
        mock_client, mock_handler = backend

        with caplog.at_level(logging.ERROR, logger="api_proxy.calendar.handlers"):
            response = _create(client, auth_headers)

        assert response.status_code == 503
        assert response.json()["error"] == "proxy_error"
        mock_client.request.assert_not_awaited()
        mock_handler.confirm.assert_not_awaited()
        assert any("create log" in r.getMessage() for r in caplog.records)
        assert not any("Synthetic planning block" in r.getMessage() for r in caplog.records)

    def test_an_ungated_create_is_refused_when_only_part_of_the_line_fits(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, mock_handler = backend
        real_write = create_log.os.write

        def half(fd, data):
            return real_write(fd, data[: len(data) // 2])

        with patch("api_proxy.calendar.create_log.os.write", side_effect=half):
            response = _create(client, auth_headers)

        assert response.status_code == 503
        mock_client.request.assert_not_awaited()
        mock_handler.confirm.assert_not_awaited()

    def test_the_intent_line_is_flushed_before_the_create_is_sent(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, _ = backend
        order = []
        real_fsync = create_log.os.fsync

        def _fsync(fd):
            order.append("fsync")
            real_fsync(fd)

        async def _request(*args, **kwargs):
            order.append("sent")
            return MagicMock(status_code=200, json=lambda: {"id": "evt900001"})

        mock_client.request.side_effect = _request
        with patch("api_proxy.calendar.create_log.os.fsync", side_effect=_fsync):
            assert _create(client, auth_headers).status_code == 200

        assert order == ["fsync", "sent", "fsync"]

    def test_a_create_the_operator_approved_still_goes_through(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, backend, caplog
    ):
        _config(api_keys_file, token_file, tmp_path)
        mock_client, mock_handler = backend

        with caplog.at_level(logging.ERROR, logger="api_proxy.calendar.handlers"):
            response = _create(client, auth_headers, calendar_id=UNLISTED)

        assert response.status_code == 200
        mock_handler.confirm.assert_awaited_once()
        mock_client.request.assert_awaited_once()
        assert any("create log" in r.getMessage() for r in caplog.records)

    def test_a_create_on_a_fully_exempt_calendar_goes_ahead_unrecorded(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, backend, caplog
    ):
        """It skips the gate too, through the older full exemption, and that
        exemption is not tied to the record: the README says so."""
        _config(api_keys_file, token_file, tmp_path)  # a directory: cannot be appended to
        mock_client, mock_handler = backend

        with caplog.at_level(logging.ERROR, logger="api_proxy.calendar.handlers"):
            response = _create(client, auth_headers, calendar_id=FULLY_EXEMPT)

        assert response.status_code == 200
        mock_handler.confirm.assert_not_awaited()
        mock_client.request.assert_awaited_once()
        assert any("create log" in r.getMessage() for r in caplog.records)

    def test_a_line_that_cannot_be_flushed_refuses_the_create_and_stands_alone(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend
    ):
        _config(api_keys_file, token_file, log_path)
        mock_client, _ = backend

        with patch(
            "api_proxy.calendar.create_log.os.fsync",
            side_effect=OSError("synthetic: flush failed"),
        ):
            response = _create(client, auth_headers)

        assert response.status_code == 503
        mock_client.request.assert_not_awaited()
        assert [record["phase"] for record in _records(log_path)] == ["intent"]

    def test_a_result_line_that_cannot_be_written_does_not_fail_the_create(
        self, client, auth_headers, api_keys_file, token_file, log_path, backend, caplog
    ):
        """The event exists by then; the caller gets its answer and the proxy's
        ordinary log carries the event id instead."""
        _config(api_keys_file, token_file, log_path)
        real_append = create_log.append_record
        calls = []

        def _append(path, record):
            calls.append(record["phase"])
            if record["phase"] == "result":
                raise OSError("synthetic: disk full")
            real_append(path, record)

        with (
            patch("api_proxy.calendar.create_log.append_record", side_effect=_append),
            caplog.at_level(logging.ERROR, logger="api_proxy.calendar.create_log"),
        ):
            response = _create(client, auth_headers)

        assert response.status_code == 200
        assert calls == ["intent", "result"]
        assert [r["phase"] for r in _records(log_path)] == ["intent"]
        messages = [r.getMessage() for r in caplog.records]
        assert any("evt900001" in m for m in messages), messages


class TestWithoutACreateLog:
    def test_a_gated_create_works_as_before_and_no_file_appears(
        self, client, auth_headers, api_keys_file, token_file, tmp_path, backend
    ):
        _config(api_keys_file, token_file, None)
        mock_client, mock_handler = backend

        response = _create(client, auth_headers)

        assert response.status_code == 200
        mock_handler.confirm.assert_awaited_once()  # the listed calendar is not exempt
        assert list(tmp_path.iterdir()) == []
