"""Small parts of the protected-labels rollout, tested without a host.

Synthetic values only.
"""

import importlib.util
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "rollout_protected_labels.py"
_spec = importlib.util.spec_from_file_location("rollout_protected_labels_units", SCRIPT)
rollout = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rollout)

VAR = rollout.VAR
ID = "Label_900000000000000001"
SECRET = "synthetic-secret-900000"


class TestEnvFileLines:
    @pytest.mark.parametrize(
        "line",
        [f"{VAR}={ID}", f"{VAR} = {ID}", f"{VAR}= {ID}", f"export {VAR} ={ID}", f'{VAR} = "{ID}"'],
    )
    def test_an_assignment_with_spaces_round_the_equals_is_seen(self, line):
        """Compose reads these forms, so the script must too."""
        text = f"OTHER=1\n{line}\n"
        assert rollout.env_value(text, VAR) == ID
        assert VAR in rollout.env_keys(text)
        assert rollout.remove_env_lines(text, VAR) == "OTHER=1\n"
        assert rollout.set_env_line(text, VAR, "x") == f"OTHER=1\n{VAR}=x\n"

    def test_a_longer_name_or_a_comment_is_not_the_setting(self):
        text = f"{VAR}_OLD = a\n# {VAR} = b\n"
        assert rollout.env_value(text, VAR) is None
        assert rollout.remove_env_lines(text, VAR) == text


class TestWhatAFailedCommandPrints:
    def _failing(self, monkeypatch, stderr):
        def fake(args, **kwargs):
            return subprocess.CompletedProcess(args, 1, stdout="", stderr=stderr)

        monkeypatch.setattr(rollout.subprocess, "run", fake)

    def test_composes_own_message_is_not_repeated(self, monkeypatch):
        """Compose quotes the offending env-file line in some errors, and the
        operator pastes this output into tickets."""
        self._failing(monkeypatch, f"failed to read .env: line 3: NTFY_TOKEN={SECRET} bad")
        with pytest.raises(rollout.Stop) as stop:
            rollout.run(["docker", "compose", "--project-directory", "/x", "config"])
        assert SECRET not in str(stop.value)
        assert "exit 1" in str(stop.value)
        assert "run it yourself" in str(stop.value)

    def test_a_permission_problem_still_gets_its_hint(self, monkeypatch):
        self._failing(monkeypatch, f"permission denied {SECRET}")
        with pytest.raises(rollout.Stop) as stop:
            rollout.run(["docker", "compose", "config"])
        assert "with sudo" in str(stop.value)
        assert SECRET not in str(stop.value)

    def test_another_commands_message_is_shown(self, monkeypatch):
        self._failing(monkeypatch, "fatal: not a git repository")
        with pytest.raises(rollout.Stop) as stop:
            rollout.run(["git", "status"])
        assert "not a git repository" in str(stop.value)
