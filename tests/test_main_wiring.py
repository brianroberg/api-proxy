"""main() must carry the CLI flags into the live Config and confirmation handler.

Production runs ``api-proxy --web-confirm`` with no confirmation-mode flag, so the
approval gate for every Gmail and Calendar mutation rests on main()'s *default*
branch. The flag parsing is tested elsewhere; what these tests pin is the step
after it: which ConfirmationMode, timeout and queue the running proxy actually
gets. Without them, the default could become NONE (no approval at all) with every
other test green.
"""

import argparse
import sys
from unittest.mock import patch

import pytest

from api_proxy import config as config_mod
from api_proxy import confirmation as confirmation_mod
from api_proxy import main as main_mod
from api_proxy import web_confirmation as web_confirmation_mod
from api_proxy.config import ConfirmationMode, get_config


@pytest.fixture
def run_main(monkeypatch, tmp_path):
    """Call main() with extra CLI args, uvicorn stubbed; restore globals after."""
    monkeypatch.delenv("APPROVAL_EXEMPT_CALENDARS", raising=False)
    monkeypatch.delenv("EXTERNAL_BASE_URL", raising=False)
    monkeypatch.delenv("APPROVAL_PASSWORD_HASH", raising=False)
    # main() replaces these module globals; monkeypatch puts the originals back.
    monkeypatch.setattr(config_mod, "_config", config_mod._config)
    monkeypatch.setattr(confirmation_mod, "_handler", None)
    monkeypatch.setattr(confirmation_mod, "_web_queue", None)
    monkeypatch.setattr(web_confirmation_mod, "_queue", None, raising=False)
    routes_before = list(main_mod.app.router.routes)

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
        return mock_run

    yield _run
    # --web-confirm mounts the approval router on the shared app; undo that.
    main_mod.app.router.routes[:] = routes_before


@pytest.mark.parametrize(
    "flags,expected_mode",
    [
        ((), ConfirmationMode.MODIFY),
        (("--confirm-modify",), ConfirmationMode.MODIFY),
        (("--web-confirm",), ConfirmationMode.MODIFY),
        (("--confirm-all",), ConfirmationMode.ALL),
        (("--no-confirm",), ConfirmationMode.NONE),
    ],
    ids=["default", "confirm-modify", "web-confirm-default", "confirm-all", "no-confirm"],
)
def test_confirmation_mode_reaches_config(run_main, flags, expected_mode):
    run_main(*flags)
    assert get_config().confirmation_mode is expected_mode


@pytest.mark.parametrize(
    "value,expected",
    [("300", 300.0), ("12", 12.0), ("0", None), ("-5", None)],
)
def test_confirmation_timeout_reaches_config(run_main, value, expected):
    """A positive timeout is kept; 0 means 'wait forever' (None). Losing the
    timeout would let an approval land after the client gave up and still run."""
    run_main("--confirmation-timeout", value)
    assert get_config().confirmation_timeout == expected


def _approve_routes() -> int:
    # Other test modules mount the approval router on the shared app too, so
    # compare counts before and after main() rather than testing presence.
    return sum(
        1
        for route in main_mod.app.router.routes
        if getattr(route, "path", "") == "/approval/api/{request_id}/approve"
    )


def test_web_confirm_wires_the_queue_and_mounts_the_approval_routes(run_main):
    """Without the queue wired in, confirmations fall back to stdin, which is
    empty in a container: every mutation is rejected and no dashboard entry or
    push ever appears. A handler created before startup must not keep its
    queue-less state either (set_web_queue resets it)."""
    stale = confirmation_mod.get_confirmation_handler()  # cached before main()
    before = _approve_routes()
    run_main("--web-confirm")
    assert get_config().web_confirmation is True
    assert confirmation_mod.get_confirmation_handler() is not stale
    handler = confirmation_mod.get_confirmation_handler()
    assert handler._web_queue is web_confirmation_mod.get_web_queue()
    assert _approve_routes() == before + 1


def test_without_web_confirm_no_approval_routes_are_mounted(run_main):
    before = _approve_routes()
    run_main()
    assert _approve_routes() == before
    assert confirmation_mod.get_confirmation_handler()._web_queue is None


def test_default_confirmation_timeout_stays_below_the_callers_330s():
    """config.py and README: the server's confirmation window must stay strictly
    below calendar-agent's 330 s mutation timeout. Otherwise the client gives up
    first, an approval that lands later still executes, and a client retry can
    duplicate the write."""
    from api_proxy.config import Config

    with patch.object(sys, "argv", ["api-proxy"]):
        args = main_mod.parse_args()
    assert 0 < args.confirmation_timeout < 330
    assert Config().confirmation_timeout < 330


# --- the approval page's password (S2) ----------------------------------------------

FAKE_HASH = "scrypt:16:8:1:c2FsdHNhbHRzYWx0c2FsdA:aGFzaGhhc2hoYXNoaGFzaGhhc2hoYXNoaGFzaGhhc2g"  # a 16-byte salt and a 32-byte key, both fake


def test_the_password_hash_comes_from_the_environment(run_main, monkeypatch):
    monkeypatch.setenv("APPROVAL_PASSWORD_HASH", f"  {FAKE_HASH}\n")
    run_main("--web-confirm")
    assert get_config().approval_password_hash == FAKE_HASH


@pytest.mark.parametrize("value", [None, "", "   "])
def test_web_confirm_with_no_password_hash_logs_that_the_page_refuses_everyone(
    run_main, monkeypatch, caplog, value
):
    if value is not None:
        monkeypatch.setenv("APPROVAL_PASSWORD_HASH", value)
    run_main("--web-confirm")
    assert get_config().approval_password_hash is None
    [record] = [r for r in caplog.records if "APPROVAL_PASSWORD_HASH" in r.getMessage()]
    assert record.levelname == "ERROR"
    assert "503" in record.getMessage()


def test_web_confirm_with_a_malformed_hash_logs_an_error_without_the_value(
    run_main, monkeypatch, caplog
):
    monkeypatch.setenv("APPROVAL_PASSWORD_HASH", "scrypt:16:8:1:not-secret-but-unique-x")
    run_main("--web-confirm")
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("APPROVAL_PASSWORD_HASH" in m and "503" in m for m in errors)
    assert "not-secret-but-unique-x" not in caplog.text


def test_without_web_confirm_a_missing_hash_is_not_an_error(run_main, caplog):
    run_main()
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_no_command_line_option_takes_the_password_or_its_hash():
    """README: the hash is read from the environment only. A flag's value would show
    in the process list to every account on the host."""
    captured = {}
    real_parse = argparse.ArgumentParser.parse_args

    def capture(self, *args, **kwargs):
        captured["options"] = [s for a in self._actions for s in a.option_strings]
        return real_parse(self, *args, **kwargs)

    with (
        patch.object(sys, "argv", ["api-proxy"]),
        patch.object(argparse.ArgumentParser, "parse_args", capture),
    ):
        main_mod.parse_args()
    assert captured["options"]
    assert not [o for o in captured["options"] if "password" in o or "hash" in o]


def test_uvicorn_ignores_forwarded_headers_so_the_login_throttle_counts_the_real_peer(run_main):
    """The wrong-password throttle counts by the connecting address. With uvicorn's
    proxy_headers on, a process on the proxy's own host (a trusted forwarder by
    default) could set X-Forwarded-For and take a new address for every guess."""
    mock_run = run_main("--web-confirm")
    assert mock_run.call_args.kwargs.get("proxy_headers") is False


def test_a_hash_with_a_low_work_factor_is_warned_about_at_startup(caplog):
    # Review of #29, round 2, S5: a hand-edited n=2 parsed silently. The tests' own
    # hashes use a low n for speed, so it is a warning, not a refusal.
    import logging

    from api_proxy.approval.password import hash_password
    from api_proxy.main import _check_approval_password

    caplog.set_level(logging.WARNING)
    _check_approval_password(hash_password("fake-password-123", n=2**4))
    assert "low scrypt cost" in caplog.text
    caplog.clear()
    _check_approval_password(hash_password("fake-password-123"))
    assert caplog.text == ""
