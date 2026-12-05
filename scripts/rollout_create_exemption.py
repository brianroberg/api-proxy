#!/usr/bin/env python3
"""Roll out the create-only approval exemption (issue #28) on the Docker host.

Run it on the host where the api-proxy container runs, from anywhere:

    python3 scripts/rollout_create_exemption.py                  # shows the calendar ids in use
    python3 scripts/rollout_create_exemption.py --calendars ID   # dry run: edits no file, touches no container
    python3 scripts/rollout_create_exemption.py --calendars ID --apply --plan <code from the dry run>
    python3 scripts/rollout_create_exemption.py --undo           # dry run of the way back

What an apply does, in this order. It stops at the first thing that is off;
before the recreate it puts the edited files back, and after it says where
things stand:

  1. adds one line, APPROVAL_EXEMPT_CREATE_CALENDARS=<calendars>, to the env
     file the api-proxy service reads (and, only if the compose file lists the
     service's variables one by one, one entry to that list);
  2. checks with `docker compose config` that the setting reaches the service,
     and puts the files back if it does not;
  3. fast-forwards the checkout the image is built from to its upstream;
  4. rebuilds the api-proxy image and recreates that one service
     (`docker compose up -d --no-deps --force-recreate <service>`, which names
     that service and no other);
  5. checks the new container: running, the setting in its environment, the
     create log file present, and the proxy's own startup line naming the
     calendars.

The dry run works all of that out and prints it, ending with a plan code. It
edits no file and touches no container. It does run `git fetch` in the
checkout the image is built from, to see how far behind it is, which updates
that checkout's record of its remote and no working file. An apply recomputes
the plan and refuses to run if its code differs from the one given: the code
covers the edits, the commits, and the service's resolved configuration.

The script's own output names files, keys and the one line it adds, not the
contents of an env file or the values in the compose configuration, and it
does not repeat what compose prints when a compose command fails. To test
whether the setting would reach the service it builds a throwaway directory
(mode 0700, removed afterwards) holding links to the compose directory's
entries and edited copies of only the files it would change.

Needs Python 3.8+, git, and docker with the compose plugin. No third-party
packages.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone  # not datetime.UTC: this runs on Python 3.8+
from pathlib import Path

VAR = "APPROVAL_EXEMPT_CREATE_CALENDARS"
LOG_FLAG = "--event-create-log"
LOG_ENV = "EVENT_CREATE_LOG"
LOG_PATH = "/app/logs/event-creates.jsonl"
FEATURE_FILE = "src/api_proxy/calendar/create_log.py"
STARTUP_ACTIVE = "Create-exempt calendars (event creates bypass the queue"
STARTUP_OFF = "the exemption is off"
# Other settings of this service: an env file that already holds one of them
# is tried first.
SIBLING_VARS = ("APPROVAL_EXEMPT_CALENDARS", "APPROVAL_PASSWORD_HASH", "NTFY_TOKEN")

# One calendar id, as the proxy accepts them (calendar/handlers.py), minus '%'.
# No `#`: the rollout does not take ids containing one.
_CALENDAR_ID = r"(?:primary|[a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})"
_CALENDARS = re.compile(rf"^{_CALENDAR_ID}(?:,{_CALENDAR_ID})*\Z")


class Stop(Exception):
    """A reason not to go on. The message is for the operator."""


# =============================================================================
# Pure helpers
# =============================================================================


def validate_calendars(value: str) -> str:
    """The calendar list as it will be written, or Stop."""
    if not _CALENDARS.match(value):
        raise Stop(
            f"--calendars {value!r} is not a comma-separated list of calendar ids "
            "(no spaces; 'primary' or ids of the form name@host)."
        )
    # Each id once, in the order given: the proxy keeps a set.
    return ",".join(dict.fromkeys(value.split(",")))


def _assignment(line: str):
    """(name, raw value) if the line assigns a variable, as compose reads env files; else None."""
    match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$", line.rstrip("\r\n"))
    return (match.group(1), match.group(2)) if match else None


def env_value(text: str, name: str):
    """The value an env file gives `name` (its last assignment), or None."""
    found = None
    for line in text.splitlines():
        assigned = _assignment(line)
        if assigned and assigned[0] == name:
            found = assigned[1].strip()
            if len(found) >= 2 and found[0] == found[-1] and found[0] in "\"'":
                found = found[1:-1]
    return found


def env_keys(text: str) -> set:
    return {assigned[0] for assigned in map(_assignment, text.splitlines()) if assigned}


def add_env_line(text: str, name: str, value: str) -> str:
    """`text` with `name=value` appended as its own last line."""
    if text and not text.endswith("\n"):
        text += "\n"
    return f"{text}{name}={value}\n"


def remove_env_lines(text: str, name: str) -> str:
    """`text` without any line assigning `name`."""
    kept = []
    for line in text.splitlines(keepends=True):
        assigned = _assignment(line)
        if not (assigned and assigned[0] == name):
            kept.append(line)
    return "".join(kept)


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _skippable(line: str) -> bool:
    return not line.strip() or line.lstrip().startswith("#")


def _key(line: str):
    """The mapping key a line opens (`name:` with nothing after it), else None."""
    match = re.match(r"\s*([\"']?)([A-Za-z0-9._-]+)\1:\s*(#.*)?$", line)
    return match.group(2) if match else None


def insert_environment_entry(text: str, service: str, name: str):
    """
    Add `name` to a compose service's `environment:` block, in the block's own
    style, taking its value from the compose `.env` file.

    Returns (new_text, line_number, line) for the inserted line, (text, None,
    None) if the block already has the key, or None when the file is not laid
    out in a way this function is sure about (tabs, a flow-style block, mixed
    entry styles, no block at all). The caller checks the result against
    `docker compose config` before using it, so None only ever means "stop".
    """
    if "\t" in text:
        return None
    lines = text.split("\n")
    total = len(lines)

    try:
        services_at = next(
            i for i, line in enumerate(lines) if _key(line) == "services" and _indent(line) == 0
        )
    except StopIteration:
        return None

    service_at = service_indent = None
    for i in range(services_at + 1, total):
        if _skippable(lines[i]):
            continue
        indent = _indent(lines[i])
        if indent == 0:
            break
        if service_indent is None:
            service_indent = indent
        if indent == service_indent and _key(lines[i]) == service:
            service_at = i
            break
    if service_at is None:
        return None

    env_at = key_indent = None
    for i in range(service_at + 1, total):
        if _skippable(lines[i]):
            continue
        indent = _indent(lines[i])
        if indent <= service_indent:
            break
        if key_indent is None:
            key_indent = indent
        if indent == key_indent and _key(lines[i]) == "environment":
            env_at = i
            break
    if env_at is None:
        return None

    entries = []
    for i in range(env_at + 1, total):
        if _skippable(lines[i]):
            continue
        indent = _indent(lines[i])
        is_item = lines[i].lstrip().startswith("- ")
        if indent < key_indent or (indent == key_indent and not is_item):
            break
        entries.append(i)
    if not entries:
        return None

    entry_indent = _indent(lines[entries[0]])
    list_style = lines[entries[0]].lstrip().startswith("- ")
    present = False
    for i in entries:
        body = lines[i].lstrip()
        if _indent(lines[i]) != entry_indent or body.startswith("- ") != list_style:
            return None
        if list_style:
            body = body[2:].strip().strip("\"'")
            entry_key = re.split(r"[=:]", body, maxsplit=1)[0].strip()
        else:
            match = re.match(r"([\"']?)([A-Za-z_][A-Za-z0-9_]*)\1\s*:", body)
            if not match:
                return None
            entry_key = match.group(2)
        present = present or entry_key == name
    if present:
        return text, None, None

    reference = "${" + name + ":-}"
    new_line = " " * entry_indent + (
        f"- {name}={reference}" if list_style else f"{name}: {reference}"
    )
    at = entries[-1] + 1
    lines.insert(at, new_line)
    return "\n".join(lines), at + 1, new_line


def flatten(value, prefix: str = "") -> dict:
    """A nested JSON value as {dotted.path: leaf}."""
    flat = {}
    if isinstance(value, dict):
        for key, item in value.items():
            flat.update(flatten(item, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            flat.update(flatten(item, f"{prefix}[{index}]"))
    else:
        flat[prefix] = value
    return flat


def changed_paths(before, after) -> list:
    """The dotted paths at which two resolved configurations differ."""
    one, two = flatten(before), flatten(after)
    return sorted(path for path in set(one) | set(two) if one.get(path, ...) != two.get(path, ...))


def env_path_in_config(service: str) -> str:
    return f"services.{service}.environment.{VAR}"


def others_seeing(paths: list, service: str):
    """
    Judge the places a proposed edit changes the resolved configuration.

    Acceptable: the variable appears in `service`'s environment, and nowhere
    else except as the same variable in other services' environments (an env
    file several services read). Returns those other services' names, or None
    when the change is not acceptable.
    """
    pattern = re.compile(r"services\.([^.\[\]]+)\.environment\." + re.escape(VAR))
    names = []
    for path in paths:
        match = pattern.fullmatch(path)
        if not match:
            return None
        names.append(match.group(1))
    if service not in names:
        return None
    return sorted(name for name in names if name != service)


def find_log_mount(service_config: dict, log_path: str = LOG_PATH):
    """The volume entry whose target holds the create log, or None."""
    log_dir = os.path.dirname(log_path)
    best = None
    for volume in service_config.get("volumes") or []:
        target = (volume.get("target") or "").rstrip("/")
        if not target or volume.get("type") not in ("bind", "volume"):
            continue
        if not volume.get("source"):
            # An anonymous volume: a recreate gives the service a fresh one.
            continue
        if log_dir == target or log_dir.startswith(target + "/"):
            if best is None or len(target) > len(best["target"].rstrip("/")):
                best = volume
    return best


def log_location_problem(service_config: dict):
    """Why the image's default create-log path would not be in effect, or None."""
    command = service_config.get("command")
    environment = service_config.get("environment") or {}
    if command is None:
        return None
    words = [str(w) for w in (command if isinstance(command, list) else str(command).split())]
    named = None
    for at, word in enumerate(words):
        if word == LOG_FLAG and at + 1 < len(words):
            named = words[at + 1]
        elif word.startswith(LOG_FLAG + "="):
            named = word.split("=", 1)[1]
    if named is None:
        # The flag wins over the variable when both are given.
        named = environment.get(LOG_ENV) or None
    if named == LOG_PATH:
        return None
    if named is not None:
        return (
            f"the compose file's command puts the create log at {named}, not at the image's "
            f"{LOG_PATH}. This script only checks the image's location (that it is on a "
            "mount, and that the file appears there), so it cannot vouch for that one. "
            f"Use {LOG_PATH}, or roll this out by hand."
        )
    return (
        f"the compose file replaces the image's command, and its command has no {LOG_FLAG}, "
        f"so the proxy would start with no create log and the exemption would stay off. "
        f"Add `{LOG_FLAG} {LOG_PATH}` to that command (or set {LOG_ENV}) and run this again."
    )


_LOG_LEVEL = re.compile(r"\b(DEBUG|INFO|WARNING|ERROR|CRITICAL) - (.*)$")
_CREATE_REQUEST = re.compile(
    rf"^POST /calendar/v3/calendars/({_CALENDAR_ID})/events - 2\d\d(?: \(key: [^()]*\))?$"
)


def log_lines(log_text: str) -> list:
    """
    The log's records: split at newlines and nowhere else.

    Not `splitlines()`, which also breaks at form feeds, file separators,
    U+0085, U+2028 and others. A caller can put any of those in a request
    path, and what followed it would then stand as a line of its own.
    """
    return log_text.split("\n")


def log_message(line: str):
    """
    (level, message) of one line of the proxy's log, or (None, line).

    The proxy's lines read `<time> - <logger> - <LEVEL> - <message>`. The level
    is the first one on the line: what follows it is the message, and in a
    request-log line the message holds the request's path, which is whatever
    the caller sent. Reading the level first is what keeps text planted in a
    path from passing for the proxy's own words.
    """
    match = _LOG_LEVEL.search(line)
    if not match:
        return None, line
    return match.group(1), match.group(2).rstrip()


def create_ids_in_log(log_text: str) -> dict:
    """
    {calendar id: count} for the event creates that went through, from the
    proxy's request log (`POST /calendar/v3/calendars/<id>/events - 2xx`).
    These are ids callers really send, which is what the setting has to name:
    matching is exact, and `primary` and an account's address are different
    ids for the same calendar.

    The proxy logs every request before it checks the caller's key, so only a
    whole message of exactly that form, with a well-formed id and a 2xx
    status, is counted. A keyed caller can still put ids on this list by
    creating events; it shows what was sent, not what should be exempt.
    """
    counts = {}
    for line in log_lines(log_text):
        level, message = log_message(line)
        match = _CREATE_REQUEST.match(message) if level == "INFO" else None
        if match:
            counts[match.group(1)] = counts.get(match.group(1), 0) + 1
    return counts


def describe_ids_in_use(counts: dict, chosen: list) -> str:
    """What the dry run says about the ids callers use and the ids chosen."""
    if not counts:
        return (
            "No event creates in the current container's log, so this cannot show which "
            "calendar ids callers send. The setting must name the id exactly as they send it."
        )
    seen = ", ".join(f"{name} ({count})" for name, count in sorted(counts.items()))
    lines = [f"Calendar ids in the event creates in the current container's log: {seen}"]
    unused = [name for name in chosen if name not in counts]
    if unused:
        lines.append(
            f"WARNING: no create in that log used {', '.join(unused)}. Matching is exact "
            "('primary' and the account's address are different ids), so creates sent under "
            "another id would still wait for approval."
        )
    return "\n".join(lines)


def names_calendars(startup_line: str, value: str) -> bool:
    """Whether the proxy's startup line names exactly these calendars."""
    listed = startup_line.rstrip().rsplit(": ", 1)[-1]
    return {part.strip() for part in listed.split(",")} == set(value.split(","))


def startup_problems(log_text: str, plan: dict):
    """
    (problems, the startup line) from the proxy's log since it last started.

    For an apply the proxy must have said, at INFO, that these calendars are
    create-exempt, and must not have said, at ERROR, that the exemption is
    off. For an undo it must have said neither.
    """
    undo = plan["mode"] == "undo"
    messages = [log_message(line) for line in log_lines(log_text)]
    active = [m for level, m in messages if level == "INFO" and m.startswith(STARTUP_ACTIVE)]
    problems = []
    if any(level == "ERROR" and STARTUP_OFF in m for level, m in messages):
        problems.append("the proxy says the exemption is off (see the ERROR line in its log)")
    if undo and active:
        problems.append("the proxy still reports create-exempt calendars at startup")
    if not undo:
        if not active:
            problems.append(
                "the proxy's startup line naming the create-exempt calendars has not appeared"
            )
        elif not names_calendars(active[-1], plan["value"]):
            problems.append("the startup line names different calendars: " + active[-1].strip())
    return problems, (active[-1].strip() if active else None)


def failure_advice(mode: str, problems: list) -> str:
    """What to tell the operator after a recreate that did not check out."""
    if mode == "undo":
        return (
            "The setting was taken out of the files, but the running proxy may still be "
            "skipping approval for event creates. Look at the service's log and its "
            "environment before relying on it."
        )
    if any("the exemption is off" in problem for problem in problems):
        return (
            "The proxy says the exemption is off, so event creates wait for approval as before. "
            "The files stay edited; `--undo` takes the setting out again."
        )
    return (
        "Do not assume either way: the proxy may be skipping approval for event creates on "
        "the calendars its own startup line names, or on none. The files stay edited; "
        "`--undo` takes the setting out again."
    )


def plan_code(plan: dict) -> str:
    """A short code that changes whenever the plan does."""
    canonical = json.dumps(plan, sort_keys=True).encode()
    return hashlib.sha256(canonical).hexdigest()[:12]


# =============================================================================
# Talking to git and docker
# =============================================================================


# Compose quotes the offending line of an env file in its errors, and such a
# line can hold a secret; this script's output gets pasted into reports.
COMPOSE_SAID = (
    "What compose said is not repeated here, because it can quote a line of an env file. "
    "To read it, run the same compose command in the compose directory yourself."
)


def is_compose(args) -> bool:
    return [str(a) for a in args[:2]] == ["docker", "compose"]


def run(args, cwd=None, check=True):
    """Run a command without a shell. Returns (exit status, stdout, stderr)."""
    try:
        done = subprocess.run(
            [str(a) for a in args], cwd=cwd, capture_output=True, text=True, check=False
        )
    except FileNotFoundError as e:
        raise Stop(f"`{args[0]}` is not installed or not on PATH.") from e
    if check and done.returncode != 0:
        shown = " ".join(str(a) for a in args)
        hint = ""
        if "permission denied" in done.stderr.lower():
            hint = (
                "\nIf the compose directory belongs to another user, run this as that user "
                "or with sudo."
            )
        if is_compose(args):
            raise Stop(f"`{shown}` failed (exit {done.returncode}).\n{COMPOSE_SAID}{hint}")
        raise Stop(f"`{shown}` failed (exit {done.returncode}):\n{done.stderr.strip()}{hint}")
    return done.returncode, done.stdout, done.stderr


class Project:
    """The compose project the service runs in, found from its container."""

    def __init__(self, service: str, name: str, directory: Path, files: list, container: dict):
        self.service = service
        self.name = name
        self.directory = directory
        self.files = files
        self.container = container

    def compose(self, *args, directory=None, files=None):
        command = ["docker", "compose", "-p", self.name]
        command += ["--project-directory", directory or self.directory]
        for file in files or self.files:
            command += ["-f", file]
        return command + list(args)

    def resolved(self, directory=None, files=None) -> dict:
        _, out, _ = run(
            self.compose("config", "--format", "json", directory=directory, files=files)
        )
        text = out
        if directory is not None:
            text = text.replace(str(directory), str(self.directory))
        return json.loads(text)


def find_project(service: str) -> Project:
    _, out, _ = run(
        [
            "docker",
            "ps",
            "-a",
            "--filter",
            f"label=com.docker.compose.service={service}",
            "--format",
            "{{.ID}}",
        ]
    )
    ids = out.split()
    if not ids:
        _, seen, _ = run(
            ["docker", "ps", "-a", "--format", '{{.Label "com.docker.compose.service"}}']
        )
        names = sorted({name for name in seen.split() if name})
        raise Stop(
            f"No container of a compose service named {service!r} on this host. "
            f"Compose services seen here: {', '.join(names) or 'none'}. "
            "If the proxy's service has another name, pass --service NAME."
        )
    _, out, _ = run(["docker", "inspect", *ids])
    containers = json.loads(out)
    projects = {}
    for container in containers:
        labels = (container.get("Config") or {}).get("Labels") or {}
        projects.setdefault(labels.get("com.docker.compose.project"), []).append(container)
    if len(projects) != 1:
        raise Stop(
            f"Service {service!r} exists in more than one compose project "
            f"({', '.join(sorted(str(p) for p in projects))}); this script handles one."
        )
    name, found = next(iter(projects.items()))
    container = sorted(found, key=lambda c: (c.get("State") or {}).get("Running", False))[-1]
    labels = container["Config"]["Labels"]
    directory = labels.get("com.docker.compose.project.working_dir")
    files = [
        f for f in (labels.get("com.docker.compose.project.config_files") or "").split(",") if f
    ]
    if not name or not directory or not files:
        raise Stop(
            "The container does not carry the compose labels that say where its project lives."
        )
    directory = Path(directory)
    files = [Path(f) for f in files]
    for path in [directory, *files]:
        if not path.exists():
            raise Stop(f"{path}, named by the container's compose labels, is not on this host.")
    for file in files:
        if file.parent != directory:
            raise Stop(
                f"The compose file {file} is not directly inside {directory}; this script does not handle that layout."
            )
    return Project(service, name, directory, files, container)


def container_env(container: dict) -> dict:
    pairs = (container.get("Config") or {}).get("Env") or []
    return dict(pair.split("=", 1) for pair in pairs if "=" in pair)


def mirror(project: Project, replacements: dict) -> Path:
    """
    A throwaway copy of the project directory for `docker compose config`:
    links to every entry, except the files in `replacements` ({name: text}),
    which are written as real files with the proposed text.
    """
    root = Path(tempfile.mkdtemp(prefix="rollout-28-"))
    os.chmod(root, 0o700)
    for entry in project.directory.iterdir():
        if entry.name not in replacements:
            os.symlink(entry, root / entry.name)
    for name, text in replacements.items():
        target = root / name
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
    return root


def resolved_with(project: Project, replacements: dict) -> dict:
    root = mirror(project, replacements)
    try:
        files = [root / file.name for file in project.files]
        return project.resolved(directory=root, files=files)
    finally:
        shutil.rmtree(root, ignore_errors=True)


def env_file_candidates(project: Project) -> list:
    """Env files in the project directory, the likeliest first. Names only are ever shown."""
    found = []
    for entry in sorted(project.directory.iterdir()):
        if entry.is_file() and (
            entry.name == ".env" or entry.name.endswith(".env") or entry.name.startswith(".env.")
        ):
            if ".bak-" not in entry.name:
                found.append(entry)

    def rank(path: Path):
        keys = env_keys(path.read_text())
        return (0 if keys & set(SIBLING_VARS) else 1, 0 if path.name == ".env" else 1, path.name)

    return sorted(found, key=rank)


# =============================================================================
# Working out the plan
# =============================================================================


def plan_edits(project: Project, value: str):
    """
    The file edits that make the setting reach the service, each
    {"file", "kind", "line", "at"} (an empty list if it already does), and
    the names of any other services that will see the variable too.

    A candidate is accepted only when `docker compose config`, run on a
    throwaway copy carrying the edit, differs from today's configuration in
    this service's value for the variable and in nothing else, bar the same
    variable in other services that read the same env file (`others_seeing`).
    """
    service = project.service
    baseline = resolved_with(project, {})
    if service not in (baseline.get("services") or {}):
        raise Stop(
            f"`docker compose config` shows no service named {service!r} in {project.directory}."
        )
    current = (baseline["services"][service].get("environment") or {}).get(VAR)
    if current == value:
        return [], []

    def reaches(replacements: dict):
        """The other services seeing the variable if the edit is acceptable, else None."""
        after = resolved_with(project, replacements)
        got = (after["services"][service].get("environment") or {}).get(VAR)
        if got != value:
            return None
        return others_seeing(changed_paths(baseline, after), service)

    candidates = env_file_candidates(project)
    for path in candidates:
        text = path.read_text()
        existing = env_value(text, VAR)
        if existing is not None and existing != value:
            raise Stop(
                f"{path} already sets {VAR} to a different value ({existing!r}). "
                "This script does not overwrite it: edit that line by hand, or run --undo first."
            )
    for path in candidates:
        text = path.read_text()
        if env_value(text, VAR) is not None:
            continue
        others = reaches({path.name: add_env_line(text, VAR, value)})
        if others is not None:
            edit = {"file": str(path), "kind": "append", "line": f"{VAR}={value}", "at": None}
            return [edit], others

    # The service takes its variables one by one: add the value to the compose
    # `.env` file and an entry to the service's environment block.
    dot_env = project.directory / ".env"
    env_text = dot_env.read_text() if dot_env.is_file() else None
    for compose_file in project.files:
        inserted = insert_environment_entry(compose_file.read_text(), service, VAR)
        if inserted is None or env_text is None:
            continue
        new_compose, at, line = inserted
        replacements = {}
        edits = []
        if env_value(env_text, VAR) is None:
            replacements[".env"] = add_env_line(env_text, VAR, value)
            edits.append(
                {"file": str(dot_env), "kind": "append", "line": f"{VAR}={value}", "at": None}
            )
        if at is not None:
            replacements[compose_file.name] = new_compose
            edits.append({"file": str(compose_file), "kind": "insert", "line": line, "at": at})
        others = reaches(replacements) if replacements else None
        if others is not None:
            return edits, others

    names = ", ".join(path.name for path in candidates) or "none found"
    raise Stop(
        f"Could not find an edit that makes {VAR} reach the {service} service and changes nothing else.\n"
        f"  Env files tried in {project.directory}: {names}.\n"
        f"  Compose files: {', '.join(file.name for file in project.files)}.\n"
        "No file, setting or container was changed. This needs a look at how the compose file passes variables to the service."
    )


def git_state(context: Path) -> dict:
    code, out, err = run(["git", "-C", context, "rev-parse", "--show-toplevel"], check=False)
    if code != 0:
        said = " ".join(err.split()) or "nothing"
        raise Stop(
            f"The image is built from {context}, which git does not open as a checkout, so "
            f"this script cannot update it. Git said: {said}"
        )
    top = Path(out.strip())
    _, branch, _ = run(["git", "-C", top, "rev-parse", "--abbrev-ref", "HEAD"])
    code, upstream, _ = run(
        ["git", "-C", top, "rev-parse", "--abbrev-ref", "@{upstream}"], check=False
    )
    if code != 0:
        raise Stop(
            f"The checkout {top} is on {branch.strip()!r}, which follows no upstream branch."
        )
    upstream = upstream.strip()
    run(["git", "-C", top, "fetch", "--quiet", upstream.split("/", 1)[0]])
    _, head, _ = run(["git", "-C", top, "rev-parse", "HEAD"])
    _, target, _ = run(["git", "-C", top, "rev-parse", upstream])
    _, dirty, _ = run(["git", "-C", top, "status", "--porcelain", "--untracked-files=no"])
    head, target = head.strip(), target.strip()
    code, _, _ = run(["git", "-C", top, "merge-base", "--is-ancestor", head, target], check=False)
    if code != 0:
        raise Stop(
            f"The checkout {top} has commits its upstream {upstream} does not; it cannot be fast-forwarded."
        )
    if dirty.strip():
        files = ", ".join(line[3:] for line in dirty.splitlines())
        raise Stop(
            f"The checkout {top} has uncommitted changes to tracked files ({files}); settle those first."
        )
    code, _, _ = run(["git", "-C", top, "cat-file", "-e", f"{target}:{FEATURE_FILE}"], check=False)
    if code != 0:
        raise Stop(
            f"{upstream} ({target[:12]}) does not contain the create-exemption change yet "
            f"(no {FEATURE_FILE}). Merge the pull request first."
        )
    _, count, _ = run(["git", "-C", top, "rev-list", "--count", f"{head}..{target}"])
    return {
        "top": str(top),
        "branch": branch.strip(),
        "upstream": upstream,
        "head": head,
        "target": target,
        "behind": int(count),
    }


def recreate_covers(project: Project, service_config: dict) -> dict:
    """
    What a recreate brings into force besides this script's own line.

    `pending_settings`: the names of environment settings whose value in the
    files differs from the running container's (names only: the values may be
    secrets). `config_digest`: a hash of the service's whole resolved
    configuration, the project name and the compose file list, so that the
    plan code changes when any of it does between the dry run and the apply.
    The digest is not reversible to the values and is never printed.
    """
    running = container_env(project.container)
    resolved = service_config.get("environment") or {}
    pending = sorted(
        name
        for name, value in resolved.items()
        if name != VAR and (running.get(name) or "") != (value or "")
    )
    canonical = json.dumps(
        {
            "service": service_config,
            "project": project.name,
            "files": [str(file) for file in project.files],
        },
        sort_keys=True,
    )
    return {
        "pending_settings": pending,
        "config_digest": hashlib.sha256(canonical.encode()).hexdigest(),
    }


def build_plan(project: Project, value: str, undo: bool) -> dict:
    config = project.resolved()
    service_config = (config.get("services") or {}).get(project.service)
    if service_config is None:
        raise Stop(f"`docker compose config` shows no service named {project.service!r}.")
    running_value = container_env(project.container).get(VAR)
    covers = recreate_covers(project, service_config)

    if undo:
        edits = []
        for path in env_file_candidates(project):
            text = path.read_text()
            if env_value(text, VAR) is not None:
                edits.append({"file": str(path), "kind": "remove", "line": f"{VAR}=…", "at": None})
        return {
            "mode": "undo",
            "service": project.service,
            "project": str(project.directory),
            "edits": edits,
            "git": None,
            "running_value": running_value,
            **covers,
            "steps": ["recreate"] if (edits or running_value) else [],
        }

    build = service_config.get("build")
    if not build or not build.get("context"):
        raise Stop(
            f"The {project.service} service has no `build:` in its compose file (it runs a pulled image), "
            "so there is no checkout here to update and rebuild. This script does not handle that."
        )
    problem = log_location_problem(service_config)
    if problem:
        raise Stop(f"The create log would not be written: {problem}")
    mount = find_log_mount(service_config)
    if mount is None:
        raise Stop(
            f"No host directory or named volume is mounted at {os.path.dirname(LOG_PATH)} in the {project.service} service, so the create "
            "log would be lost every time the container is recreated. Mount a host directory there first."
        )
    git = git_state(Path(build["context"]))
    edits, also_seen_by = plan_edits(project, value)
    done = not edits and git["behind"] == 0 and running_value == value
    return {
        "mode": "apply",
        "service": project.service,
        "project": str(project.directory),
        "value": value,
        "edits": edits,
        "also_seen_by": also_seen_by,
        "git": git,
        "log_mount": {
            "type": mount.get("type"),
            "source": mount.get("source"),
            "target": mount.get("target"),
        },
        "running_value": running_value,
        **covers,
        "steps": [] if done else ["fast-forward", "build", "recreate"],
    }


def describe(plan: dict) -> str:
    out = []
    say = out.append
    service = plan["service"]
    say(f"Compose project: {plan['project']}   service: {service}")
    say(
        f"Running container has {VAR} = {plan['running_value']!r}"
        if plan["running_value"]
        else f"Running container has no {VAR}."
    )
    if plan["mode"] == "apply":
        mount = plan["log_mount"]
        kind = "host directory" if mount["type"] == "bind" else "named Docker volume"
        say(
            f"Create log: {LOG_PATH} in the container, kept on the {kind} {mount['source']} (mounted at {mount['target']})."
        )
        if mount["type"] == "volume":
            say("  A named volume survives a rebuild, but `docker compose down -v` deletes it.")
    say("")
    if not plan["steps"]:
        say(
            "Nothing to change: the setting is already "
            + ("in place. What the proxy says:" if plan["mode"] == "apply" else "out.")
        )
        return "\n".join(out)
    say("This is what an apply will do, in order:")
    number = 0
    for edit in plan["edits"]:
        number += 1
        if edit["kind"] == "append":
            say(f"  {number}. Add this line at the end of {edit['file']}:")
            say(f"         {edit['line']}")
        elif edit["kind"] == "insert":
            say(
                f"  {number}. Insert this as line {edit['at']} of {edit['file']} (in the {service} service's environment block):"
            )
            say(f"         {edit['line'].strip()}")
        else:
            say(f"  {number}. Remove the {VAR}= line from {edit['file']}.")
    if plan["edits"]:
        say(
            "     Each file is copied to <name>.bak-issue28-<time> first, and is left there: "
            "the copy holds all the file held."
        )
        if plan["mode"] == "apply":
            number += 1
            say(
                f"  {number}. Check with `docker compose config` that the service now gets {VAR}={plan['value']};"
            )
            say("     if not, put the files back and stop.")
    else:
        say(
            "  (No file needs editing: the setting is already in place.)"
            if plan["mode"] == "apply"
            else "  (No file sets it.)"
        )
    if "fast-forward" in plan["steps"]:
        git = plan["git"]
        number += 1
        if git["behind"]:
            say(
                f"  {number}. Fast-forward {git['top']} ({git['branch']}) from {git['head'][:12]} to {git['target'][:12]}: {git['behind']} commit(s) from {git['upstream']}."
            )
        else:
            say(
                f"  {number}. Leave {git['top']} where it is: already at {git['target'][:12]}, level with {git['upstream']}."
            )
        number += 1
        say(f"  {number}. Rebuild the image: docker compose build {service}")
    number += 1
    say(
        f"  {number}. Recreate only that service: docker compose up -d --no-deps --force-recreate {service}"
    )
    say(
        "     The proxy restarts: approval-page logins end and any request waiting for approval is dropped."
    )
    number += 1
    if plan["mode"] == "apply":
        say(
            f"  {number}. Check the new container: running, {VAR}={plan['value']} in its environment, {LOG_PATH} present,"
        )
        say(f'     and the proxy\'s startup line "{STARTUP_ACTIVE} …" naming the calendars.')
    else:
        say(
            f"  {number}. Check the new container: running, no {VAR} in its environment, no create-exempt startup line."
        )
    say("")
    others = plan.get("also_seen_by") or []
    if others:
        say(
            f"That env file is also read by: {', '.join(others)}. Those services are not restarted "
            "now. They will carry the extra variable (which they do not use) the next time "
            "something recreates them."
        )
    pending = plan.get("pending_settings") or []
    say(
        "The recreate starts the service from its compose and env files as they are on disk "
        "at that moment, not only with this script's line."
    )
    if pending:
        say(
            "It will also bring into force these settings, which differ between the files and "
            f"the running container: {', '.join(pending)} (values not shown)."
        )
    say(
        "Only the environment is compared with the running container: a pending change to "
        "the service's ports, volumes or command would not be listed here."
    )
    say("This script edits no other file and names no other service in any command.")
    return "\n".join(out)


# =============================================================================
# Doing it
# =============================================================================


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)  # noqa: UP017 (datetime.UTC needs Python 3.11)


def back_up(path: Path, stamp: str) -> Path:
    backup = path.with_name(f"{path.name}.bak-issue28-{stamp}")
    shutil.copy2(path, backup)
    return backup


def apply_edits(plan: dict, stamp: str, backups: list) -> None:
    """
    Make the plan's file edits, adding (path, backup) to `backups` before each
    file is touched, so the caller can put back whatever was done if a later
    edit fails.
    """
    for edit in plan["edits"]:
        path = Path(edit["file"])
        backups.append((path, back_up(path, stamp)))
        text = path.read_text()
        if edit["kind"] == "append":
            new = add_env_line(text, VAR, plan["value"])
        elif edit["kind"] == "remove":
            new = remove_env_lines(text, VAR)
        else:
            new = insert_environment_entry(text, plan["service"], VAR)[0]
        # Written in place so the file keeps its owner and mode.
        with open(path, "w") as handle:
            handle.write(new)
        print(f"Edited {path} (copy of the old file: {backups[-1][1]})")


def restore(backups: list) -> None:
    for path, backup in backups:
        shutil.copy2(backup, path)


def check_container(project: Project, plan: dict, since: str, wait: float) -> list:
    """Problems with the recreated container; an empty list means it checks out."""
    undo = plan["mode"] == "undo"
    deadline = time.monotonic() + wait
    problems = ["not checked"]
    while True:
        problems = []
        _, out, _ = run(project.compose("ps", "-q", project.service), check=False)
        ids = out.split()
        if not ids:
            problems.append("no container for the service")
        else:
            _, out, _ = run(["docker", "inspect", ids[0]])
            container = json.loads(out)[0]
            if not (container.get("State") or {}).get("Running"):
                problems.append("the container is not running")
            got = container_env(container).get(VAR)
            if undo and got:
                problems.append(f"the container still has {VAR}={got}")
            if not undo and got != plan["value"]:
                problems.append(f"the container has {VAR}={got!r}, not {plan['value']!r}")
            _, logs, errors = run(
                project.compose("logs", "--no-color", "--since", since, project.service),
                check=False,
            )
            logs += errors
            found, shown = startup_problems(logs, plan)
            problems.extend(found)
            if not undo:
                code, _, _ = run(
                    project.compose("exec", "-T", project.service, "test", "-f", LOG_PATH),
                    check=False,
                )
                if code != 0:
                    problems.append(f"{LOG_PATH} does not exist in the container")
            if not problems and not undo:
                print("  " + shown)
        if not problems or time.monotonic() >= deadline:
            return problems
        time.sleep(2)


def execute(project: Project, plan: dict, wait: float) -> None:
    stamp = _utc_now().strftime("%Y%m%dT%H%M%SZ")
    service = project.service
    backups = []
    moved = None
    try:
        apply_edits(plan, stamp, backups)
        got = (project.resolved()["services"][service].get("environment") or {}).get(VAR)
        if plan["mode"] == "apply" and got != plan["value"]:
            raise Stop(
                f"After the edit `docker compose config` shows {VAR}={got!r} for the service, not {plan['value']!r}."
            )
        if plan["mode"] == "undo" and got:
            raise Stop(
                f"After the edit `docker compose config` still shows {VAR}={got!r} for the service."
            )
        if "fast-forward" in plan["steps"]:
            git = plan["git"]
            run(["git", "-C", git["top"], "merge", "--ff-only", "--quiet", git["target"]])
            moved = git
            print(f"Checkout at {git['target'][:12]}.")
            print(f"Building the {service} image…")
            run(project.compose("build", service))
    except (Stop, OSError, KeyboardInterrupt, TypeError) as error:
        restore(backups)
        if backups:
            print("The edited files were put back. The running container was not touched.")
        if moved:
            print(
                f"The checkout {moved['top']} stays at {moved['target'][:12]}: it was "
                "fast-forwarded before this stopped, and an image may have been built from "
                "it. Neither is in use until the service is next recreated."
            )
        if isinstance(error, KeyboardInterrupt):
            raise Stop("Interrupted before the service was recreated.") from None
        if isinstance(error, TypeError):
            raise Stop(
                "A file changed between working out the plan and editing it. Run the dry run again."
            ) from None
        raise
    since = _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"Recreating {service}…")
    # --force-recreate: compose may see no change in an env-file-only edit
    # and leave the old container, with the old setting, running.
    state_unknown = (
        "The files stay edited. The service may be running its old container, a new one or "
        f"none: look with `docker compose ps {service}` in {project.directory}. Running this "
        "script again shows where things stand; `--undo` takes the setting out again."
    )
    try:
        code, _, _ = run(
            project.compose("up", "-d", "--no-deps", "--force-recreate", service), check=False
        )
        if code != 0:
            raise Stop(
                f"`docker compose up` failed (exit {code}).\n{COMPOSE_SAID}\n{state_unknown}"
            )
        problems = check_container(project, plan, since, wait)
    except KeyboardInterrupt:
        raise Stop(f"Interrupted while the service was being recreated.\n{state_unknown}") from None
    if problems:
        raise Stop(
            "The service was recreated but did not check out:\n  - "
            + "\n  - ".join(problems)
            + "\n"
            + failure_advice(plan["mode"], problems)
        )
    print(
        "Done: "
        + (
            "the create-only exemption is live."
            if plan["mode"] == "apply"
            else "the setting is out; every create waits for approval again."
        )
    )
    for _, backup in backups:
        print(
            f"Left in place: {backup}, a copy of the file as it was (everything in it, with "
            "the same permissions). This script never removes it; delete it when it is no "
            "longer wanted."
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Roll out (or take back) the create-only approval exemption."
    )
    parser.add_argument(
        "--calendars",
        help="Comma-separated calendar ids whose event creates skip approval, written exactly "
        "as callers send them. Run without it to see the ids in use.",
    )
    parser.add_argument(
        "--service", default="api-proxy", help="The compose service name (default: api-proxy)"
    )
    parser.add_argument(
        "--undo", action="store_true", help="Take the setting out again and recreate the service"
    )
    parser.add_argument("--apply", action="store_true", help="Make the changes (needs --plan)")
    parser.add_argument("--plan", help="The plan code a dry run printed")
    parser.add_argument(
        "--wait",
        type=float,
        default=60.0,
        help="Seconds to wait for the new container to check out (default: 60)",
    )
    args = parser.parse_args(argv)

    def _interrupt(signum, frame):
        raise KeyboardInterrupt

    # A dropped SSH session or a kill is handled like Ctrl-C: the edits are put back.
    for name in ("SIGHUP", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)
    try:
        value = validate_calendars(args.calendars) if args.calendars else ""
        project = find_project(args.service)
        if not args.undo:
            log_code, log_text, log_errors = run(
                project.compose("logs", "--no-color", "--tail", "20000", args.service), check=False
            )
            if log_code != 0:
                print(
                    "Could not read the container's log, so this cannot show which calendar "
                    "ids callers send. The setting must name the id exactly as they send it."
                )
            else:
                print(
                    describe_ids_in_use(
                        create_ids_in_log(log_text + log_errors), value.split(",") if value else []
                    )
                )
            if not value:
                raise Stop(
                    "Say which calendars with --calendars ID[,ID...], written exactly as callers "
                    "send them (see the ids above). Nothing was changed."
                )
        plan = build_plan(project, value, args.undo)
        code = plan_code(plan)
        print(describe(plan))
        if not plan["steps"]:
            if plan["mode"] == "apply":
                # The files and the container agree. Has the proxy said so too?
                # Only what this container has logged since it started: an
                # earlier start's lines say nothing about this one.
                started = (project.container.get("State") or {}).get("StartedAt")
                window = ["--since", started] if started else ["--tail", "20000"]
                _, logs, errors = run(
                    project.compose("logs", "--no-color", *window, args.service), check=False
                )
                problems, shown = startup_problems(logs + errors, plan)
                if problems:
                    raise Stop(
                        "The setting is in the files and in the container, but the proxy's log "
                        "does not confirm it:\n  - "
                        + "\n  - ".join(problems)
                        + "\n"
                        + failure_advice("apply", problems)
                    )
                print("  " + shown)
            return 0
        if not args.apply:
            flags = "".join(
                [
                    " --undo" if args.undo else "",
                    f" --calendars {value}" if not args.undo else "",
                    f" --service {args.service}" if args.service != "api-proxy" else "",
                ]
            )
            print(
                "\nDRY RUN: no file, setting or container was changed. (It did run `git fetch` in "
                "the checkout, to see what an update would bring.)"
                f"\nTo do exactly this:\n  python3 {sys.argv[0]}{flags} --apply --plan {code}"
            )
            return 0
        if args.plan != code:
            raise Stop(
                f"The plan is now {code}, not {args.plan or '(none given)'}: something changed since the dry run, "
                "or --plan was left out. No file, setting or container was changed. Read the plan above and run again with its code."
            )
        print()
        execute(project, plan, args.wait)
        return 0
    except Stop as stop:
        print(f"\nSTOPPED: {stop}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            "\nSTOPPED: Interrupted before any file was edited or any container touched.",
            file=sys.stderr,
        )
        return 1
    except OSError as error:
        print(
            f"\nSTOPPED: could not read or write {error.filename or 'a file'} "
            f"({error.strerror or error}). If the compose directory belongs to another user, "
            "run this as that user or with sudo.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
