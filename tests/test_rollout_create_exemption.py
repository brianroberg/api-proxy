"""The rollout script for the create-only exemption (scripts/rollout_create_exemption.py).

Two layers. The text helpers are tested directly. The script as a whole is run
as a subprocess against a throwaway compose project and git checkout, with a
stand-in `docker` first on PATH: it passes `docker compose config` through to
the real docker (which needs no daemon for that), so the question "does the
setting reach the service" is answered by compose itself, and it fakes and
records everything that would touch a container (ps, inspect, build, up, logs,
exec).

Everything here is synthetic: no real host, calendar or secret.
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "rollout_create_exemption.py"
_spec = importlib.util.spec_from_file_location("rollout_create_exemption", SCRIPT)
rollout = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rollout)

VAR = "APPROVAL_EXEMPT_CREATE_CALENDARS"
SECRET = "synthetic-token-900000"


# =============================================================================
# Text helpers
# =============================================================================


class TestCalendarsArgument:
    @pytest.mark.parametrize(
        "value",
        ["primary", "c_900000synthetic@group.calendar.google.com", "primary,owner@example.com"],
    )
    def test_plain_id_lists_pass(self, value):
        assert rollout.validate_calendars(value) == value

    @pytest.mark.parametrize(
        "value",
        ["", "primary, other@example.com", "primary;rm", "$(id)", "a b", "primary,", "x\ny@z.com"],
    )
    def test_anything_else_stops(self, value):
        with pytest.raises(rollout.Stop):
            rollout.validate_calendars(value)


class TestEnvFileText:
    def test_value_of_the_last_assignment(self):
        text = f"A=1\n{VAR}=old\nexport {VAR}='primary'\n"
        assert rollout.env_value(text, VAR) == "primary"
        assert rollout.env_value(text, "MISSING") is None

    def test_an_assignment_with_spaces_round_the_equals_sign_is_seen(self):
        """Compose accepts `NAME = value`, so the script must too, or it would
        append a second line that overrides the one already there."""
        text = f"A=1\n{VAR} = owner@example.com\nexport  {VAR}\t=\t'primary'\nB=2\n"
        assert rollout.env_value(f"A=1\n{VAR} = owner@example.com\n", VAR) == "owner@example.com"
        assert rollout.env_value(text, VAR) == "primary"
        assert VAR in rollout.env_keys(f"{VAR} = x\n")
        assert rollout.remove_env_lines(text, VAR) == "A=1\nB=2\n"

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

    def test_log_mount_must_cover_the_log_directory(self):
        logs = {"type": "bind", "source": "/srv/logs", "target": "/app/logs"}
        assert rollout.find_log_mount({"volumes": [logs]}) == logs
        assert rollout.find_log_mount({"volumes": [{**logs, "target": "/app"}]}) is not None
        assert rollout.find_log_mount({"volumes": [{**logs, "target": "/app/logs2"}]}) is None
        assert rollout.find_log_mount({"volumes": [{**logs, "target": "/app/credentials"}]}) is None
        assert rollout.find_log_mount({"volumes": [{**logs, "type": "tmpfs"}]}) is None
        assert rollout.find_log_mount({}) is None

    def test_a_replaced_command_must_still_name_the_create_log(self):
        assert rollout.log_location_problem({"command": None}) is None
        assert rollout.log_location_problem({"command": ["api-proxy", "--web-confirm"]})
        assert (
            rollout.log_location_problem(
                {"command": ["api-proxy", "--event-create-log", "/app/logs/event-creates.jsonl"]}
            )
            is None
        )
        assert (
            rollout.log_location_problem(
                {"command": ["api-proxy"], "environment": {"EVENT_CREATE_LOG": rollout.LOG_PATH}}
            )
            is None
        )

    def test_a_create_log_somewhere_else_is_not_vouched_for(self):
        """Every check and every line of output is about the image's path. A
        command that moves the log would be reported at the wrong place."""
        for config in (
            {"command": ["api-proxy", "--event-create-log", "/data/creates.jsonl"]},
            {"command": ["api-proxy", "--event-create-log=/data/creates.jsonl"]},
            {"command": "api-proxy --event-create-log /data/creates.jsonl"},
            {"command": ["api-proxy"], "environment": {"EVENT_CREATE_LOG": "/app/logs/x"}},
        ):
            problem = rollout.log_location_problem(config)
            assert problem and "only checks" in problem, config
        assert (
            rollout.log_location_problem(
                {"command": ["api-proxy", f"--event-create-log={rollout.LOG_PATH}"]}
            )
            is None
        )

    def test_an_anonymous_volume_does_not_keep_the_log(self):
        """A recreate gives the service a fresh anonymous volume."""
        anonymous = {"type": "volume", "target": "/app/logs"}
        named = {"type": "volume", "source": "proxy-logs", "target": "/app/logs"}
        assert rollout.find_log_mount({"volumes": [anonymous]}) is None
        assert rollout.find_log_mount({"volumes": [named]}) == named

    def test_the_startup_line_must_name_exactly_the_calendars(self):
        line = "INFO - Create-exempt calendars (… recorded in /app/logs/x.jsonl): a@example.com, primary\n"
        assert rollout.names_calendars(line, "primary,a@example.com")
        assert not rollout.names_calendars(line, "primary")
        assert not rollout.names_calendars(line, "primary,a@example.com,b@example.com")

    def test_an_id_the_proxy_could_never_match_is_refused(self):
        """A `#` in a request path starts a fragment, so the proxy never sees
        such an id whole: the rollout would check out and exempt nothing."""
        with pytest.raises(rollout.Stop):
            rollout.validate_calendars("team#x@example.com")
        with pytest.raises(rollout.Stop):
            rollout.validate_calendars("primary\n")

    def test_a_calendar_given_twice_is_one_calendar(self):
        """The proxy keeps a set, so its startup line names each calendar once."""
        assert (
            rollout.validate_calendars("primary,a@example.com,primary") == "primary,a@example.com"
        )
        line = "INFO - Create-exempt calendars (…): primary\n"
        assert rollout.names_calendars(line, "primary")

    def test_what_a_failed_check_tells_the_operator_depends_on_what_failed(self):
        off = ["the proxy says the exemption is off (see the ERROR line in its log)"]
        other = ["the startup line names different calendars: …: a@example.com, primary"]
        assert "wait for approval as before" in rollout.failure_advice("apply", off)
        assert "wait for approval as before" not in rollout.failure_advice("apply", other)
        assert "may be skipping approval" in rollout.failure_advice("apply", other)
        undo = rollout.failure_advice("undo", ["the container still has X=primary"])
        assert "wait for approval as before" not in undo
        assert "may still be skipping approval" in undo

    def test_calendar_ids_are_read_from_the_proxys_request_log(self):
        log = (
            "api-proxy-1  | 2031-03-01 12:00:00,000 - api_proxy.main - INFO - POST /calendar/v3/calendars/owner@example.com/events - 200 (key: synthetic-agent)\n"
            "api-proxy-1  | 2031-03-01 12:00:01,000 - api_proxy.main - INFO - POST /calendar/v3/calendars/owner@example.com/events - 403 (key: synthetic-agent)\n"
            "api-proxy-1  | 2031-03-01 12:00:02,000 - api_proxy.main - INFO - POST /calendar/v3/calendars/primary/events - 200\n"
            # Not creates: a read, an edit, an RSVP, a Gmail call.
            "x - INFO - GET /calendar/v3/calendars/reader@example.com/events - 200\n"
            "x - INFO - PUT /calendar/v3/calendars/editor@example.com/events/evt900001 - 200\n"
            "x - INFO - POST /calendar/v3/calendars/rsvp@example.com/events/evt900001/respond - 200\n"
            "x - INFO - POST /gmail/v1/users/me/drafts - 200\n"
        )
        # Only creates that went through (2xx) count: a refused request proves nothing.
        assert rollout.create_ids_in_log(log) == {"owner@example.com": 1, "primary": 1}
        assert rollout.create_ids_in_log("") == {}

    def test_text_a_caller_plants_in_the_request_log_is_not_read_as_an_id(self):
        """The proxy logs every request's path before authentication, so anyone
        who can reach it chooses what those lines say."""
        esc = "\x1b]52;c;c3ludGhldGlj\x07"
        log = (
            # No key: 401. A 2xx-looking tail inside the path. Terminal escapes in the id.
            "t - api_proxy.main - INFO - POST /calendar/v3/calendars/planted@example.com/events - 401\n"
            "t - api_proxy.main - INFO - GET /x/POST /calendar/v3/calendars/planted@example.com/events - 200 - 404\n"
            f"t - api_proxy.main - INFO - POST /calendar/v3/calendars/x{esc}@example.com/events - 200\n"
            "t - api_proxy.main - INFO - POST /calendar/v3/calendars/not-an-id/events - 200\n"
            "t - api_proxy.main - INFO - POST /calendar/v3/calendars/planted@example.com/events - 200 (key: k) - 401\n"
            "t - api_proxy.main - WARNING - POST /calendar/v3/calendars/planted@example.com/events - 200\n"
        )
        assert rollout.create_ids_in_log(log) == {}

    @pytest.mark.parametrize(
        "sep", ["\x0b", "\x0c", "\x1c", "\x1d", "\x1e", "\x85", "\u2028", "\u2029", "\r"]
    )
    def test_a_separator_character_in_a_path_does_not_start_a_new_log_line(self, sep):
        """A log record ends at a newline and nowhere else. Python's splitlines()
        also breaks at these characters, each of which a caller can put in a
        request path; the rest of the path would then read as a line of its own."""
        planted = (
            f"t - api_proxy.main - INFO - GET /x{sep}ERROR - the exemption is off - 404\n"
            f"t - api_proxy.main - INFO - GET /x{sep}INFO - POST /calendar/v3/calendars/planted@example.com/events - 200\n"
            f"t - api_proxy.main - INFO - GET /x{sep}INFO - {rollout.STARTUP_ACTIVE}): planted@example.com\n"
        )
        plan = {"mode": "undo", "value": ""}
        assert rollout.startup_problems(planted, plan) == ([], None)
        assert rollout.create_ids_in_log(planted) == {}

    def test_a_log_line_is_split_into_its_level_and_message(self):
        line = "api-proxy-1  | 2031-03-01 12:00:00,000 - api_proxy.main - INFO - GET /x - ERROR - y - 404"
        assert rollout.log_message(line) == ("INFO", "GET /x - ERROR - y - 404")
        assert rollout.log_message("ERROR - the exemption is off") == (
            "ERROR",
            "the exemption is off",
        )
        assert rollout.log_message("no level here") == (None, "no level here")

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

VAR = "APPROVAL_EXEMPT_CREATE_CALENDARS"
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
            # Compose disagreeing with the rehearsal: the real directory does not pass the variable on.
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
        if state.get("exemption_off"):
            state["logs"] = "ERROR - APPROVAL_EXEMPT_CREATE_CALENDARS is set (primary) but there is no usable event create log: the exemption is off, so ...\n"
        elif value:
            names = ", ".join(sorted(value.split(","))) + state.get("extra_calendar", "")
            state["logs"] = ("INFO - Create-exempt calendars (event creates bypass the queue, each recorded in "
                             "/app/logs/event-creates.jsonl): " + names + "\n")
        else:
            state["logs"] = "INFO - Starting API Proxy on 0.0.0.0:8000\n"
        save()
    elif verb == "ps":
        for c in state["containers"]:
            if c["Config"]["Labels"]["com.docker.compose.service"] == rest[-1]:
                print(c["Id"])
    elif verb == "logs":
        if state.get("logs_exit"):
            sys.stderr.write("synthetic: cannot read logs\n"); sys.exit(state["logs_exit"])
        sys.stdout.write(state.get("logs", "") + state.get("planted_log", ""))
    elif verb == "exec":
        sys.exit(state.get("log_file_exit", 0))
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

    def run(self, *args, calendars="primary"):
        if calendars and "--calendars" not in args:
            args = ("--calendars", calendars, *args)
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
        assert "DRY RUN: no file, setting or container was changed." in done.stdout
        return done.stdout.rsplit("--plan ", 1)[1].split()[0]

    def apply(self, *args):
        return self.run(*args, "--apply", "--plan", self.plan_code(*args))

    def calls(self):
        if not self.calls_file.exists():
            return []
        return [json.loads(line) for line in self.calls_file.read_text().splitlines()]

    def container_touching_calls(self):
        """Docker calls that build, start or enter a container."""
        verbs = {"build", "up", "exec", "run", "restart", "down", "rm", "stop", "pull"}
        return [call for call in self.calls() if call[:1] == ["compose"] and verbs & set(call)]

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
        assert host.snapshot() == before
        assert host.container_touching_calls() == []
        out = done.stdout
        assert f"Add this line at the end of {host.stack / '.env'}:" in out
        assert f"{VAR}=primary" in out
        assert "docker compose up -d --no-deps --force-recreate api-proxy" in out
        assert f"to {host.upstream_head[:12]}: 1 commit(s)" in out
        assert f"host directory {host.stack / 'logs'}" in out
        assert "DRY RUN: no file, setting or container was changed." in out
        assert "--apply --plan " in out

    def test_it_never_shows_a_value_from_the_env_file(self, host):
        done = host.run()
        assert SECRET not in done.stdout + done.stderr

    def test_it_leaves_no_temporary_directory_behind(self, host, tmp_path):
        scratch = tmp_path / "scratch"
        scratch.mkdir()
        host.env["TMPDIR"] = str(scratch)
        host.run()
        assert list(scratch.iterdir()) == []

    def test_the_plan_code_is_stable_and_follows_the_calendars(self, host):
        assert host.plan_code() == host.plan_code()
        assert host.plan_code() != host.plan_code("--calendars", "primary,owner@example.com")


class TestWhatTheDryRunSaysOfItself:
    """The dry run fetches from the checkout's remote, which moves its
    remote-tracking refs. It may not say it changes nothing."""

    def test_the_script_and_the_readme_do_not_claim_it_changes_nothing(self):
        readme = (Path(__file__).parent.parent / "README.md").read_text()
        assert "changes nothing" not in rollout.__doc__
        assert "without changing anything" not in rollout.__doc__
        assert "git fetch" in rollout.__doc__
        assert "changes nothing until given `--apply`" not in " ".join(readme.split())

    def test_a_stop_after_the_fetch_does_not_say_nothing_was_changed(self, host):
        done = host.run("--apply", "--plan", "000000000000")
        assert done.returncode == 1
        assert "Nothing was changed" not in done.stderr
        assert "No file, setting or container was changed" in done.stderr

    def test_what_git_says_when_it_refuses_the_checkout_is_shown(self, tmp_path):
        """Git refusing a checkout (owned by another user, say) is not the same
        as there being no checkout, and only git's message tells them apart."""
        with pytest.raises(rollout.Stop) as stopped:
            rollout.git_state(tmp_path)
        assert "Git said:" in str(stopped.value)
        assert "not a git repository" in str(stopped.value)


class TestTheCopiesItLeaves:
    def test_a_finished_apply_names_the_copies_and_says_they_stay(self, host):
        """Each copy holds whatever the env file held, secrets included, and
        nothing removes it. The operator has to be told it is there."""
        code = host.plan_code()

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 0, done.stderr
        (backup,) = host.stack.glob(".env.bak-issue28-*")
        assert f"Left in place: {backup}" in done.stdout
        assert "delete" in done.stdout
        assert SECRET not in done.stdout

    def test_the_dry_run_says_the_copies_stay(self, host):
        done = host.run()
        assert "and is left there" in done.stdout


class TestWhatComposeSaysIsNotRepeated:
    def test_a_compose_error_that_quotes_an_env_value_is_not_relayed(self, host):
        """Compose quotes the offending line of an env file in its error, and
        that line can be a secret. The script's output is pasted into reports."""
        (host.stack / ".env").write_text(f'NTFY_TOKEN="{SECRET}\n')

        done = host.run()

        assert done.returncode == 1
        assert SECRET not in done.stdout + done.stderr
        assert "failed (exit" in done.stderr
        assert "not repeated here" in done.stderr

    def test_a_failed_recreate_does_not_relay_what_compose_said(self, host):
        code = host.plan_code()
        host.set_state(up_exit=1)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "synthetic: up failed" not in done.stdout + done.stderr
        assert "not repeated here" in done.stderr


class TestWhatElseTheRecreateBringsIn:
    """`up` recreates the service from the files as they are, not only with
    this script's one line. The operator's yes has to cover that too."""

    def test_a_setting_waiting_in_the_files_is_named_in_the_dry_run(self, host):
        (host.stack / ".env").write_text("NTFY_TOKEN=synthetic-rotated-900001\n")

        done = host.run()

        assert done.returncode == 0, done.stderr
        assert "differ between the files and the running container: NTFY_TOKEN" in done.stdout
        # The name, never either value.
        assert "synthetic-rotated-900001" not in done.stdout
        assert SECRET not in done.stdout

    def test_with_nothing_waiting_it_says_so(self, host):
        done = host.run()
        assert "differ between the files and the running container" not in done.stdout
        assert "as they are on disk at that moment" in done.stdout

    @pytest.mark.parametrize("change", ["env", "compose"])
    def test_a_change_to_the_service_after_the_dry_run_refuses_the_apply(self, host, change):
        code = host.plan_code()
        if change == "env":
            with open(host.stack / ".env", "a") as handle:
                handle.write("NEW_SETTING=1\n")
        else:
            host.write_compose(
                ENV_FILE_COMPOSE.replace(
                    "    env_file: .env\n", "    env_file: .env\n    privileged: true\n"
                )
            )
        before = host.snapshot()

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "something changed since the dry run" in done.stderr
        assert host.snapshot() == before
        assert host.container_touching_calls() == []


class TestChoosingTheCalendars:
    """Matching is exact, and 'primary' and the account's address are different
    ids: the setting has to name the id callers really send."""

    REQUESTS = (
        "INFO - POST /calendar/v3/calendars/owner@example.com/events - 200 (key: synthetic-agent)\n"
        "INFO - POST /calendar/v3/calendars/owner@example.com/events - 200 (key: synthetic-agent)\n"
    )

    def test_without_calendars_it_shows_the_ids_in_use_and_stops(self, host):
        host.set_state(logs=self.REQUESTS)
        before = host.snapshot()

        done = host.run(calendars=None)

        assert done.returncode == 1
        assert "owner@example.com (2)" in done.stdout
        assert "--calendars" in done.stderr
        assert host.snapshot() == before
        assert host.container_touching_calls() == []

    def test_a_calendar_no_recent_create_used_is_pointed_out(self, host):
        host.set_state(logs=self.REQUESTS)

        done = host.run()  # --calendars primary

        assert done.returncode == 0, done.stderr
        assert "owner@example.com (2)" in done.stdout
        assert "WARNING" in done.stdout and "primary" in done.stdout
        assert "would still wait for approval" in done.stdout

    def test_a_calendar_that_is_in_use_draws_no_warning(self, host):
        host.set_state(logs=self.REQUESTS)

        done = host.run(calendars="owner@example.com")

        assert done.returncode == 0, done.stderr
        assert "WARNING" not in done.stdout
        assert "--calendars owner@example.com --apply --plan " in done.stdout

    def test_a_log_that_cannot_be_read_is_not_reported_as_no_creates(self, host):
        host.set_state(logs_exit=1)
        done = host.run()
        assert done.returncode == 0, done.stderr
        assert "Could not read the container's log" in done.stdout
        assert "No event creates" not in done.stdout

    def test_an_empty_log_says_so_without_warning(self, host):
        done = host.run()
        assert done.returncode == 0, done.stderr
        assert "No event creates in the current container's log" in done.stdout
        assert "WARNING" not in done.stdout

    def test_undo_needs_no_calendars(self, host):
        done = host.run("--undo", calendars=None)
        assert done.returncode == 0, done.stderr


class TestFilesItCannotReadOrWrite:
    def test_an_unreadable_env_file_stops_the_dry_run_plainly(self, host):
        (host.stack / ".env").chmod(0o000)
        try:
            done = host.run()
        finally:
            (host.stack / ".env").chmod(0o600)

        assert done.returncode == 1
        assert "STOPPED:" in done.stderr
        assert "Traceback" not in done.stderr
        assert "sudo" in done.stderr
        assert host.container_touching_calls() == []

    def test_a_compose_file_it_cannot_write_leaves_the_env_file_as_it_was(self, host):
        host.write_compose(MAPPING_COMPOSE)
        code = host.plan_code()
        env_before = host.env_text()
        compose = host.stack / "docker-compose.yml"
        compose.chmod(0o400)
        try:
            done = host.run("--apply", "--plan", code)
        finally:
            compose.chmod(0o644)

        assert done.returncode == 1
        assert "STOPPED:" in done.stderr
        assert "Traceback" not in done.stderr
        assert host.env_text() == env_before
        assert compose.read_text() == MAPPING_COMPOSE
        assert host.container_touching_calls() == []


class TestApply:
    def test_it_adds_the_line_updates_the_checkout_and_recreates_only_the_service(self, host):
        done = host.apply()

        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text() == f"NTFY_TOKEN={SECRET}\n{VAR}=primary\n"
        assert (host.stack / ".env").stat().st_mode & 0o777 == 0o600
        backups = list(host.stack.glob(".env.bak-issue28-*"))
        assert len(backups) == 1 and backups[0].read_text() == f"NTFY_TOKEN={SECRET}\n"
        assert re.fullmatch(r"\.env\.bak-issue28-\d{8}T\d{6}Z", backups[0].name)
        assert backups[0].stat().st_mode & 0o777 == 0o600
        # The startup line is looked for in the log since just before the recreate.
        (logs_call,) = [call for call in host.calls() if "logs" in call and "--since" in call]
        since = logs_call[logs_call.index("--since") + 1]
        assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", since)
        assert _git(host.src, "rev-parse", "HEAD") == host.upstream_head
        touching = [call[call.index("-f") + 2 :] for call in host.container_touching_calls()]
        assert touching == [
            ["build", "api-proxy"],
            ["up", "-d", "--no-deps", "--force-recreate", "api-proxy"],
            ["exec", "-T", "api-proxy", "test", "-f", "/app/logs/event-creates.jsonl"],
        ]
        assert "Create-exempt calendars (event creates bypass the queue" in done.stdout
        assert "Done: the create-only exemption is live." in done.stdout
        assert SECRET not in done.stdout + done.stderr

    def test_every_compose_call_names_the_project_and_its_file(self, host):
        host.apply()
        compose_calls = [call for call in host.calls() if call[:1] == ["compose"]]
        assert compose_calls
        for call in compose_calls:
            assert call[1:3] == ["-p", "stack"]
            assert call[3] == "--project-directory"
            assert "-f" in call

    def test_without_the_plan_code_nothing_happens(self, host):
        before = host.snapshot()

        done = host.run("--apply")

        assert done.returncode == 1
        assert "No file, setting or container was changed" in done.stderr
        assert host.snapshot() == before
        assert host.container_touching_calls() == []

    def test_a_plan_that_changed_since_the_dry_run_is_refused(self, host):
        code = host.plan_code()
        (host.stack / ".env").write_text(f"NTFY_TOKEN={SECRET}\n{VAR}=primary\n")
        before = host.snapshot()

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert host.snapshot() == before
        assert host.container_touching_calls() == []

    def test_a_second_run_finds_nothing_to_do(self, host):
        host.apply()
        before = host.snapshot()
        calls_before = len(host.container_touching_calls())

        done = host.run()

        assert done.returncode == 0
        assert "Nothing to change: the setting is already in place." in done.stdout
        assert "Create-exempt calendars" in done.stdout
        assert host.snapshot() == before
        assert len(host.container_touching_calls()) == calls_before

    def test_other_calendars_can_be_named(self, host):
        done = host.apply("--calendars", "primary,owner@example.com")
        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text().endswith(f"{VAR}=primary,owner@example.com\n")


class TestWhenServicesShareOneEnvFile:
    def test_the_plan_names_the_other_service_that_will_see_the_setting(self, host):
        host.write_compose(
            ENV_FILE_COMPOSE.replace(
                "    image: busybox\n", "    image: busybox\n    env_file: .env\n"
            )
        )

        dry = host.run()
        assert dry.returncode == 0, dry.stderr
        assert "also read by: other" in dry.stdout

        done = host.apply()
        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text() == f"NTFY_TOKEN={SECRET}\n{VAR}=primary\n"
        touching = [call[call.index("-f") + 2 :] for call in host.container_touching_calls()]
        assert ["up", "-d", "--no-deps", "--force-recreate", "api-proxy"] in touching
        assert not any("other" in call for call in touching)


class TestWhenTheComposeFileListsVariablesOneByOne:
    @pytest.mark.parametrize(
        ("compose", "entry"),
        [
            pytest.param(MAPPING_COMPOSE, f"{VAR}: ${{{VAR}:-}}", id="mapping"),
            pytest.param(LIST_COMPOSE, f"- {VAR}=${{{VAR}:-}}", id="list"),
        ],
    )
    def test_it_adds_the_env_line_and_one_entry_to_the_services_block(self, host, compose, entry):
        host.write_compose(compose)

        dry = host.run()
        assert dry.returncode == 0, dry.stderr
        assert f"Add this line at the end of {host.stack / '.env'}:" in dry.stdout
        assert f"of {host.stack / 'docker-compose.yml'} (in the api-proxy service" in dry.stdout
        assert entry in dry.stdout
        assert (host.stack / "docker-compose.yml").read_text() == compose

        done = host.apply()

        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text() == f"NTFY_TOKEN={SECRET}\n{VAR}=primary\n"
        new_compose = (host.stack / "docker-compose.yml").read_text()
        added = [line for line in new_compose.split("\n") if line not in compose.split("\n")]
        assert [line.strip() for line in added] == [entry]
        assert len(list(host.stack.glob("docker-compose.yml.bak-issue28-*"))) == 1
        state = json.loads(host.state_file.read_text())
        assert f"{VAR}=primary" in state["containers"][0]["Config"]["Env"]


class TestItStopsBeforeChangingAnything:
    def _assert_stopped(self, host, done, before, *fragments):
        assert done.returncode == 1, done.stdout
        assert "STOPPED:" in done.stderr
        for fragment in fragments:
            assert fragment in done.stderr
        assert host.snapshot() == before
        assert host.container_touching_calls() == []

    def test_when_the_log_directory_is_not_mounted(self, host):
        host.write_compose(ENV_FILE_COMPOSE.replace("./logs:/app/logs", "./creds:/app/credentials"))
        before = host.snapshot()
        self._assert_stopped(
            host, host.run(), before, "No host directory or named volume is mounted at /app/logs"
        )

    def test_when_the_compose_command_drops_the_create_log(self, host):
        host.write_compose(
            ENV_FILE_COMPOSE.replace(
                "    env_file: .env\n",
                '    env_file: .env\n    command: ["uv", "run", "api-proxy", "--web-confirm"]\n',
            )
        )
        before = host.snapshot()
        self._assert_stopped(host, host.run(), before, "replaces the image's command")

    def test_when_the_change_is_not_merged_upstream(self, host, tmp_path):
        # Point the checkout's upstream back at the commit before the change.
        _git(tmp_path / "origin.git", "update-ref", "refs/heads/main", "HEAD~1")
        before = host.snapshot()
        self._assert_stopped(host, host.run(), before, "Merge the pull request first")

    def test_when_the_checkout_has_uncommitted_changes(self, host):
        (host.src / "Dockerfile").write_text("FROM scratch\n# local edit\n")
        before = host.snapshot()
        self._assert_stopped(host, host.run(), before, "uncommitted changes", "Dockerfile")

    def test_when_the_setting_is_already_there_with_another_value(self, host):
        (host.stack / ".env").write_text(f"NTFY_TOKEN={SECRET}\n{VAR}=owner@example.com\n")
        before = host.snapshot()
        self._assert_stopped(host, host.run(), before, "already sets", "does not overwrite")

    def test_when_no_container_of_the_service_exists(self, host):
        before = host.snapshot()
        done = host.run("--service", "proxy")
        self._assert_stopped(host, done, before, "No container", "api-proxy, other")

    def test_when_the_calendar_list_is_not_plain_ids(self, host):
        before = host.snapshot()
        self._assert_stopped(host, host.run("--calendars", "primary; echo x"), before)
        assert host.calls() == []

    def test_when_no_edit_makes_the_setting_reach_the_service(self, host):
        # No env_file and no environment block: nothing this script knows how to edit.
        host.write_compose(ENV_FILE_COMPOSE.replace("    env_file: .env\n", ""))
        before = host.snapshot()
        self._assert_stopped(host, host.run(), before, "Could not find an edit")


class TestWhenAnApplyGoesWrong:
    def test_a_failed_build_puts_the_files_back_and_leaves_the_container_alone(self, host):
        code = host.plan_code()
        env_before = host.env_text()
        host.set_state(build_exit=1)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert host.env_text() == env_before
        assert "The running container was not touched." in done.stdout
        assert not any("up" in call for call in host.container_touching_calls())

    @pytest.mark.parametrize("signal_name", ["SIGINT", "SIGHUP", "SIGTERM"])
    def test_an_interrupt_during_the_build_puts_the_files_back(self, host, signal_name):
        """Ctrl-C, a dropped SSH session or a kill must not leave the setting in
        the env file for the next routine `up -d` to make live unchecked."""
        code = host.plan_code()
        before_env = host.env_text()
        host.set_state(build_interrupts=signal_name)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert host.env_text() == before_env
        assert "The edited files were put back" in done.stdout
        assert "Interrupted" in done.stderr
        assert "Traceback" not in done.stderr
        assert not any("up" in call for call in host.container_touching_calls())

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
        assert "The files stay edited" in done.stderr
        assert "--undo" in done.stderr
        assert "docker compose ps" in done.stderr

    def test_a_container_that_reports_the_exemption_off_is_a_failure(self, host):
        code = host.plan_code()
        host.set_state(exemption_off=True)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "did not check out" in done.stderr
        assert "the exemption is off" in done.stderr
        assert "wait for approval as before" in done.stderr
        assert "Done:" not in done.stdout

    def test_text_a_caller_planted_in_the_request_log_does_not_fail_the_check(self, host):
        """A request for a path containing the error's words is logged at INFO
        by the proxy; it is not the proxy saying the exemption is off."""
        code = host.plan_code()
        host.set_state(
            planted_log="t - api_proxy.main - INFO - GET /calendar/v3/the exemption is off - 403\n"
            "t - api_proxy.main - INFO - GET /Create-exempt calendars (event creates bypass the queue): x@example.com - 403\n"
        )

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 0, done.stdout + done.stderr
        assert "Done:" in done.stdout

    def test_a_startup_line_naming_other_calendars_is_a_failure(self, host):
        code = host.plan_code()
        host.set_state(extra_calendar=", owner@example.com")

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "the startup line names different calendars" in done.stderr
        assert "wait for approval as before" not in done.stderr

    def test_a_rerun_after_a_failed_check_does_not_say_it_is_applied(self, host):
        code = host.plan_code()
        host.set_state(extra_calendar=", owner@example.com")
        assert host.run("--apply", "--plan", code).returncode == 1

        again = host.run()

        assert again.returncode == 1
        assert "already applied" not in again.stdout
        assert "names different calendars" in again.stderr

    def test_if_compose_does_not_pass_the_setting_on_after_all_the_files_go_back(self, host):
        """The rehearsal said the edit works; the check after the real edit is
        what counts, and it comes before anything is built or restarted."""
        code = host.plan_code()
        env_before = host.env_text()
        head_before = _git(host.src, "rev-parse", "HEAD")
        host.set_state(real_config_hides_var=True)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "After the edit `docker compose config` shows" in done.stderr
        assert host.env_text() == env_before
        assert _git(host.src, "rev-parse", "HEAD") == head_before
        assert host.container_touching_calls() == []

    def test_a_missing_create_log_file_is_a_failure(self, host):
        code = host.plan_code()
        host.set_state(log_file_exit=1)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "does not exist in the container" in done.stderr

    def test_a_container_that_is_not_running_is_a_failure(self, host):
        code = host.plan_code()
        host.set_state(crash=True)

        done = host.run("--apply", "--plan", code)

        assert done.returncode == 1
        assert "the container is not running" in done.stderr


class TestUndo:
    def test_undo_takes_the_line_out_and_recreates_without_rebuilding(self, host):
        assert host.apply().returncode == 0
        host.calls_file.unlink()

        dry = host.run("--undo")
        assert dry.returncode == 0, dry.stderr
        assert f"Remove the {VAR}= line from {host.stack / '.env'}" in dry.stdout
        assert host.container_touching_calls() == []
        assert VAR in host.env_text()

        done = host.apply("--undo")

        assert done.returncode == 0, done.stdout + done.stderr
        assert host.env_text() == f"NTFY_TOKEN={SECRET}\n"
        touching = [call[call.index("-f") + 2 :] for call in host.container_touching_calls()]
        assert touching == [["up", "-d", "--no-deps", "--force-recreate", "api-proxy"]]
        assert "every create waits for approval again" in done.stdout
        state = json.loads(host.state_file.read_text())
        assert not any(pair.startswith(VAR) for pair in state["containers"][0]["Config"]["Env"])

    def test_undo_with_nothing_set_does_nothing(self, host):
        before = host.snapshot()
        done = host.run("--undo")
        assert done.returncode == 0
        assert "Nothing to change: the setting is already out." in done.stdout
        assert host.snapshot() == before
        assert host.container_touching_calls() == []
