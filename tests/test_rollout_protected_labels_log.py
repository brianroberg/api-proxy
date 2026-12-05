"""How the protected-labels rollout reads the proxy's log.

The proxy logs every request before it checks the caller's key, and other
loggers write to the same stream, so most of what the log holds was chosen by
whoever sent the request. The rollout's go-ahead rests on one line of it. Only
a whole record in the proxy's own format, from its own logger, may count.

Synthetic ids only.
"""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "rollout_protected_labels.py"
_spec = importlib.util.spec_from_file_location("rollout_protected_labels_log", SCRIPT)
rollout = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rollout)

READ_ID = "Label_900000000000000001"
REPLY_ID = "Label_900000000000000002"
STAMP = "2031-01-01 00:00:00,000"
OWN = f"{STAMP} - api_proxy.main - "
LISTS = rollout.STARTUP_LISTS
ERROR = rollout.STARTUP_ERROR

APPLY = {"mode": "apply", "value": f"{READ_ID},{REPLY_ID}"}
UNDO = {"mode": "undo", "value": ""}


def _good(prefix=""):
    return f"{prefix}{OWN}INFO - {LISTS}{READ_ID}, {REPLY_ID}\n"


class TestTheProxysOwnRecords:
    @pytest.mark.parametrize("prefix", ["", "api-proxy-1  | ", "stack_api-proxy_1  | "])
    def test_the_startup_line_is_read_with_or_without_composes_prefix(self, prefix):
        problems, shown = rollout.startup_problems(_good(prefix), APPLY)
        assert problems == []
        assert shown == f"{LISTS}{READ_ID}, {REPLY_ID}"

    def test_a_line_listing_other_ids_is_a_problem(self):
        log = f"{OWN}INFO - {LISTS}{READ_ID}\n"
        problems, shown = rollout.startup_problems(log, APPLY)
        assert shown is None
        assert any("different ids" in problem for problem in problems)

    def test_no_line_at_all_is_a_problem(self):
        problems, _ = rollout.startup_problems(f"{OWN}INFO - Starting API Proxy\n", APPLY)
        assert any("has not appeared" in problem for problem in problems)

    def test_the_proxys_error_about_the_setting_is_a_problem(self):
        log = f"{OWN}ERROR - {ERROR}: x/y. A label is protected by its id\n" + _good()
        problems, _ = rollout.startup_problems(log, APPLY)
        assert any("ERROR about the setting" in problem for problem in problems)

    def test_after_an_undo_a_listing_is_a_problem_and_none_is_not(self):
        assert rollout.startup_problems(f"{OWN}INFO - Starting API Proxy\n", UNDO) == ([], None)
        problems, _ = rollout.startup_problems(_good(), UNDO)
        assert any("still lists" in problem for problem in problems)


# Text a caller can get into the log without the proxy having said it. Each
# holds, somewhere after the start of the line, a startup line that lists
# exactly the wanted ids, and the proxy's error text.
def _planted(text):
    return [
        # the request log: the path is the caller's
        f"{OWN}INFO - GET /x {text} - 403\n",
        f"{OWN}WARNING - Unknown endpoint accessed: GET /x{text}\n",
        # characters that splitlines() would break a line at
        *(
            f"{OWN}INFO - GET /x{sep}{text}{sep} - 403\n"
            for sep in ("\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r")
        ),
        # a whole forged record after such a character
        f"{OWN}INFO - GET /x\x1c{OWN}INFO - {text}\x1c - 403\n",
        # another logger, or a line in no log format at all
        f"{STAMP} - uvicorn.error - INFO - {text}\n",
        f"{STAMP} - api_proxy.main.evil - INFO - {text}\n",
        f"SomeError: 'x INFO - {text}' is not valid\n",
        f"INFO - {text}\n",
        f"api-proxy-1  | INFO:     {text}\n",
        # the proxy's own logger, but text before the message
        f"x {OWN}INFO - {text}\n",
    ]


class TestALineTheProxyReallyWrites:
    def test_the_proxys_own_startup_output_is_read(self):
        """The record format and logger name are taken from the proxy itself,
        not from this file: a fresh interpreter imports it and logs the lines."""
        code = (
            "from api_proxy.main import _protected_label_settings as f\n"
            f"f('{READ_ID},{REPLY_ID}')\n"
            "f('x/y')\n"
        )
        done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        listing, error = done.stderr.splitlines()[:2]

        assert rollout.startup_problems(listing + "\n", APPLY) == (
            [],
            f"{LISTS}{READ_ID}, {REPLY_ID}",
        )
        problems, _ = rollout.startup_problems(listing + "\n" + error + "\n", APPLY)
        assert len(problems) == 1 and "ERROR about the setting" in problems[0]


class TestTextACallerPlants:
    @pytest.mark.parametrize("line", _planted(f"{LISTS}{READ_ID}, {REPLY_ID}"))
    def test_a_planted_listing_does_not_pass_the_check(self, line):
        """With no startup line of the proxy's own, nothing a caller sends may
        make the check pass."""
        problems, shown = rollout.startup_problems(line, APPLY)
        assert shown is None
        assert any("has not appeared" in problem for problem in problems)

    @pytest.mark.parametrize("line", _planted(f"{LISTS}Label_900000000000000009"))
    def test_a_planted_listing_does_not_fail_a_good_apply(self, line):
        assert rollout.startup_problems(_good() + line, APPLY)[0] == []

    @pytest.mark.parametrize("line", _planted(f"{LISTS}{READ_ID}"))
    def test_a_planted_listing_does_not_fail_a_good_undo(self, line):
        assert rollout.startup_problems(line, UNDO) == ([], None)

    @pytest.mark.parametrize("line", _planted(f"{ERROR}: \x1b[2K\x1b[1Aplanted"))
    def test_a_planted_error_does_not_fail_a_good_apply(self, line):
        problems, shown = rollout.startup_problems(_good() + line, APPLY)
        assert problems == []
        assert shown == f"{LISTS}{READ_ID}, {REPLY_ID}"

    def test_a_later_planted_listing_does_not_replace_the_real_one(self):
        """The last listing decides, so a forged one after the real one must
        not be taken for it, whichever way it would turn the result."""
        real_but_wrong = f"{OWN}INFO - {LISTS}{READ_ID}\n"
        for line in _planted(f"{LISTS}{READ_ID}, {REPLY_ID}"):
            problems, shown = rollout.startup_problems(real_but_wrong + line, APPLY)
            assert shown is None
            assert any("different ids" in problem for problem in problems)

    def test_what_is_reported_holds_no_control_characters(self):
        """A listing of the proxy's own with something odd in it is shown
        escaped, never raw, on the operator's terminal."""
        log = f"{OWN}INFO - {LISTS}{READ_ID}, \x1b[8mLabel_900000000000000009\n"
        problems, _ = rollout.startup_problems(log, APPLY)
        assert problems
        assert not any("\x1b" in problem for problem in problems)
