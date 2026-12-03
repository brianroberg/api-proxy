"""A label change that trashes is gated like the trash route (G6).

Gmail's modify call accepts the system labels TRASH and SPAM: adding TRASH moves
the message to the trash exactly as POST .../trash does, and removing it restores
it as .../untrash does. Label changes skip the approval gate in the default
--confirm-modify mode, so before this a caller could trash mail through modify
with no prompt while the trash route itself waited for the operator.
"""

import json
import re
from unittest.mock import patch

import pytest

from api_proxy.confirmation import ConfirmationHandler, ConfirmationOutcome

GMAIL = "https://gmail.googleapis.com/gmail/v1/users/me"
METADATA_URL = re.compile(r"https://gmail\.googleapis\.com/gmail/v1/users/me/messages/m1\?.*")
MODIFY = "/gmail/v1/users/me/messages/m1/modify"


@pytest.fixture
def recorded_confirm():
    calls = []
    outcome = {"value": ConfirmationOutcome.APPROVED}

    async def fake_confirm(self, request):
        calls.append(request)
        return outcome["value"]

    with patch.object(ConfirmationHandler, "confirm", fake_confirm):
        yield calls, outcome


def _metadata(httpx_mock):
    httpx_mock.add_response(
        method="GET",
        url=METADATA_URL,
        json={
            "id": "m1",
            "payload": {
                "headers": [
                    {"name": "From", "value": "a@x.com"},
                    {"name": "Subject", "value": "Hello"},
                ]
            },
        },
    )


@pytest.mark.parametrize(
    "body,operation",
    [
        ({"addLabelIds": ["TRASH"]}, "trash"),
        ({"addLabelIds": ["SPAM"]}, "trash"),
        ({"addLabelIds": ["STARRED", "trash"]}, "trash"),
        ({"addLabelIds": ["TRASH"], "removeLabelIds": ["INBOX"]}, "trash"),
        ({"removeLabelIds": ["TRASH"]}, "untrash"),
        ({"removeLabelIds": ["SPAM"]}, "untrash"),
    ],
)
def test_a_modify_that_adds_or_removes_trash_or_spam_asks_for_approval_in_the_default_mode(
    client, auth_headers, config_confirm_modify, httpx_mock, recorded_confirm, body, operation
):
    calls, _ = recorded_confirm
    _metadata(httpx_mock)
    httpx_mock.add_response(method="POST", url=f"{GMAIL}/messages/m1/modify", json={"id": "m1"})

    response = client.post(MODIFY, json=body, headers=auth_headers)

    assert response.status_code == 200
    [request] = calls
    assert request.operation_type == operation
    assert (request.message_sender, request.message_subject) == ("a@x.com", "Hello")
    assert request.labels_to_add == body.get("addLabelIds")
    assert request.labels_to_remove == body.get("removeLabelIds")


@pytest.mark.parametrize(
    "outcome,error",
    [
        (ConfirmationOutcome.REJECTED, "forbidden"),
        (ConfirmationOutcome.EXPIRED, "confirmation_expired"),
    ],
)
def test_a_refused_trash_label_never_reaches_gmail(
    client, auth_headers, config_confirm_modify, httpx_mock, recorded_confirm, outcome, error
):
    _, chosen = recorded_confirm
    chosen["value"] = outcome
    _metadata(httpx_mock)

    response = client.post(MODIFY, json={"addLabelIds": ["TRASH"]}, headers=auth_headers)

    assert response.status_code == 403
    assert response.json()["error"] == error
    assert [r.method for r in httpx_mock.get_requests()] == ["GET"]  # metadata only


@pytest.mark.parametrize(
    "body",
    [
        {"addLabelIds": ["STARRED"]},
        {"removeLabelIds": ["INBOX"]},  # archive
        {"addLabelIds": ["Label_123"], "removeLabelIds": ["UNREAD"]},
    ],
)
def test_other_label_changes_still_go_through_without_a_prompt_in_the_default_mode(
    client, auth_headers, config_confirm_modify, httpx_mock, recorded_confirm, body
):
    calls, _ = recorded_confirm
    httpx_mock.add_response(method="POST", url=f"{GMAIL}/messages/m1/modify", json={"id": "m1"})

    response = client.post(MODIFY, json=body, headers=auth_headers)

    assert response.status_code == 200
    assert calls == []
    [sent] = httpx_mock.get_requests()
    assert json.loads(sent.content) == body


def test_a_trash_label_follows_the_mode_like_the_trash_route_and_is_not_prompted_under_no_confirm(
    client, auth_headers, test_config, httpx_mock, recorded_confirm
):
    calls, _ = recorded_confirm
    httpx_mock.add_response(method="POST", url=f"{GMAIL}/messages/m1/modify", json={"id": "m1"})

    response = client.post(MODIFY, json={"addLabelIds": ["TRASH"]}, headers=auth_headers)

    assert response.status_code == 200
    assert calls == []


# Review of #29, B2: the check read only exact TRASH or SPAM after strip and upper, and
# forwarded anything else ungated. Whether Gmail reads a near-miss as TRASH is not
# documented, so a body label ID must have the form path IDs have, or it is refused.
@pytest.mark.parametrize(
    "label",
    [
        "TRASH\u0000",
        "\u200bTRASH",
        "TRASH\u200b",
        "\ufeffTRASH",
        "TR\u00adASH",
        "\uff34\uff32\uff21\uff33\uff28",
        "^t",
        " TRASH ",
        "",
    ],
    ids=[
        "nul",
        "zwsp before",
        "zwsp after",
        "bom",
        "soft hyphen",
        "fullwidth",
        "^t",
        "spaces",
        "empty",
    ],
)
@pytest.mark.parametrize("field", ["addLabelIds", "removeLabelIds"])
def test_a_label_id_not_of_the_id_form_is_refused_before_gmail(
    client, auth_headers, config_confirm_modify, httpx_mock, recorded_confirm, label, field
):
    calls, _ = recorded_confirm
    response = client.post(MODIFY, json={field: ["STARRED", label]}, headers=auth_headers)
    assert response.status_code == 400
    assert calls == []
    assert httpx_mock.get_requests() == []
