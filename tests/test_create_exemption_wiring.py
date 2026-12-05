"""How the create-only exemption and the create log are configured (issue #28).

The behaviour is pinned in test_create_exemption.py and test_create_log.py;
this module pins how the two settings reach the live Config: flag, environment
variable, and the startup checks that switch the exemption off, loudly, when
there is no usable log to record creates in.
"""

import logging
import re
import stat
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from api_proxy import config as config_mod
from api_proxy import confirmation as confirmation_mod
from api_proxy import main as main_mod
from api_proxy.config import Config, get_config

PROJECT_ROOT = Path(__file__).parent.parent
OTHER_ID = "c_900000synthetic@group.calendar.google.com"

ENV_VARS = ("APPROVAL_EXEMPT_CALENDARS", "APPROVAL_EXEMPT_CREATE_CALENDARS", "EVENT_CREATE_LOG")


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)


def _parse(monkeypatch, argv):
    monkeypatch.setattr(sys, "argv", ["api-proxy", *argv])
    return main_mod.parse_args()


class TestConfigDefaults:
    def test_no_create_exemptions_and_no_log_by_default(self):
        config = Config()
        assert config.approval_exempt_create_calendars == frozenset()
        assert config.event_create_log is None


class TestCliAndEnvironment:
    def test_unset_means_no_list_and_no_log(self, monkeypatch):
        args = _parse(monkeypatch, [])
        assert args.approval_exempt_create_calendars == ""
        assert args.event_create_log is None

    def test_environment_supplies_both(self, monkeypatch):
        monkeypatch.setenv("APPROVAL_EXEMPT_CREATE_CALENDARS", "primary")
        monkeypatch.setenv("EVENT_CREATE_LOG", "/synthetic/creates.jsonl")
        args = _parse(monkeypatch, [])
        assert args.approval_exempt_create_calendars == "primary"
        assert args.event_create_log == Path("/synthetic/creates.jsonl")

    def test_flags_win_over_the_environment(self, monkeypatch):
        monkeypatch.setenv("APPROVAL_EXEMPT_CREATE_CALENDARS", "primary")
        monkeypatch.setenv("EVENT_CREATE_LOG", "/synthetic/env.jsonl")
        args = _parse(
            monkeypatch,
            [
                "--approval-exempt-create-calendars",
                OTHER_ID,
                "--event-create-log",
                "/synthetic/flag.jsonl",
            ],
        )
        assert args.approval_exempt_create_calendars == OTHER_ID
        assert args.event_create_log == Path("/synthetic/flag.jsonl")

    def test_the_environment_does_not_override_the_images_flag(self, monkeypatch):
        """EVENT_CREATE_LOG does not override an explicit flag, and the image's
        CMD passes one. Pinned so nobody documents the variable as an override."""
        monkeypatch.setenv("EVENT_CREATE_LOG", "/synthetic/env.jsonl")
        args = _parse(monkeypatch, ["--event-create-log", "/app/logs/event-creates.jsonl"])
        assert args.event_create_log == Path("/app/logs/event-creates.jsonl")

    @pytest.mark.parametrize("blank", ["", "   "])
    def test_a_blank_log_variable_counts_as_unset(self, monkeypatch, blank):
        monkeypatch.setenv("EVENT_CREATE_LOG", blank)
        assert _parse(monkeypatch, []).event_create_log is None


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """Call main() with extra CLI args, uvicorn stubbed; restore globals after."""
    monkeypatch.delenv("EXTERNAL_BASE_URL", raising=False)
    monkeypatch.delenv("APPROVAL_PASSWORD_HASH", raising=False)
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


class TestMainWiresTheSettings:
    def test_both_settings_reach_the_live_config(self, run_main, tmp_path, caplog):
        log_path = tmp_path / "logs" / "event-creates.jsonl"
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            run_main(
                "--approval-exempt-create-calendars",
                f" primary, {OTHER_ID} ,",
                "--event-create-log",
                str(log_path),
            )

        config = get_config()
        assert config.approval_exempt_create_calendars == frozenset({"primary", OTHER_ID})
        assert config.event_create_log == log_path
        assert config.approval_exempt_calendars == frozenset()
        # The line the rollout script looks for.
        active = [m for m in _messages(caplog, logging.INFO) if "Create-exempt calendars" in m]
        assert len(active) == 1
        assert f"{OTHER_ID}, primary" in active[0]
        assert str(log_path) in active[0]
        assert _messages(caplog, logging.ERROR) == []

    def test_the_log_file_is_made_at_startup_for_its_owner_only(self, run_main, tmp_path):
        log_path = tmp_path / "logs" / "event-creates.jsonl"
        run_main("--event-create-log", str(log_path))
        assert log_path.read_text() == ""
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600

    def test_startup_leaves_an_existing_log_untouched(self, run_main, tmp_path):
        log_path = tmp_path / "event-creates.jsonl"
        log_path.write_text('{"phase": "intent"}\n')
        run_main("--event-create-log", str(log_path))
        assert log_path.read_text() == '{"phase": "intent"}\n'

    def test_a_log_alone_is_fine_and_exempts_nothing(self, run_main, tmp_path, caplog):
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            run_main("--event-create-log", str(tmp_path / "event-creates.jsonl"))
        assert get_config().approval_exempt_create_calendars == frozenset()
        assert _messages(caplog, logging.ERROR) == []
        assert any("Event create log" in m for m in _messages(caplog, logging.INFO))

    def test_neither_setting_changes_nothing_and_says_nothing(self, run_main, caplog):
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            run_main()
        config = get_config()
        assert config.approval_exempt_create_calendars == frozenset()
        assert config.event_create_log is None
        assert not any("reate" in m for m in _messages(caplog, logging.INFO))
        assert _messages(caplog, logging.ERROR) == []


class TestStartupSwitchesTheExemptionOffWithoutALog:
    def test_a_list_with_no_log_is_an_error_and_exempts_nothing(self, run_main, caplog):
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            run_main("--approval-exempt-create-calendars", "primary")

        assert get_config().event_create_log is None
        errors = _messages(caplog, logging.ERROR)
        assert len(errors) == 1
        assert "APPROVAL_EXEMPT_CREATE_CALENDARS" in errors[0]
        assert "wait for approval" in errors[0]
        assert not any("Create-exempt calendars" in m for m in _messages(caplog, logging.INFO))

    def test_a_log_that_cannot_be_written_is_dropped_with_an_error(
        self, run_main, tmp_path, caplog
    ):
        """An unusable path must not leave the exemption on with nowhere to
        record: the config ends up with no log, which turns the exemption off."""
        with caplog.at_level(logging.INFO, logger="api_proxy.main"):
            run_main(
                "--approval-exempt-create-calendars",
                "primary",
                "--event-create-log",
                str(tmp_path),  # a directory
            )

        assert get_config().event_create_log is None
        errors = _messages(caplog, logging.ERROR)
        assert any("event create log" in m and str(tmp_path) in m for m in errors)
        assert any("APPROVAL_EXEMPT_CREATE_CALENDARS" in m for m in errors)
        assert not any("Create-exempt calendars" in m for m in _messages(caplog, logging.INFO))

    def test_an_unusable_log_does_not_stop_the_proxy(self, run_main, tmp_path):
        run_main("--event-create-log", str(tmp_path))  # run_main asserts main() returned 0


class TestTheImage:
    def test_the_image_keeps_the_create_log_beside_the_proxy_log(self):
        """The rollout adds one setting line because the image already says
        where the create log goes: the same directory as --log-file, which is
        the one a deployment mounts."""
        dockerfile = (PROJECT_ROOT / "Dockerfile").read_text()
        proxy_log = re.search(r'"--log-file", "([^"]+)"', dockerfile)
        create_log = re.search(r'"--event-create-log", "([^"]+)"', dockerfile)
        assert proxy_log and create_log
        assert Path(create_log.group(1)).parent == Path(proxy_log.group(1)).parent
        assert create_log.group(1) == "/app/logs/event-creates.jsonl"
