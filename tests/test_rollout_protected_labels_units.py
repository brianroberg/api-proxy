"""Small parts of the protected-labels rollout, tested without a host.

Synthetic values only.
"""

import importlib.util
import os
import signal
import subprocess
import time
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


class _Project:
    service = "api-proxy"
    directory = Path("/x")

    def __init__(self, error):
        self.error = error

    def resolved(self):
        raise self.error

    def compose(self, *args):
        return ["docker", "compose", *args]


class TestAStoppedApplyPutsTheFilesBack:
    @pytest.mark.parametrize(
        "error",
        [
            ValueError("bad json"),
            KeyError("services"),
            UnicodeDecodeError("utf-8", b"\xff", 0, 1, "x"),
        ],
    )
    def test_an_error_nobody_expected_after_the_edit_still_puts_the_file_back(
        self, tmp_path, error
    ):
        env = tmp_path / ".env"
        env.write_text("OTHER=1\n")
        plan = {
            "mode": "apply",
            "value": ID,
            "service": "api-proxy",
            "steps": ["recreate"],
            "edits": [{"file": str(env), "kind": "append"}],
        }
        with pytest.raises(type(error)):
            rollout.execute(_Project(error), plan, 0)
        assert env.read_text() == "OTHER=1\n"

    def test_a_further_interrupt_waits_while_the_files_are_put_back(self):
        before = signal.getsignal(signal.SIGINT)
        with rollout.signals_held():
            os.kill(os.getpid(), signal.SIGINT)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.05)
        assert signal.getsignal(signal.SIGINT) is before


class TestTheColonFormOfAnEnvLine:
    def test_a_line_with_a_colon_is_seen_as_compose_sees_it(self):
        """Compose reads `NAME: value` in an env file as an assignment."""
        text = f"OTHER=1\n{VAR}: {ID}\n"
        assert rollout.env_value(text, VAR) == ID
        assert rollout.remove_env_lines(text, VAR) == "OTHER=1\n"
        assert rollout.set_env_line(text, VAR, "x") == f"OTHER=1\n{VAR}=x\n"

    def test_a_colon_inside_a_value_is_left_alone(self):
        assert rollout.env_value("URL=http://synthetic.invalid:1\n", "URL") == (
            "http://synthetic.invalid:1"
        )


class TestAFailedRehearsal:
    def test_the_message_does_not_send_the_operator_to_a_directory_that_is_gone(self, tmp_path):
        """The proposed edit is tried on a throwaway copy, removed afterwards.
        A failure there must not name a command to run in the copy."""
        (tmp_path / "docker-compose.yml").write_text("services: {}\n")
        seen = []

        class Project:
            directory = tmp_path
            files = [tmp_path / "docker-compose.yml"]

            def resolved(self, directory=None, files=None):
                seen.append(directory)
                raise rollout.Stop(
                    f"`docker compose --project-directory {directory} config` failed"
                )

        with pytest.raises(rollout.Stop) as stop:
            rollout.resolved_with(Project(), {".env": "A=1\n"})

        assert seen and not seen[0].exists()
        assert str(seen[0]) not in str(stop.value)
        assert str(tmp_path) in str(stop.value)


class TestWhatGitSays:
    def test_a_refusal_by_git_is_not_reported_as_no_checkout(self, monkeypatch, tmp_path):
        def fake(args, cwd=None, check=True):
            return 128, "", "fatal: detected dubious ownership in repository at '/x'\n"

        monkeypatch.setattr(rollout, "run", fake)
        with pytest.raises(rollout.Stop) as stop:
            rollout.git_state(tmp_path)
        assert "dubious ownership" in str(stop.value)
        assert "not a git checkout" not in str(stop.value)

    def test_a_directory_that_is_no_checkout_is_still_called_that(self, monkeypatch, tmp_path):
        def fake(args, cwd=None, check=True):
            return 128, "", "fatal: not a git repository (or any of the parent directories): .git\n"

        monkeypatch.setattr(rollout, "run", fake)
        with pytest.raises(rollout.Stop) as stop:
            rollout.git_state(tmp_path)
        assert "not a git checkout" in str(stop.value)
