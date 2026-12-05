"""The rollout script for protected labels (scripts/rollout_protected_labels.py).

Two layers. The text helpers are tested directly. The script as a whole is run
as a subprocess against a throwaway compose project and git checkout, with a
stand-in `docker` first on PATH: it passes `docker compose config` through to
the real docker (which needs no daemon for that), so the question "does the
setting reach the service" is answered by compose itself, and it fakes and
records everything that would touch a container (ps, inspect, build, up, logs,
exec). The label lookup the script runs inside the container is faked too: the
stand-in answers with a synthetic label list.

Everything here is synthetic: no real host, label or secret.
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "rollout_protected_labels.py"
_spec = importlib.util.spec_from_file_location("rollout_protected_labels", SCRIPT)
rollout = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rollout)

VAR = "PROTECTED_LABEL_IDS"
SECRET = "synthetic-token-900000"
READ_ID = "Label_900000000000000001"
REPLY_ID = "Label_900000000000000002"
OTHER_ID = "Label_900000000000000003"
READ_NAME = "synthetic/relay-ok"
REPLY_NAME = "synthetic/reply-ok"
LABELS = [
    {"id": "INBOX", "name": "INBOX", "type": "system"},
    {"id": READ_ID, "name": READ_NAME, "type": "user"},
    {"id": REPLY_ID, "name": REPLY_NAME, "type": "user"},
    {"id": OTHER_ID, "name": "synthetic/private-900003", "type": "user"},
]
STARTUP = "Protected Gmail labels (cannot be added through the proxy): "


# =============================================================================
# Text helpers
# =============================================================================


class TestTheIdFormIsTheProxys:
    """The script cannot import the proxy on the Docker host, so it carries its
    own copy of the form an entry must have. They must not drift apart: an id
    the script wrote and the proxy would not take shuts every label add."""

    def test_the_script_takes_exactly_what_the_proxy_takes(self):
        from api_proxy.gmail import protected_labels

        assert rollout._LABEL_ID.pattern == protected_labels._ID_FORM.pattern
        assert rollout._LABEL_ID.flags == protected_labels._ID_FORM.flags

    @pytest.mark.parametrize("value", ["relay-ok", "INBOX", "Label_0900001", "Label_"])
    def test_what_the_proxy_would_call_unusable_is_refused(self, value):
        with pytest.raises(rollout.Stop):
            rollout.parse_ids(value)


class TestLabelIdsArgument:
    def test_ids_are_split_trimmed_and_deduplicated(self):
        assert rollout.parse_ids(f" {REPLY_ID},{READ_ID} ,{READ_ID}") == [REPLY_ID, READ_ID]
        assert rollout.parse_ids(None) == []

    @pytest.mark.parametrize(
        "value", ["synthetic/relay-ok", "Label_1 Label_2", "Label_1;rm", "$(x)", "Label_1,,"]
    )
    def test_anything_that_is_not_ids_stops(self, value):
        with pytest.raises(rollout.Stop):
            rollout.parse_ids(value)


class TestChoosingLabels:
    def test_ids_and_names_resolve_to_the_accounts_labels_sorted_by_id(self):
        chosen = rollout.choose_labels(LABELS, [REPLY_ID], [READ_NAME])
        assert chosen == [{"id": READ_ID, "name": READ_NAME}, {"id": REPLY_ID, "name": REPLY_NAME}]

    def test_the_same_label_by_id_and_by_name_is_one_label(self):
        assert rollout.choose_labels(LABELS, [READ_ID], [READ_NAME]) == [
            {"id": READ_ID, "name": READ_NAME}
        ]

    def test_an_id_the_account_does_not_have_stops(self):
        with pytest.raises(rollout.Stop, match="Label_900000000000000009"):
            rollout.choose_labels(LABELS, ["Label_900000000000000009"], [])

    def test_a_name_the_account_does_not_have_stops_and_says_how_to_create_it(self):
        with pytest.raises(rollout.Stop) as stop:
            rollout.choose_labels(LABELS, [], ["synthetic/missing"])
        assert "synthetic/missing" in str(stop.value)
        assert "Create it in Gmail" in str(stop.value)
        # The account's other labels are not listed.
        assert "private-900003" not in str(stop.value)

    def test_a_name_is_matched_exactly(self):
        with pytest.raises(rollout.Stop):
            rollout.choose_labels(LABELS, [], [READ_NAME.upper()])

    def test_a_system_label_stops(self):
        with pytest.raises(rollout.Stop, match="system label"):
            rollout.choose_labels(LABELS, ["INBOX"], [])

    def test_two_labels_with_one_name_stop(self):
        twice = [*LABELS, {"id": "Label_900000000000000004", "name": READ_NAME, "type": "user"}]
        with pytest.raises(rollout.Stop, match="more than one"):
            rollout.choose_labels(twice, [], [READ_NAME])


class TestLookupAnswer:
    def test_the_label_list_is_read_from_the_last_json_line(self):
        out = "warning: something uv printed\n" + json.dumps({"status": 200, "labels": LABELS})
        assert rollout.labels_from_lookup(out) == LABELS

    @pytest.mark.parametrize(
        "out",
        ["", "not json", json.dumps({"status": 401, "labels": []}), json.dumps({"status": 200})],
    )
    def test_anything_else_stops(self, out):
        with pytest.raises(rollout.Stop):
            rollout.labels_from_lookup(out)

    def test_the_token_file_is_taken_from_the_containers_command(self):
        container = {"Config": {"Cmd": ["uv", "run", "api-proxy", "--token-file", "/x/t.json"]}}
        assert rollout.token_file_of(container) == "/x/t.json"
        assert rollout.token_file_of({"Config": {"Cmd": None}}) == "/app/credentials/token.json"


class TestTheLookupCodeAgainstThisCodebase:
    """The code the script runs inside the container, run here against the
    proxy's real Gmail client with Gmail itself mocked."""

    def test_it_makes_one_get_of_the_label_list_and_prints_it(
        self, httpx_mock, tmp_path, monkeypatch, capsys
    ):
        from api_proxy import config as config_mod

        monkeypatch.setattr(config_mod, "_config", config_mod._config)
        token = tmp_path / "token.json"
        token.write_text(
            json.dumps(
                {
                    "token": "synthetic-access-900000",
                    "refresh_token": "synthetic-refresh-900000",
                    "client_id": "synthetic-client",
                    "client_secret": "synthetic-secret",
                }
            )
        )
        httpx_mock.add_response(
            url="https://gmail.googleapis.com/gmail/v1/users/me/labels",
            json={"labels": [{**label, "messagesTotal": 9} for label in LABELS]},
        )
        monkeypatch.setattr(sys, "argv", ["-c", str(token)])

        exec(compile(rollout.LOOKUP_CODE, "<lookup>", "exec"), {"__name__": "__lookup__"})

        assert rollout.labels_from_lookup(capsys.readouterr().out) == LABELS
        (request,) = httpx_mock.get_requests()
        assert request.method == "GET"
        assert request.content == b""


class TestStartupLine:
    def test_it_must_list_exactly_the_ids(self):
        line = f"2026-01-01 INFO - {STARTUP}{READ_ID}, {REPLY_ID}"
        assert rollout.ids_in_startup_line(line) == {READ_ID, REPLY_ID}
        assert rollout.ids_in_startup_line("INFO - Starting API Proxy") is None


class TestSetEnvLine:
    def test_replacing_keeps_the_other_lines_and_leaves_one_assignment(self):
        text = f"A=1\n{VAR}=old\nB=2\nexport {VAR}=older\n"
        assert rollout.set_env_line(text, VAR, "new") == f"A=1\nB=2\n{VAR}=new\n"


class TestEnvFileText:
    def test_value_of_the_last_assignment(self):
        text = f"A=1\n{VAR}=old\nexport {VAR}='primary'\n"
        assert rollout.env_value(text, VAR) == "primary"
        assert rollout.env_value(text, "MISSING") is None

    def test_a_longer_name_is_not_a_match(self):
        assert rollout.env_value(f"{VAR}_X=1\n", VAR) is None

    def test_append_adds_one_line_and_a_missing_newline(self):
        assert rollout.add_env_line("A=1", VAR, "primary") == f"A=1\n{VAR}=primary\n"
        assert rollout.add_env_line("A=1\n", VAR, "primary") == f"A=1\n{VAR}=primary\n"
        assert rollout.add_env_line("", VAR, "primary") == f"{VAR}=primary\n"

    def test_remove_takes_only_that_variables_lines(self):
        text = f"A=1\n{VAR}=primary\n{VAR}_X=keep\nB=2\n"
        assert rollout.remove_env_lines(text, VAR) == f"A=1\n{VAR}_X=keep\nB=2\n"


MAPPING_COMPOSE = textwrap.dedent(
    """\
    services:
      other:
        image: busybox
        environment:
          OTHER: "1"
      api-proxy:
        build: ../src
        environment:
          NTFY_TOKEN: ${NTFY_TOKEN}
          # a comment
          EXTERNAL_BASE_URL: ${EXTERNAL_BASE_URL:-}
        volumes:
          - ./logs:/app/logs
    """
)

LIST_COMPOSE = textwrap.dedent(
    """\
    services:
      api-proxy:
        build: ../src
        environment:
        - NTFY_TOKEN=${NTFY_TOKEN}
        - EXTERNAL_BASE_URL
        volumes:
        - ./logs:/app/logs
    """
)


class TestInsertEnvironmentEntry:
    def test_mapping_style_gets_a_mapping_entry_after_the_last_one(self):
        new, at, line = rollout.insert_environment_entry(MAPPING_COMPOSE, "api-proxy", VAR)
        assert line == f"      {VAR}: ${{{VAR}:-}}"
        lines = new.split("\n")
        assert lines[at - 1] == line
        assert lines[at - 2].strip() == "EXTERNAL_BASE_URL: ${EXTERNAL_BASE_URL:-}"
        assert lines[at].strip() == "volumes:"
        # Nothing else moved: taking the line out gives the original back.
        del lines[at - 1]
        assert "\n".join(lines) == MAPPING_COMPOSE

    def test_list_style_at_the_keys_own_indent_gets_a_list_item(self):
        new, at, line = rollout.insert_environment_entry(LIST_COMPOSE, "api-proxy", VAR)
        assert line == f"    - {VAR}=${{{VAR}:-}}"
        lines = new.split("\n")
        assert lines[at - 2] == "    - EXTERNAL_BASE_URL"
        assert lines[at] == "    volumes:"

    def test_another_services_block_is_left_alone(self):
        new, _, _ = rollout.insert_environment_entry(MAPPING_COMPOSE, "api-proxy", VAR)
        assert new.split("\n")[:5] == MAPPING_COMPOSE.split("\n")[:5]

    def test_an_entry_already_there_means_no_change(self):
        once, _, _ = rollout.insert_environment_entry(MAPPING_COMPOSE, "api-proxy", VAR)
        assert rollout.insert_environment_entry(once, "api-proxy", VAR) == (once, None, None)
        once, _, _ = rollout.insert_environment_entry(LIST_COMPOSE, "api-proxy", VAR)
        assert rollout.insert_environment_entry(once, "api-proxy", VAR) == (once, None, None)

    @pytest.mark.parametrize(
        "text",
        [
            pytest.param("services:\n  api-proxy:\n    build: .\n", id="no-environment-block"),
            pytest.param(
                "services:\n  api-proxy:\n    environment: {A: b}\n", id="flow-style-block"
            ),
            pytest.param("services:\n  api-proxy:\n    environment:\n\t  A: b\n", id="tabs"),
            pytest.param(
                "services:\n  api-proxy:\n    environment:\n      A: |\n        x\n        y\n",
                id="multi-line-value",
            ),
            pytest.param("services:\n  web:\n    environment:\n      A: b\n", id="no-such-service"),
            pytest.param("version: '3'\n", id="no-services"),
        ],
    )
    def test_a_layout_it_is_not_sure_of_gives_none(self, text):
        assert rollout.insert_environment_entry(text, "api-proxy", VAR) is None


class TestResolvedConfigChecks:
    def test_changed_paths_names_exactly_what_differs(self):
        before = {"services": {"api-proxy": {"environment": {"A": "1"}, "volumes": [{"t": 1}]}}}
        after = {
            "services": {"api-proxy": {"environment": {"A": "1", VAR: "p"}, "volumes": [{"t": 1}]}}
        }
        assert rollout.changed_paths(before, after) == [rollout.env_path_in_config("api-proxy")]
        assert rollout.changed_paths(before, before) == []

    def test_only_the_variable_itself_may_change_and_other_services_are_named(self):
        own = rollout.env_path_in_config("api-proxy")
        other = rollout.env_path_in_config("other")
        assert rollout.others_seeing([own], "api-proxy") == []
        assert rollout.others_seeing([other, own], "api-proxy") == ["other"]
        # Not reaching the service at all, or touching anything else, is not acceptable.
        assert rollout.others_seeing([], "api-proxy") is None
        assert rollout.others_seeing([other], "api-proxy") is None
        assert (
            rollout.others_seeing([own, "services.api-proxy.volumes[0].source"], "api-proxy")
            is None
        )
        assert (
            rollout.others_seeing([own, "services.other.environment.NTFY_TOKEN"], "api-proxy")
            is None
        )
        assert rollout.others_seeing([own, f"services.other.labels.{VAR}"], "api-proxy") is None

    def test_the_plan_code_follows_the_plan(self):
        plan = {"edits": [{"file": "/x/.env", "line": "A=1"}], "steps": ["build"]}
        assert rollout.plan_code(plan) == rollout.plan_code(json.loads(json.dumps(plan)))
        assert rollout.plan_code(plan) != rollout.plan_code({**plan, "steps": []})


# =============================================================================
# The script, end to end
# =============================================================================

FAKE_DOCKER = r'''#!/usr/bin/env python3
"""Stand-in docker: real `compose config`, everything else faked and recorded."""
import json, os, subprocess, sys

argv = sys.argv[1:]
state_path = os.environ["FAKE_DOCKER_STATE"]
state = json.load(open(state_path))
with open(os.environ["FAKE_DOCKER_CALLS"], "a") as calls:
    calls.write(json.dumps(argv) + "\n")

def save():
    json.dump(state, open(state_path, "w"))

def real(args):
    return subprocess.run([state["real_docker"], *args], capture_output=True, text=True)

VAR = "PROTECTED_LABEL_IDS"
if argv[:1] == ["ps"]:
    wanted = [a.split("=", 2)[2] for a in argv if a.startswith("label=com.docker.compose.service=")]
    for c in state["containers"]:
        service = c["Config"]["Labels"]["com.docker.compose.service"]
        if wanted and service == wanted[0]:
            print(c["Id"])
        elif not wanted:
            print(service)
elif argv[:1] == ["inspect"]:
    print(json.dumps([c for c in state["containers"] if c["Id"] in argv[1:]]))
elif argv[:1] == ["compose"]:
    verbs = ("config", "build", "up", "ps", "logs", "exec")
    at = next(i for i, a in enumerate(argv) if a in verbs)
    head, verb, rest = argv[:at], argv[at], argv[at + 1:]
    if verb == "config":
        done = real(argv)
        out = done.stdout
        project_dir = head[head.index("--project-directory") + 1]
        if state.get("real_config_hides_var") and project_dir == state["stack"] and done.returncode == 0:
            resolved = json.loads(out)
            for service in resolved["services"].values():
                (service.get("environment") or {}).pop(VAR, None)
            out = json.dumps(resolved)
        sys.stdout.write(out); sys.stderr.write(done.stderr); sys.exit(done.returncode)
    elif verb == "build":
        if state.get("build_interrupts"):
            import signal, time
            os.kill(os.getppid(), getattr(signal, state["build_interrupts"]))
            time.sleep(5)
        sys.exit(state.get("build_exit", 0))
    elif verb == "up" and state.get("up_exit"):
        sys.stderr.write("synthetic: up failed\n"); sys.exit(state["up_exit"])
    elif verb == "up":
        service = rest[-1]
        resolved = json.loads(real(head + ["config", "--format", "json"]).stdout)
        env = resolved["services"][service].get("environment") or {}
        for c in state["containers"]:
            if c["Config"]["Labels"]["com.docker.compose.service"] == service:
                c["Config"]["Env"] = [f"{k}={v}" for k, v in env.items()]
                c["State"]["Running"] = not state.get("crash")
        value = env.get(VAR)
        own = "api-proxy-1  | 2031-01-01 00:00:00,000 - api_proxy.main - "
        logs = own + "INFO - Starting API Proxy on 0.0.0.0:8000\n"
        if state.get("bad_entry"):
            logs += (own + "ERROR - PROTECTED_LABEL_IDS has entries that are not Gmail label ids: x/y. "
                     "A label is protected by its id\n")
        if value and not state.get("old_image"):
            ids = sorted(value.split(",")) + state.get("extra_ids", [])
            logs += own + "INFO - Protected Gmail labels (cannot be added through the proxy): " + ", ".join(ids) + "\n"
        state["logs"] = logs
        save()
    elif verb == "ps":
        for c in state["containers"]:
            if c["Config"]["Labels"]["com.docker.compose.service"] == rest[-1]:
                print(c["Id"])
    elif verb == "logs":
        sys.stdout.write(state.get("logs", "") + state.get("planted_log", ""))
    elif verb == "exec":
        if state.get("lookup_exit"):
            sys.stderr.write("synthetic lookup failure\n"); sys.exit(state["lookup_exit"])
        print("a line uv might print")
        print(json.dumps({"status": state.get("lookup_status", 200), "labels": state["labels"]}))
else:
    sys.exit(f"fake docker: unexpected {argv}")
'''

ENV_FILE_COMPOSE = textwrap.dedent(
    """\
    services:
      api-proxy:
        build: ../src
        env_file: .env
        volumes:
          - ./logs:/app/logs
      other:
        image: busybox
    """
)


def _git(cwd, *args):
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Synthetic",
        "GIT_AUTHOR_EMAIL": "synthetic@example.com",
        "GIT_COMMITTER_NAME": "Synthetic",
        "GIT_COMMITTER_EMAIL": "synthetic@example.com",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
    }
    done = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


@pytest.fixture(scope="module")
def real_docker():
    """Path of the real docker, whose `compose config` the stand-in passes through to."""
    path = shutil.which("docker")
    usable = bool(path) and (
        subprocess.run([path, "compose", "version"], capture_output=True).returncode == 0
    )
    if not usable:
        if os.environ.get("CI"):
            pytest.fail("docker compose is needed for the rollout-script tests and is not here")
        pytest.skip("docker compose is not installed")
    return path


class Host:
    """A throwaway 'Docker host': a compose project, a checkout, and the stand-in docker."""

    def __init__(self, root: Path, real_docker: str):
        self.root = root
        self.stack = root / "stack"
        self.src = root / "src"
        self.calls_file = root / "docker-calls.jsonl"
        self.state_file = root / "docker-state.json"
        bin_dir = root / "bin"
        bin_dir.mkdir()
        fake = bin_dir / "docker"
        fake.write_text(FAKE_DOCKER)
        fake.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_DOCKER_STATE": str(self.state_file),
            "FAKE_DOCKER_CALLS": str(self.calls_file),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_SYSTEM": os.devnull,
        }
        for name in ("COMPOSE_FILE", "COMPOSE_PROJECT_NAME", VAR, "NTFY_TOKEN"):
            self.env.pop(name, None)

        # An upstream with the feature merged, and a checkout one commit behind it.
        seed = root / "seed"
        seed.mkdir()
        _git(seed, "init", "-q", "-b", "main")
        (seed / "Dockerfile").write_text("FROM scratch\n")
        _git(seed, "add", "-A")
        _git(seed, "commit", "-q", "-m", "before the change")
        _git(root, "clone", "-q", "--bare", str(seed), "origin.git")
        _git(root, "clone", "-q", str(root / "origin.git"), "src")
        feature = seed / rollout.FEATURE_FILE
        feature.parent.mkdir(parents=True)
        feature.write_text("# synthetic stand-in for the merged change\n")
        _git(seed, "add", "-A")
        _git(seed, "commit", "-q", "-m", "the change")
        _git(seed, "push", "-q", str(root / "origin.git"), "main")
        self.upstream_head = _git(seed, "rev-parse", "HEAD")

        self.stack.mkdir()
        (self.stack / "logs").mkdir()
        self.write_compose(ENV_FILE_COMPOSE)
        (self.stack / ".env").write_text(f"NTFY_TOKEN={SECRET}\n")
        (self.stack / ".env").chmod(0o600)
        self.set_state(
            real_docker=real_docker,
            stack=str(self.stack),
            labels=LABELS,
            containers=[
                self._container("api-proxy", "c900001"),
                self._container("other", "c900002"),
            ],
        )

    def _container(self, service, ident):
        return {
            "Id": ident,
            "State": {"Running": True},
            "Config": {
                "Env": [f"NTFY_TOKEN={SECRET}"],
                "Cmd": ["uv", "run", "api-proxy", "--token-file", "/app/credentials/token.json"],
                "Labels": {
                    "com.docker.compose.service": service,
                    "com.docker.compose.project": "stack",
                    "com.docker.compose.project.working_dir": str(self.stack),
                    "com.docker.compose.project.config_files": str(
                        self.stack / "docker-compose.yml"
                    ),
                },
            },
        }

    def write_compose(self, text):
        (self.stack / "docker-compose.yml").write_text(text)

    def set_state(self, **changes):
        state = json.loads(self.state_file.read_text()) if self.state_file.exists() else {}
        state.update(changes)
        self.state_file.write_text(json.dumps(state))

    def run(self, *args, labels=("--label-ids", READ_ID)):
        chooses = {"--label-ids", "--label-name", "--undo"} & set(args)
        if labels and not chooses:
            args = (*labels, *args)
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--wait", "0", *args],
            cwd=self.root,
            env=self.env,
            capture_output=True,
            text=True,
        )

    def plan_code(self, *args):
        done = self.run(*args)
        assert done.returncode == 0, done.stdout + done.stderr
        assert "DRY RUN: no file in the compose project" in done.stdout
        return done.stdout.rsplit("--plan ", 1)[1].split()[0]

    def apply(self, *args):
        return self.run(*args, "--apply", "--plan", self.plan_code(*args))

    def calls(self):
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    @staticmethod
    def _verb(call):
        """The compose subcommand of a recorded call (not a word of what it runs)."""
        known = {"config", "build", "up", "ps", "logs", "exec", "run", "restart", "down"}
        known |= {"rm", "stop", "pull", "start", "kill", "create"}
        if call[:1] != ["compose"]:
            return None
        return next((word for word in call[1:] if word in known), None)

    def changing_calls(self):
        """Compose calls that build, start, stop or remove something."""
        reading = {"config", "ps", "logs", "exec", None}
        return [call for call in self.calls() if self._verb(call) not in reading]

    def exec_calls(self):
        return [call for call in self.calls() if self._verb(call) == "exec"]

    def snapshot(self):
        """Every file under the stack directory with its text and mode, plus the checkout's HEAD."""
        files = {
            str(path.relative_to(self.stack)): (path.read_text(), path.stat().st_mode)
            for path in sorted(self.stack.rglob("*"))
            if path.is_file()
        }
        return files, _git(self.src, "rev-parse", "HEAD"), _git(self.src, "status", "--porcelain")

    def env_text(self):
        return (self.stack / ".env").read_text()


@pytest.fixture
def host(tmp_path, real_docker):
    return Host(tmp_path, real_docker)


class TestDryRun:
    def test_it_says_what_it_would_do_and_changes_nothing(self, host):
        before = host.snapshot()
        done = host.run()
        assert done.returncode == 0, done.stderr
        assert f"{VAR}={READ_ID}" in done.stdout
        assert str(host.stack / ".env") in done.stdout
        assert f"{READ_ID}  (named {READ_NAME!r} in Gmail)" in done.stdout
        assert "docker compose up -d --no-deps --force-recreate api-proxy" in done.stdout
        assert f"{host.upstream_head[:12]}" in done.stdout
        assert (
            "DRY RUN: no file in the compose project, no setting and no container was changed."
            in done.stdout
        )
        assert host.snapshot() == before
        assert host.changing_calls() == []

    def test_it_says_which_calls_it_did_make(self, host):
        done = host.run()
        assert "asked Gmail for the label list" in done.stdout
        # The proxy's client may renew its stored token on the way: said, not hidden.
        assert "may renew the stored token" in done.stdout
        assert "git fetch" in done.stdout

    def test_the_lookup_runs_in_the_service_container_with_its_token_file(self, host):
        host.run()
        (call,) = host.exec_calls()
        assert call[call.index("exec") + 1 : call.index("exec") + 3] == ["-T", "api-proxy"]
        assert call[-1] == "/app/credentials/token.json"
        # The code it runs asks Gmail for the label list and nothing else.
        code = call[-2]
        assert '"GET", "/gmail/v1/users/me/labels"' in code
        assert "POST" not in code and "DELETE" not in code and "PUT" not in code

    def test_it_shows_only_the_chosen_label_and_no_env_value(self, host):
        done = host.run()
        shown = done.stdout + done.stderr
        assert SECRET not in shown
        assert "private-900003" not in shown
        assert REPLY_NAME not in shown

    def test_it_leaves_no_temporary_directory_behind(self, host, tmp_path):
        temp = tmp_path / "tmp"
        temp.mkdir()
        host.env["TMPDIR"] = str(temp)
        host.run()
        assert list(temp.iterdir()) == []

    def test_the_plan_code_is_stable_and_follows_the_labels(self, host):
        assert host.plan_code() == host.plan_code()
        assert host.plan_code() != host.plan_code("--label-ids", f"{READ_ID},{REPLY_ID}")


class TestChoosingTheLabels:
    def test_without_a_label_it_says_how_to_make_one_and_stops(self, host):
        before = host.snapshot()
        done = host.run(labels=None)
        assert done.returncode == 1
        assert "--label-name" in done.stderr
        assert "Create the label in Gmail" in done.stderr
        assert host.snapshot() == before
        assert host.changing_calls() == []

    def test_a_label_can_be_chosen_by_name(self, host):
        done = host.run("--label-name", READ_NAME)
        assert done.returncode == 0, done.stderr
        assert f"{VAR}={READ_ID}" in done.stdout
        # The command to apply carries the id, which a rename does not change.
        assert f"--label-ids {READ_ID} --apply" in done.stdout

    def test_two_labels_by_name_and_id(self, host):
        done = host.run("--label-name", REPLY_NAME, "--label-ids", READ_ID)
        assert f"{VAR}={READ_ID},{REPLY_ID}" in done.stdout

    def test_a_name_gmail_does_not_have_stops(self, host):
        done = host.run("--label-name", "synthetic/missing")
        assert done.returncode == 1
        assert "Create it in Gmail" in done.stderr
        assert host.changing_calls() == []

    def test_an_id_gmail_does_not_have_stops(self, host):
        done = host.run("--label-ids", "Label_900000000000000009")
        assert done.returncode == 1
        assert "Label_900000000000000009" in done.stderr
        assert "No file in the compose project and no container was changed." in done.stderr

    def test_a_lookup_that_fails_stops(self, host):
        host.set_state(lookup_exit=1)
        done = host.run()
        assert done.returncode == 1
        assert "could not ask Gmail for the label list" in done.stderr
        assert "--skip-label-check" in done.stderr

    def test_a_lookup_gmail_refuses_stops(self, host):
        host.set_state(lookup_status=401)
        assert host.run().returncode == 1

    def test_the_check_can_be_skipped_for_ids_and_the_plan_says_so(self, host):
        host.set_state(lookup_exit=1)
        done = host.run("--skip-label-check")
        assert done.returncode == 0, done.stderr
        assert "NOT CHECKED against Gmail" in done.stdout
        assert host.exec_calls() == []
        assert "--skip-label-check --apply" in done.stdout

    def test_an_apply_with_unchecked_ids_says_so_again_at_the_end(self, host):
        """The proxy lists whatever id it was given. With the Gmail check
        skipped, "Done" alone would read as the label being protected."""
        done = host.apply("--label-ids", READ_ID, "--skip-label-check")
        assert done.returncode == 0, done.stdout + done.stderr
        after_done = done.stdout.split("Done:", 1)[1]
        assert "NOT CHECKED against Gmail" in after_done

    def test_a_checked_apply_carries_no_such_reminder(self, host):
        done = host.apply()
        assert "NOT CHECKED" not in done.stdout.split("Done:", 1)[1]

    def test_the_check_cannot_be_skipped_for_a_name(self, host):
        done = host.run("--label-name", READ_NAME, "--skip-label-check")
        assert done.returncode == 1
        assert host.calls() == []


class TestFilesItCannotReadOrWrite:
    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads anything")
    def test_an_unreadable_env_file_stops_the_dry_run_plainly(self, host):
        (host.stack / ".env").chmod(0o000)
        try:
            done = host.run()
        finally:
            (host.stack / ".env").chmod(0o600)
        assert done.returncode == 1
        assert "STOPPED" in done.stderr
        assert "Traceback" not in done.stderr


class TestApply:
    def test_it_adds_the_line_updates_the_checkout_and_recreates_only_the_service(self, host):
        done = host.apply()
        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text() == f"NTFY_TOKEN={SECRET}\n{VAR}={READ_ID}\n"
        assert (host.stack / ".env").stat().st_mode & 0o777 == 0o600
        assert _git(host.src, "rev-parse", "HEAD") == host.upstream_head
        changing = host.changing_calls()
        assert [call[-2:] if "build" in call else call[-5:] for call in changing] == [
            ["build", "api-proxy"],
            ["up", "-d", "--no-deps", "--force-recreate", "api-proxy"],
        ]
        # The proxy's own startup line is shown as the verification.
        assert f"{STARTUP}{READ_ID}" in done.stdout
        assert "Done: " in done.stdout
        backups = [p.name for p in host.stack.iterdir() if ".bak-issue27-" in p.name]
        assert len(backups) == 1 and backups[0].startswith(".env.bak-issue27-")

    def test_every_compose_call_names_the_project_and_its_file(self, host):
        host.apply()
        for call in host.calls():
            if call[:1] == ["compose"]:
                assert call[1:3] == ["-p", "stack"]
                assert "--project-directory" in call and "-f" in call

    def test_without_the_plan_code_nothing_happens(self, host):
        before = host.snapshot()
        done = host.run("--apply")
        assert done.returncode == 1
        assert host.snapshot() == before
        assert host.changing_calls() == []

    def test_a_plan_that_changed_since_the_dry_run_is_refused(self, host):
        code = host.plan_code()
        (host.stack / ".env").write_text(f"NTFY_TOKEN={SECRET}\nEXTRA=1\n{VAR}={REPLY_ID}\n")
        before = host.snapshot()
        done = host.run("--apply", "--plan", code)
        assert done.returncode == 1
        assert host.snapshot() == before
        assert host.changing_calls() == []

    def test_a_second_run_changes_nothing_and_checks_what_the_proxy_says(self, host):
        host.apply()
        before = host.snapshot()
        done = host.run()
        assert done.returncode == 0
        assert "Nothing to change" in done.stdout
        assert "Protected Gmail labels (cannot be added through the proxy): " + READ_ID in (
            done.stdout
        )
        assert host.snapshot() == before

    @pytest.mark.parametrize(
        "fault", [{"old_image": True}, {"extra_ids": ["Label_900000000000000009"]}]
    )
    def test_a_rerun_after_a_failed_check_does_not_say_it_is_applied(self, host, fault):
        """The files and the container have the setting, so there is nothing to
        change, but the proxy is not enforcing it. "Already applied" would be
        read as the go-ahead."""
        host.set_state(**fault)
        assert host.apply().returncode == 1

        done = host.run()

        assert done.returncode == 1
        assert "already applied" not in done.stdout
        assert "does not confirm it" in done.stderr
        assert "NOT PROTECTED" in done.stderr


class TestWhatElseTheRecreateBringsIn:
    """`up` recreates the service from the files as they are, not only with
    this script's one line. The operator's yes has to cover that too."""

    def test_a_setting_waiting_in_the_files_is_named_in_the_dry_run(self, host):
        (host.stack / ".env").write_text("NTFY_TOKEN=synthetic-rotated-900001\n")

        done = host.run()

        assert done.returncode == 0, done.stderr
        assert "differ between the files and the running container: NTFY_TOKEN" in done.stdout
        # The name, not either value.
        assert "synthetic-rotated-900001" not in done.stdout
        assert SECRET not in done.stdout

    def test_with_nothing_waiting_it_says_so(self, host):
        done = host.run()
        assert "differ between the files and the running container" not in done.stdout
        assert "as they are on disk at that moment" in done.stdout

    @pytest.mark.parametrize("change", ["env", "compose", "top-level"])
    def test_a_change_to_the_service_after_the_dry_run_refuses_the_apply(self, host, change):
        with_volume = ENV_FILE_COMPOSE.replace(
            "      - ./logs:/app/logs\n", "      - ./logs:/app/logs\n      - synthetic:/data\n"
        )
        if change == "top-level":
            # A definition the service uses but that is not part of its block.
            assert with_volume != ENV_FILE_COMPOSE
            host.write_compose(with_volume + "volumes:\n  synthetic: {}\n")
        code = host.plan_code()
        if change == "env":
            with open(host.stack / ".env", "a") as handle:
                handle.write("NEW_SETTING=1\n")
        elif change == "compose":
            host.write_compose(
                ENV_FILE_COMPOSE.replace(
                    "    env_file: .env\n", "    env_file: .env\n    privileged: true\n"
                )
            )
        else:
            host.write_compose(
                with_volume + "volumes:\n  synthetic:\n    driver_opts:\n      o: ro\n"
            )
        before = host.snapshot()

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "something changed since the dry run" in done.stderr
        assert host.snapshot() == before
        assert host.changing_calls() == []


class TestAValueExportedInTheShell:
    def test_it_is_not_taken_for_the_files_setting(self, host):
        """The operator has the variable exported in the shell that runs the
        script. Compose would resolve it from there, the script would call the
        setting "already in place", and the next `up` from another shell would
        drop it. The line must be written to the file."""
        host.write_compose(
            LIST_COMPOSE.replace(
                "    - EXTERNAL_BASE_URL\n",
                "    - EXTERNAL_BASE_URL\n    - PROTECTED_LABEL_IDS=${PROTECTED_LABEL_IDS:-}\n",
            )
        )
        host.env = {**host.env, VAR: READ_ID}

        done = host.apply()

        assert done.returncode == 0, done.stdout + done.stderr
        assert "already in place" not in done.stdout
        assert f"{VAR}={READ_ID}" in host.env_text()


class TestAddingASecondLabel:
    def test_the_line_is_replaced_and_both_ids_end_up_protected(self, host):
        assert host.apply().returncode == 0
        done = host.run("--label-ids", f"{READ_ID},{REPLY_ID}")
        assert done.returncode == 0, done.stderr
        assert f"now {VAR}={READ_ID}" in done.stdout
        assert f"{VAR}={READ_ID},{REPLY_ID}" in done.stdout
        assert "no longer protected" not in done.stdout.lower()

        done = host.apply("--label-ids", f"{READ_ID},{REPLY_ID}")
        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text() == f"NTFY_TOKEN={SECRET}\n{VAR}={READ_ID},{REPLY_ID}\n"
        assert f"{STARTUP}{READ_ID}, {REPLY_ID}" in done.stdout

    def test_dropping_a_label_is_pointed_out(self, host):
        assert host.apply("--label-ids", f"{READ_ID},{REPLY_ID}").returncode == 0
        done = host.run("--label-ids", REPLY_ID)
        assert done.returncode == 0, done.stderr
        assert f"NO LONGER PROTECTED after this: {READ_ID}" in done.stdout


class TestWhenServicesShareOneEnvFile:
    def test_the_plan_names_the_other_service_that_will_see_the_setting(self, host):
        host.write_compose(
            ENV_FILE_COMPOSE.replace("image: busybox", "image: busybox\n    env_file: .env")
        )
        done = host.run()
        assert done.returncode == 0, done.stderr
        assert "also read by: other" in done.stdout
        assert host.apply().returncode == 0
        assert all(call[-1] == "api-proxy" for call in host.changing_calls())


class TestWhenTheComposeFileListsVariablesOneByOne:
    @pytest.mark.parametrize(
        ("compose", "entry"),
        [
            (MAPPING_COMPOSE, f"      {VAR}: ${{{VAR}:-}}"),
            (LIST_COMPOSE, f"    - {VAR}=${{{VAR}:-}}"),
        ],
        ids=["mapping", "list"],
    )
    def test_it_adds_the_env_line_and_one_entry_to_the_services_block(self, host, compose, entry):
        host.write_compose(compose)
        done = host.apply()
        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text().endswith(f"{VAR}={READ_ID}\n")
        assert entry in (host.stack / "docker-compose.yml").read_text().splitlines()
        assert f"{STARTUP}{READ_ID}" in done.stdout


class TestItStopsBeforeChangingAnything:
    def _assert_stopped(self, host, done, before, *fragments):
        assert done.returncode == 1, done.stdout
        for fragment in fragments:
            assert fragment in done.stderr
        assert host.snapshot() == before
        assert host.changing_calls() == []

    def test_when_the_change_is_not_merged_upstream(self, host, tmp_path):
        _git(tmp_path / "seed", "rm", "-q", rollout.FEATURE_FILE)
        _git(tmp_path / "seed", "commit", "-q", "-m", "synthetic: without the change")
        _git(tmp_path / "seed", "push", "-q", str(tmp_path / "origin.git"), "main")
        _git(host.src, "fetch", "-q")
        before = host.snapshot()
        self._assert_stopped(host, host.run(), before, "Merge the pull request first")

    def test_when_the_checkout_has_uncommitted_changes(self, host):
        (host.src / "Dockerfile").write_text("FROM scratch\n# local edit\n")
        before = host.snapshot()
        self._assert_stopped(host, host.run(), before, "uncommitted changes")

    def test_when_no_container_of_the_service_exists(self, host):
        before = host.snapshot()
        self._assert_stopped(host, host.run("--service", "nope"), before, "--service NAME")

    def test_when_the_ids_are_not_plain_ids(self, host):
        before = host.snapshot()
        done = host.run("--label-ids", "synthetic/relay-ok")
        self._assert_stopped(host, done, before, "--label-name")
        assert host.calls() == []

    def test_when_no_edit_makes_the_setting_reach_the_service(self, host):
        host.write_compose(ENV_FILE_COMPOSE.replace("    env_file: .env\n", ""))
        before = host.snapshot()
        self._assert_stopped(host, host.run(), before, "Could not find an edit")


class TestWhenAnApplyGoesWrong:
    def test_a_failed_build_puts_the_files_back_and_leaves_the_container_alone(self, host):
        code = host.plan_code()
        before_env = host.env_text()
        host.set_state(build_exit=1)
        done = host.run("--apply", "--plan", code)
        assert done.returncode == 1
        assert host.env_text() == before_env
        assert not any("up" in call for call in host.changing_calls())
        assert "put back" in done.stdout

    @pytest.mark.parametrize("signal_name", ["SIGINT", "SIGHUP", "SIGTERM"])
    def test_an_interrupt_during_the_build_puts_the_files_back(self, host, signal_name):
        """Ctrl-C, a dropped SSH session or a kill must not leave the setting
        in the env file for the next routine `up -d` to make live unchecked."""
        code = host.plan_code()
        before_env = host.env_text()
        host.set_state(build_interrupts=signal_name)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert host.env_text() == before_env
        assert "The edited files were put back" in done.stdout
        assert "Interrupted" in done.stderr
        assert "Traceback" not in done.stderr
        assert not any("up" in call for call in host.changing_calls())

    def test_a_failed_build_says_the_checkout_moved(self, host):
        code = host.plan_code()
        host.set_state(build_exit=1)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert f"stays at {host.upstream_head[:12]}" in done.stdout

    def test_a_failed_recreate_says_what_state_the_host_is_in(self, host):
        code = host.plan_code()
        host.set_state(up_exit=1)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "The files stay as this run left them" in done.stderr
        assert "docker compose ps" in done.stderr
        assert "NOT PROTECTED" in done.stderr

    def test_a_failed_recreate_during_an_undo_does_not_point_at_undo(self, host):
        assert host.apply().returncode == 0
        code = host.plan_code("--undo")
        host.set_state(up_exit=1)

        done = host.run("--undo", "--apply", "--plan", code)

        assert done.returncode == 1
        assert "docker compose ps" in done.stderr
        assert "`--undo` takes the setting out" not in done.stderr
        assert "may still be refusing" in done.stderr

    def test_a_proxy_that_does_not_list_the_labels_is_a_failure(self, host):
        code = host.plan_code()
        host.set_state(old_image=True)
        done = host.run("--apply", "--plan", code)
        assert done.returncode == 1
        assert "has not appeared" in done.stderr
        assert "NOT PROTECTED" in done.stderr
        assert "Done: " not in done.stdout

    def test_text_planted_in_the_log_does_not_turn_a_failed_apply_into_done(self, host):
        """The new container has the setting but an image that does not enforce
        it, and a caller with no key has put the startup line's text in the
        request log. The apply must not end in Done."""
        code = host.plan_code()
        forged = "Protected Gmail labels (cannot be added through the proxy): " + READ_ID
        host.set_state(
            old_image=True,
            planted_log=(
                "api-proxy-1  | 2031-01-01 00:00:01,000 - api_proxy.main - WARNING - "
                f"Unknown endpoint accessed: GET /x\x1c{forged}\x1c\n"
                f"api-proxy-1  | SomeError: 'x INFO - {forged}' is not valid\n"
            ),
        )

        done = host.run("--label-ids", READ_ID, "--apply", "--plan", code)

        assert done.returncode == 1
        assert "Done:" not in done.stdout
        assert "has not appeared" in done.stderr

    def test_a_failed_check_after_new_code_says_undo_keeps_that_code(self, host):
        """The apply also moved the checkout and rebuilt the image. `--undo`
        takes the setting out; it does not bring the old code back."""
        code = host.plan_code()
        host.set_state(old_image=True)
        done = host.run("--apply", "--plan", code)
        assert done.returncode == 1
        assert "keeps that code" in done.stderr
        assert host.upstream_head[:12] in done.stderr

    def test_a_startup_line_listing_other_ids_is_a_failure(self, host):
        code = host.plan_code()
        host.set_state(extra_ids=[OTHER_ID])
        done = host.run("--apply", "--plan", code)
        assert done.returncode == 1
        assert "lists different ids" in done.stderr

    def test_a_startup_error_about_the_setting_is_a_failure(self, host):
        code = host.plan_code()
        host.set_state(bad_entry=True)
        done = host.run("--apply", "--plan", code)
        assert done.returncode == 1
        assert "ERROR" in done.stderr

    def test_if_compose_does_not_pass_the_setting_on_after_all_the_files_go_back(self, host):
        code = host.plan_code()
        before_env = host.env_text()
        host.set_state(real_config_hides_var=True)
        done = host.run("--apply", "--plan", code)
        assert done.returncode == 1
        assert host.env_text() == before_env
        assert host.changing_calls() == []

    def test_a_container_that_is_not_running_is_a_failure(self, host):
        code = host.plan_code()
        host.set_state(crash=True)
        done = host.run("--apply", "--plan", code)
        assert done.returncode == 1
        assert "not running" in done.stderr


class TestUndo:
    def test_undo_takes_the_line_out_and_recreates_without_rebuilding(self, host):
        assert host.apply().returncode == 0
        host.calls_file.unlink()
        done = host.run("--undo")
        assert done.returncode == 0, done.stderr
        assert "NO LABEL IS PROTECTED after this" in done.stdout
        code = done.stdout.rsplit("--plan ", 1)[1].split()[0]
        done = host.run("--undo", "--apply", "--plan", code)
        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text() == f"NTFY_TOKEN={SECRET}\n"
        changing = host.changing_calls()
        assert len(changing) == 1 and changing[0][-5:] == [
            "up",
            "-d",
            "--no-deps",
            "--force-recreate",
            "api-proxy",
        ]
        # Undo asks Gmail nothing.
        assert host.exec_calls() == []

    def test_undo_with_nothing_set_does_nothing(self, host):
        before = host.snapshot()
        done = host.run("--undo")
        assert done.returncode == 0
        assert "Nothing to change" in done.stdout
        assert host.snapshot() == before
