"""Protected Gmail labels (issue #27): labels no caller can add through the proxy.

The operator applies these labels by hand in Gmail to mark a thread. For the
mark to mean anything, an agent holding an API key must be unable to apply it.
The ids come from PROTECTED_LABEL_IDS; adding one through ``.../modify`` is
refused by policy, before the approval gate and before any call to Gmail.
Removing one stays allowed: that only takes permission away.

All ids here are synthetic.
"""

import logging
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api_proxy import config as config_mod
from api_proxy import confirmation as confirmation_mod
from api_proxy import main as main_mod
from api_proxy.config import Config, ConfirmationMode, get_config, set_config
from api_proxy.confirmation import ConfirmationOutcome
from api_proxy.gmail import protected_labels

READ_LABEL = "Label_900000000000000001"
REPLY_LABEL = "Label_900000000000000002"
ORDINARY_LABEL = "Label_900000000000000003"
MESSAGE_ID = "msg900001"
MODIFY_URL = f"/gmail/v1/users/me/messages/{MESSAGE_ID}/modify"


# =============================================================================
# The decisions (pure)
# =============================================================================


class TestParsing:
    @pytest.mark.parametrize("raw", [None, "", "   ", ",", " , ,\t"], ids=repr)
    def test_blank_forms_protect_nothing(self, raw):
        assert protected_labels.parse_protected_label_ids(raw) == frozenset()

    def test_ids_are_trimmed_and_empty_entries_dropped(self):
        raw = f"  {READ_LABEL} , {REPLY_LABEL} ,"
        assert protected_labels.parse_protected_label_ids(raw) == frozenset(
            {READ_LABEL, REPLY_LABEL}
        )


class TestUnusableEntries:
    def test_ids_of_a_hand_made_labels_form_are_usable(self):
        assert protected_labels.unusable_ids({READ_LABEL, REPLY_LABEL.lower()}) == []

    @pytest.mark.parametrize(
        "entry",
        ["relay-ok", "RelayOK", "INBOX", "TRASH", "STARRED", "Label_", "Label_0900001", "Label_x1"],
    )
    def test_only_the_id_of_a_hand_made_label_is_usable(self, entry):
        """A label's name can look like an id (`relay-ok`), and would be
        accepted, listed and protect nothing. Only `Label_<number>`, the form of
        the labels people make, is taken; Gmail's own labels (INBOX, TRASH) are
        not what this setting is for, and other routes add them."""
        assert protected_labels.unusable_ids({READ_LABEL, entry}) == [entry]

    @pytest.mark.parametrize(
        "entry",
        ["synthetic/relay-ok", "relay ok", "Label_9000​01", "Label_1;Label_2", "étiquette"],
    )
    def test_a_label_name_or_anything_not_an_id_is_unusable(self, entry):
        """The likely mistake is the label's name where its id belongs. A request
        carrying such a string is rejected as malformed before the protection
        check, so the entry could never match and would protect nothing."""
        assert protected_labels.unusable_ids({READ_LABEL, entry}) == [entry]


class TestWhichAddsAreProtected:
    def test_names_the_protected_ids_being_added(self):
        protected = frozenset({READ_LABEL, REPLY_LABEL})
        assert protected_labels.protected_among([ORDINARY_LABEL, READ_LABEL], protected) == [
            READ_LABEL
        ]
        assert protected_labels.protected_among([ORDINARY_LABEL], protected) == []
        assert protected_labels.protected_among(None, protected) == []
        assert protected_labels.protected_among([READ_LABEL], frozenset()) == []

    def test_letter_case_does_not_get_around_it(self):
        """Whether Gmail reads label ids case-insensitively is not documented;
        the refusal must not depend on it."""
        protected = frozenset({READ_LABEL})
        assert protected_labels.protected_among([READ_LABEL.lower()], protected) == [
            READ_LABEL.lower()
        ]
        assert protected_labels.protected_among([READ_LABEL.upper()], protected) == [
            READ_LABEL.upper()
        ]

    @pytest.mark.parametrize(
        "spelling",
        ["Label_0900000000000000001", "label_000900000000000000001", "LABEL_0900000000000000001"],
    )
    def test_another_spelling_of_the_same_number_does_not_get_around_it(self, spelling):
        """Whether Gmail reads `Label_0<n>` as `Label_<n>` is not documented;
        the refusal must not depend on it."""
        assert protected_labels.protected_among([spelling], frozenset({READ_LABEL})) == [spelling]

    @pytest.mark.parametrize("near", [READ_LABEL + "0", READ_LABEL[:-1], "x" + READ_LABEL])
    def test_a_different_id_that_only_resembles_one_is_not_protected(self, near):
        assert protected_labels.protected_among([near], frozenset({READ_LABEL})) == []


# =============================================================================
# Through the HTTP route
# =============================================================================


def _config(api_keys_file, token_file, protected=(READ_LABEL,), mode=ConfirmationMode.MODIFY):
    config = Config(
        api_keys_file=api_keys_file,
        token_file=token_file,
        confirmation_mode=mode,
        confirmation_timeout=1.0,
        protected_label_ids=frozenset(protected),
    )
    set_config(config)
    return config


@pytest.fixture
def gmail():
    """Gmail client mock (answers 200) and an approval handler mock that approves."""
    with (
        patch("api_proxy.gmail.handlers.get_gmail_client") as mock_get_client,
        patch("api_proxy.gmail.handlers.get_confirmation_handler") as mock_get_handler,
    ):
        mock_client = AsyncMock()
        mock_client.request.return_value = MagicMock(
            status_code=200, json=lambda: {"id": MESSAGE_ID, "labels": []}
        )
        mock_get_client.return_value = mock_client
        mock_handler = AsyncMock()
        mock_handler.confirm = AsyncMock(return_value=ConfirmationOutcome.APPROVED)
        mock_get_handler.return_value = mock_handler
        yield mock_client, mock_handler


ALL_MODES = [ConfirmationMode.NONE, ConfirmationMode.MODIFY, ConfirmationMode.ALL]


class TestAddingAProtectedLabelIsRefused:
    @pytest.mark.parametrize("mode", ALL_MODES, ids=lambda m: m.value)
    def test_refused_in_every_confirmation_mode_and_nothing_reaches_gmail(
        self, client, auth_headers, api_keys_file, token_file, gmail, mode
    ):
        _config(api_keys_file, token_file, mode=mode)
        mock_client, mock_handler = gmail

        response = client.post(MODIFY_URL, json={"addLabelIds": [READ_LABEL]}, headers=auth_headers)

        assert response.status_code == 403
        # Not even the reads that fill in an approval prompt.
        mock_client.request.assert_not_awaited()
        # And it is never put to the operator: an approval cannot let it through.
        mock_handler.confirm.assert_not_awaited()

    def test_the_answer_says_policy_not_operator(
        self, client, auth_headers, api_keys_file, token_file, gmail
    ):
        """Callers treat "rejected by operator" as a declined approval; this is
        a different thing and must not read like one."""
        _config(api_keys_file, token_file)

        response = client.post(MODIFY_URL, json={"addLabelIds": [READ_LABEL]}, headers=auth_headers)

        body = response.json()
        assert body["error"] == "forbidden"
        assert "protected label" in body["message"]
        assert "policy" in body["message"]
        assert "operator" not in body["message"].lower()
        assert "expired" not in body["message"].lower()

    def test_one_protected_id_among_others_refuses_the_whole_request(
        self, client, auth_headers, api_keys_file, token_file, gmail
    ):
        _config(api_keys_file, token_file)
        mock_client, _ = gmail

        response = client.post(
            MODIFY_URL,
            json={"addLabelIds": [ORDINARY_LABEL, READ_LABEL], "removeLabelIds": ["UNREAD"]},
            headers=auth_headers,
        )

        assert response.status_code == 403
        mock_client.request.assert_not_awaited()

    @pytest.mark.parametrize("label", [READ_LABEL, REPLY_LABEL])
    def test_every_id_in_the_set_is_protected(
        self, client, auth_headers, api_keys_file, token_file, gmail, label
    ):
        """Two hand-applied labels are planned; a second id is configuration only."""
        _config(api_keys_file, token_file, protected=(READ_LABEL, REPLY_LABEL))
        mock_client, _ = gmail

        response = client.post(MODIFY_URL, json={"addLabelIds": [label]}, headers=auth_headers)

        assert response.status_code == 403
        mock_client.request.assert_not_awaited()

    @pytest.mark.parametrize("variant", [READ_LABEL.lower(), READ_LABEL.upper()])
    def test_a_change_of_letter_case_is_refused_too(
        self, client, auth_headers, api_keys_file, token_file, gmail, variant
    ):
        _config(api_keys_file, token_file)
        mock_client, _ = gmail

        response = client.post(MODIFY_URL, json={"addLabelIds": [variant]}, headers=auth_headers)

        assert response.status_code == 403
        mock_client.request.assert_not_awaited()

    def test_a_request_that_would_also_trash_is_refused_not_queued(
        self, client, auth_headers, api_keys_file, token_file, gmail
    ):
        """Adding TRASH sends a modify to the approval queue. With a protected
        label in the same request the refusal comes first."""
        _config(api_keys_file, token_file)
        mock_client, mock_handler = gmail

        response = client.post(
            MODIFY_URL, json={"addLabelIds": ["TRASH", READ_LABEL]}, headers=auth_headers
        )

        assert response.status_code == 403
        assert "protected label" in response.json()["message"]
        mock_handler.confirm.assert_not_awaited()
        mock_client.request.assert_not_awaited()

    def test_the_attempt_is_logged_as_a_warning(
        self, client, auth_headers, api_keys_file, token_file, gmail, caplog
    ):
        _config(api_keys_file, token_file)

        with caplog.at_level(logging.WARNING, logger="api_proxy.gmail.handlers"):
            client.post(MODIFY_URL, json={"addLabelIds": [READ_LABEL]}, headers=auth_headers)

        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert MESSAGE_ID in warnings[0]
        assert READ_LABEL in warnings[0]
        assert "test-key" in warnings[0]

    @pytest.mark.parametrize("field", ["addLabelIds", "removeLabelIds"])
    def test_a_malformed_id_beside_it_does_not_hide_the_attempt(
        self, field, client, auth_headers, api_keys_file, token_file, gmail, caplog
    ):
        """The attempt used to be answered as a malformed request (400) with no
        warning, so trying a protected label could be done without a trace."""
        _config(api_keys_file, token_file)
        body = {"addLabelIds": [READ_LABEL]}
        body[field] = body.get(field, []) + ["bad/id\nplanted"]

        with caplog.at_level(logging.WARNING, logger="api_proxy.gmail.handlers"):
            response = client.post(MODIFY_URL, json=body, headers=auth_headers)

        assert response.status_code == 403
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1 and READ_LABEL in warnings[0]
        # Only the protected id is repeated, never the malformed one.
        assert "planted" not in warnings[0] and "planted" not in response.text
        gmail[0].request.assert_not_awaited()


class TestWhatStaysAllowed:
    @pytest.mark.parametrize("mode", [ConfirmationMode.NONE, ConfirmationMode.MODIFY])
    def test_removing_a_protected_label_is_forwarded(
        self, client, auth_headers, api_keys_file, token_file, gmail, mode
    ):
        _config(api_keys_file, token_file, mode=mode)
        mock_client, _ = gmail

        response = client.post(
            MODIFY_URL, json={"removeLabelIds": [READ_LABEL]}, headers=auth_headers
        )

        assert response.status_code == 200
        sent = mock_client.request.await_args_list[-1]
        assert sent.args[0] == "POST"
        assert sent.kwargs["json_body"] == {"removeLabelIds": [READ_LABEL]}

    def test_adding_an_ordinary_label_is_forwarded(
        self, client, auth_headers, api_keys_file, token_file, gmail
    ):
        _config(api_keys_file, token_file)
        mock_client, _ = gmail

        response = client.post(
            MODIFY_URL, json={"addLabelIds": [ORDINARY_LABEL]}, headers=auth_headers
        )

        assert response.status_code == 200
        assert mock_client.request.await_args_list[-1].kwargs["json_body"] == {
            "addLabelIds": [ORDINARY_LABEL]
        }

    def test_with_nothing_protected_the_same_id_is_forwarded(
        self, client, auth_headers, api_keys_file, token_file, gmail
    ):
        """Unset means no change: the id that is refused above goes through here."""
        _config(api_keys_file, token_file, protected=())
        mock_client, _ = gmail

        response = client.post(MODIFY_URL, json={"addLabelIds": [READ_LABEL]}, headers=auth_headers)

        assert response.status_code == 200
        mock_client.request.assert_awaited_once()

    def test_a_malformed_label_id_is_still_a_400(
        self, client, auth_headers, api_keys_file, token_file, gmail
    ):
        _config(api_keys_file, token_file)

        response = client.post(
            MODIFY_URL, json={"addLabelIds": ["synthetic/relay-ok"]}, headers=auth_headers
        )

        assert response.status_code == 400


class TestAMisconfiguredSettingShutsLabelAdds:
    """An entry that is not a label id cannot protect the label it was meant
    for. Until it is fixed the proxy refuses to add any label, in every mode."""

    def _misconfigured(self, api_keys_file, token_file, mode=ConfirmationMode.MODIFY):
        config = _config(api_keys_file, token_file, mode=mode)
        config.protected_labels_misconfigured = True

    @pytest.mark.parametrize("mode", ALL_MODES, ids=lambda m: m.value)
    def test_adding_any_label_is_refused_with_503(
        self, client, auth_headers, api_keys_file, token_file, gmail, mode
    ):
        self._misconfigured(api_keys_file, token_file, mode)
        mock_client, mock_handler = gmail

        response = client.post(
            MODIFY_URL, json={"addLabelIds": [ORDINARY_LABEL]}, headers=auth_headers
        )

        assert response.status_code == 503
        body = response.json()
        assert body["error"] == "proxy_error"
        assert "PROTECTED_LABEL_IDS" in body["message"]
        mock_client.request.assert_not_awaited()
        mock_handler.confirm.assert_not_awaited()

    def test_a_protected_id_still_gets_the_policy_refusal(
        self, client, auth_headers, api_keys_file, token_file, gmail
    ):
        self._misconfigured(api_keys_file, token_file)

        response = client.post(MODIFY_URL, json={"addLabelIds": [READ_LABEL]}, headers=auth_headers)

        assert response.status_code == 403

    def test_removing_labels_still_works(
        self, client, auth_headers, api_keys_file, token_file, gmail
    ):
        self._misconfigured(api_keys_file, token_file)
        mock_client, _ = gmail

        response = client.post(
            MODIFY_URL, json={"removeLabelIds": ["UNREAD", READ_LABEL]}, headers=auth_headers
        )

        assert response.status_code == 200
        mock_client.request.assert_awaited()


class TestTheAllowlistOfGmailWrites:
    def test_the_gmail_routes_that_write_are_exactly_these(self):
        """The protected-label check lives in message modify because that is
        the one allowed route whose request can name a label to add. This
        fails when a Gmail write route is added or changed, which is the
        moment to decide whether the new route needs the check too."""
        writes = {
            (method, pattern)
            for method, pattern in main_mod.ALLOWED_OPERATIONS
            if pattern.startswith("/gmail/") and method != "GET"
        }
        assert writes == {
            ("POST", "/gmail/v1/users/{user_id}/messages/{message_id}/modify"),
            ("POST", "/gmail/v1/users/{user_id}/messages/{message_id}/trash"),
            ("POST", "/gmail/v1/users/{user_id}/messages/{message_id}/untrash"),
            ("POST", "/gmail/v1/users/{user_id}/drafts"),
            ("PUT", "/gmail/v1/users/{user_id}/drafts/{draft_id}"),
            ("DELETE", "/gmail/v1/users/{user_id}/drafts/{draft_id}"),
        }


class TestNoOtherRouteAddsLabels:
    """modify is the one allowed route that can put a label on a message. These
    pin that: if one of them is ever allowed, it needs the same check."""

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("post", "/gmail/v1/users/me/threads/thr900001/modify"),
            ("post", "/gmail/v1/users/me/messages/batchModify"),
            ("post", "/gmail/v1/users/me/messages/import"),
            ("post", "/gmail/v1/users/me/messages"),
            ("post", "/gmail/v1/users/me/labels"),
            ("put", f"/gmail/v1/users/me/labels/{READ_LABEL}"),
            ("patch", f"/gmail/v1/users/me/labels/{READ_LABEL}"),
            ("delete", f"/gmail/v1/users/me/labels/{READ_LABEL}"),
            ("post", "/gmail/v1/users/me/settings/filters"),
        ],
    )
    def test_the_route_is_not_allowed_at_all(
        self, client, auth_headers, api_keys_file, token_file, gmail, method, path
    ):
        _config(api_keys_file, token_file, mode=ConfirmationMode.NONE)
        mock_client, _ = gmail

        response = client.request(
            method.upper(),
            path,
            json={"addLabelIds": [READ_LABEL], "ids": [MESSAGE_ID]},
            headers=auth_headers,
        )

        assert response.status_code == 403
        mock_client.request.assert_not_awaited()

    @pytest.mark.parametrize("method", ["post", "put"])
    def test_a_draft_cannot_carry_label_ids_to_gmail(
        self, client, auth_headers, api_keys_file, token_file, gmail, method
    ):
        _config(api_keys_file, token_file, mode=ConfirmationMode.NONE)
        mock_client, _ = gmail
        url = "/gmail/v1/users/me/drafts" + ("/dr900001" if method == "put" else "")

        response = getattr(client, method)(
            url,
            json={"message": {"raw": "U3ludGhldGlj", "labelIds": [READ_LABEL]}},
            headers=auth_headers,
        )

        assert response.status_code == 200
        assert mock_client.request.await_args.kwargs["json_body"] == {
            "message": {"raw": "U3ludGhldGlj"}
        }


# =============================================================================
# Configuration and startup
# =============================================================================


class TestConfigDefault:
    def test_nothing_is_protected_by_default(self):
        assert Config().protected_label_ids == frozenset()


def _parse(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["api-proxy", *argv])
    return main_mod.parse_args()


class TestCliAndEnvironment:
    def test_unset_means_none(self, monkeypatch):
        monkeypatch.delenv("PROTECTED_LABEL_IDS", raising=False)
        assert _parse(monkeypatch, []).protected_label_ids == ""

    def test_the_environment_supplies_the_ids(self, monkeypatch):
        monkeypatch.setenv("PROTECTED_LABEL_IDS", READ_LABEL)
        assert _parse(monkeypatch, []).protected_label_ids == READ_LABEL

    def test_the_flag_wins_over_the_environment(self, monkeypatch):
        monkeypatch.setenv("PROTECTED_LABEL_IDS", READ_LABEL)
        args = _parse(monkeypatch, ["--protected-label-ids", REPLY_LABEL])
        assert args.protected_label_ids == REPLY_LABEL


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """Call main() with extra CLI args, uvicorn stubbed; restore globals after."""
    for name in ("PROTECTED_LABEL_IDS", "EXTERNAL_BASE_URL", "APPROVAL_PASSWORD_HASH"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("APPROVAL_EXEMPT_CALENDARS", raising=False)
    monkeypatch.setattr(config_mod, "_config", config_mod._config)
    monkeypatch.setattr(confirmation_mod, "_handler", None)

    def _run(*extra: str) -> None:
        monkeypatch.setattr(
            sys,
            "argv",
            [
                "api-proxy",
                "--api-keys-file",
                str(tmp_path / "keys.json"),
                "--token-file",
                str(tmp_path / "token.json"),
                *extra,
            ],
        )
        with patch("api_proxy.main.uvicorn.run") as mock_run:
            assert main_mod.main() == 0
        mock_run.assert_called_once()

    return _run


def _messages(caplog, level):
    return [r.getMessage() for r in caplog.records if r.levelno == level]


class TestStartup:
    def test_the_ids_reach_the_live_config_and_are_listed_once(self, run_main, caplog):
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            run_main("--protected-label-ids", f" {REPLY_LABEL}, {READ_LABEL} ,")

        assert get_config().protected_label_ids == frozenset({READ_LABEL, REPLY_LABEL})
        listed = [m for m in _messages(caplog, logging.INFO) if "Protected Gmail labels" in m]
        # The line the rollout script looks for: the ids, sorted.
        assert listed == [
            "Protected Gmail labels (cannot be added through the proxy): "
            f"{READ_LABEL}, {REPLY_LABEL}"
        ]
        assert _messages(caplog, logging.ERROR) == []

    def test_with_none_configured_startup_says_so(self, run_main, caplog):
        """Silence was the only sign that nothing was protected, and a setting
        lost on the way to the proxy looks the same as one never given."""
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            run_main()

        assert get_config().protected_label_ids == frozenset()
        said = [m for m in _messages(caplog, logging.INFO) if "rotected" in m]
        assert said == ["No Gmail labels are protected (PROTECTED_LABEL_IDS is unset or blank)"]
        assert _messages(caplog, logging.ERROR) == []

    def test_a_blank_flag_that_overrides_the_variable_is_a_warning(
        self, run_main, caplog, monkeypatch
    ):
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            monkeypatch.setenv("PROTECTED_LABEL_IDS", READ_LABEL)
            run_main("--protected-label-ids", "")

        assert get_config().protected_label_ids == frozenset()
        warnings = _messages(caplog, logging.WARNING)
        assert any("--protected-label-ids" in m and "overrides" in m for m in warnings)

    def test_an_entry_that_is_not_an_id_is_an_error_and_shuts_label_adds(self, run_main, caplog):
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            run_main("--protected-label-ids", f"synthetic/relay-ok,{READ_LABEL}")

        errors = _messages(caplog, logging.ERROR)
        assert len(errors) == 1
        assert "PROTECTED_LABEL_IDS" in errors[0]
        assert "synthetic/relay-ok" in errors[0]
        assert "every request that adds a label is refused" in errors[0]
        # The proxy cannot tell which label the bad entry was meant for, so it
        # shuts the part the setting guards: adding labels.
        assert get_config().protected_labels_misconfigured is True
        # The usable id is still in force, and only it is listed.
        assert get_config().protected_label_ids == frozenset({READ_LABEL})
        listed = [m for m in _messages(caplog, logging.INFO) if "Protected Gmail labels" in m]
        assert listed == [
            f"Protected Gmail labels (cannot be added through the proxy): {READ_LABEL}"
        ]

    def test_usable_ids_do_not_shut_anything(self, run_main):
        run_main("--protected-label-ids", READ_LABEL)
        assert get_config().protected_labels_misconfigured is False


class TestHealth:
    def test_health_reports_how_many_labels_are_protected(self, client, api_keys_file, token_file):
        _config(api_keys_file, token_file, protected=(READ_LABEL, REPLY_LABEL))
        body = client.get("/health").json()
        assert body["protected_labels"] == 2
        assert body["status"] == "ok"
        # A count only: the ids themselves are not given to an unauthenticated caller.
        assert READ_LABEL not in str(body)

    def test_health_reports_zero_when_none_are(self, client, api_keys_file, token_file):
        _config(api_keys_file, token_file, protected=())
        assert client.get("/health").json()["protected_labels"] == 0

    def test_health_says_when_the_setting_is_misconfigured(self, client, api_keys_file, token_file):
        """A bad entry shuts every label add. With only a count, /health read
        the same as a proxy where the setting was never given."""
        config = _config(api_keys_file, token_file, protected=())
        assert client.get("/health").json()["protected_labels_misconfigured"] is False

        config.protected_labels_misconfigured = True
        body = client.get("/health").json()
        assert body["protected_labels_misconfigured"] is True
        assert body["protected_labels"] == 0

    def test_health_counts_labels_not_spellings(self, client, api_keys_file, token_file):
        _config(api_keys_file, token_file, protected=(READ_LABEL, READ_LABEL.lower()))
        assert client.get("/health").json()["protected_labels"] == 1
