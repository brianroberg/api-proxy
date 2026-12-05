#!/usr/bin/env python3
"""Roll out protected Gmail labels (issue #27) on the Docker host.

Run it on the host where the api-proxy container runs, from anywhere:

    python3 scripts/rollout_protected_labels.py --label-name 'NAME'   # dry run: finds the id, shows the plan
    python3 scripts/rollout_protected_labels.py --label-ids ID[,ID]   # dry run with ids
    python3 scripts/rollout_protected_labels.py --label-ids ID[,ID] --apply --plan <code from the dry run>
    python3 scripts/rollout_protected_labels.py --undo                # dry run of the way back

The labels named are the whole list: to protect a second label later, run it
again with both ids. The label itself is made by hand in Gmail first; this
script does not create, change or apply labels.

What an apply does, in this order, stopping at the first thing that is off:

  1. sets one line, PROTECTED_LABEL_IDS=<ids>, in the env file the api-proxy
     service reads (and, if the compose file lists the service's variables one
     by one, adds one entry to that list);
  2. checks with `docker compose config` that the setting reaches the service,
     and puts the files back if it does not;
  3. fast-forwards the checkout the image is built from to its upstream;
  4. rebuilds the api-proxy image and recreates that one service
     (`docker compose up -d --no-deps --force-recreate <service>`);
  5. checks the new container: running, the setting in its environment, and
     the proxy's own startup line listing exactly those ids, which it prints.

The dry run works all of that out and prints it, ending with a plan code. An
apply recomputes the plan and refuses to run if its code differs from the one
given.

Two things the dry run does besides reading files. It runs `git fetch` in the
checkout, which updates the checkout's record of its upstream. And it asks
Gmail for the label list, from inside the running api-proxy container with the
proxy's own client and token, to check that each id is a label of the account;
that is a read, but the client renews the stored token file when Gmail says
the token is stale, as the running proxy does. Of the label list it shows the
chosen labels. Of the env files and the compose configuration it shows file
names, keys, the line it sets and, when it replaces one, the
PROTECTED_LABEL_IDS line that is there now. To test whether the setting would reach the service it builds a
throwaway directory (mode 0700, removed afterwards) holding links to the
compose directory's entries and edited copies of the files it would change.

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

VAR = "PROTECTED_LABEL_IDS"
FEATURE_FILE = "src/api_proxy/gmail/protected_labels.py"
STARTUP_LISTS = "Protected Gmail labels (cannot be added through the proxy): "
STARTUP_ERROR = "PROTECTED_LABEL_IDS has entries that are not Gmail label ids"
DEFAULT_TOKEN_FILE = "/app/credentials/token.json"
# Other settings of this service: an env file that already holds one of them
# is tried first.
SIBLING_VARS = ("APPROVAL_EXEMPT_CALENDARS", "APPROVAL_PASSWORD_HASH", "NTFY_TOKEN")

# A label id, in the form the proxy takes as an entry (gmail/protected_labels.py):
# the id of a label made by hand. A test keeps the two the same.
_LABEL_ID = re.compile(r"^label_[1-9][0-9]*\Z", re.IGNORECASE | re.ASCII)

HOW_TO_MAKE_A_LABEL = (
    "Create the label in Gmail by hand first if it does not exist yet (Gmail on the web: "
    "the left sidebar, More, Create new label). Then run this again with "
    "--label-name 'NAME' and the dry run finds its id, or pass ids with --label-ids."
)

# Run inside the api-proxy container: one GET of the label list, with the
# proxy's own client and token. Prints one JSON line.
LOOKUP_CODE = """
import asyncio, json, sys
from pathlib import Path
from api_proxy.config import Config, set_config
from api_proxy.gmail.client import GmailClient

async def main():
    set_config(Config(token_file=Path(sys.argv[1])))
    client = GmailClient()
    try:
        response = await client.request("GET", "/gmail/v1/users/me/labels")
    finally:
        await client.close()
    labels = response.json().get("labels", []) if response.status_code == 200 else []
    found = [{"id": l.get("id"), "name": l.get("name"), "type": l.get("type")} for l in labels]
    print(json.dumps({"status": response.status_code, "labels": found}))

asyncio.run(main())
"""


class Stop(Exception):
    """A reason not to go on. The message is for the operator."""


# =============================================================================
# Pure helpers
# =============================================================================


def parse_ids(value) -> list:
    """The ids in a --label-ids value, in order, without repeats."""
    if not value:
        return []
    ids = []
    for part in value.split(","):
        part = part.strip()
        if not _LABEL_ID.match(part):
            raise Stop(
                f"--label-ids takes the ids of labels made by hand (Label_ and a number) separated by "
                f"commas; {part!r} is not one. To give a label by its name use --label-name. "
                "Nothing was changed."
            )
        if part not in ids:
            ids.append(part)
    return ids


def choose_labels(labels: list, ids: list, names: list) -> list:
    """
    The account's labels for these ids and names, each {"id", "name"}, sorted
    by id. Stops on an id or name the account does not have, a name two labels
    share, or a system label. `labels` is Gmail's list; only the chosen ones
    are ever named in a message.
    """
    by_id = {label.get("id"): label for label in labels}
    chosen = {}
    for label_id in ids:
        label = by_id.get(label_id)
        if label is None:
            raise Stop(
                f"The account has no label with the id {label_id}. No file in the compose project and no container was changed. "
                "An id that is not a real label's would be listed by the proxy and protect nothing."
            )
        chosen[label_id] = label
    for name in names:
        matches = [label for label in labels if label.get("name") == name]
        if not matches:
            raise Stop(
                f"The account has no label named {name!r} (the name must match exactly, "
                "with any parent label, as in 'parent/child'). Create it in Gmail by hand, "
                "then run this again. No file in the compose project and no container was changed."
            )
        if len(matches) > 1:
            raise Stop(
                f"The account has more than one label named {name!r}; give the id with --label-ids."
            )
        chosen[matches[0].get("id")] = matches[0]
    for label_id, label in chosen.items():
        if label.get("type") != "user":
            raise Stop(
                f"{label_id} is a system label of Gmail, not one made by hand; this script "
                "protects user labels only. No file in the compose project and no container was changed."
            )
    return [{"id": i, "name": chosen[i].get("name")} for i in sorted(chosen)]


def labels_from_lookup(out: str) -> list:
    """The label list from what the lookup printed (its last line of JSON)."""
    for line in reversed(out.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            answer = json.loads(line)
        except ValueError:
            continue
        if answer.get("status") != 200:
            raise Stop(f"Gmail answered the label list request with {answer.get('status')}.")
        if not isinstance(answer.get("labels"), list):
            break
        return answer["labels"]
    raise Stop("The label lookup printed nothing this script could read.")


def token_file_of(container: dict) -> str:
    """The --token-file the container's command names, else the image's default."""
    config = container.get("Config") or {}
    words = list(config.get("Entrypoint") or []) + list(config.get("Cmd") or [])
    for index, word in enumerate(words[:-1]):
        if word == "--token-file":
            return words[index + 1]
    return DEFAULT_TOKEN_FILE


def ids_in_startup_line(line: str):
    """The ids the proxy's startup line lists, or None if it is not that line."""
    if STARTUP_LISTS not in line:
        return None
    listed = line.split(STARTUP_LISTS, 1)[1]
    return {part.strip() for part in listed.split(",") if part.strip()}


def set_env_line(text: str, name: str, value: str) -> str:
    """`text` with every assignment of `name` removed and `name=value` as its last line."""
    return add_env_line(remove_env_lines(text, name), name, value)


_ASSIGNMENT = re.compile(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*[=:](.*)", re.DOTALL)


def _assignment(line: str):
    """(name, value) if the env-file line assigns a variable, else None.

    Spaces round the `=` are allowed, and `NAME: value`, as compose reads both.
    """
    match = _ASSIGNMENT.match(line)
    if not match:
        return None
    value = match.group(2).strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1]
    return match.group(1), value


def env_value(text: str, name: str):
    """The value an env file gives `name` (its last assignment), or None."""
    found = None
    for line in text.splitlines():
        assigned = _assignment(line)
        if assigned and assigned[0] == name:
            found = assigned[1]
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
    kept = [
        line for line in text.splitlines(keepends=True) if (_assignment(line) or ("",))[0] != name
    ]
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


def plan_code(plan: dict) -> str:
    """A short code that changes whenever the plan does."""
    canonical = json.dumps(plan, sort_keys=True).encode()
    return hashlib.sha256(canonical).hexdigest()[:12]


# =============================================================================
# Talking to git and docker
# =============================================================================


def run(args, cwd=None, check=True):
    """Run a command without a shell. Returns (exit status, stdout, stderr)."""
    try:
        # Without the setting itself in the environment: a value exported in
        # the operator's shell would be resolved by compose as if the files
        # held it, here and in no later `up` run from another shell.
        env = {name: value for name, value in os.environ.items() if name != VAR}
        done = subprocess.run(
            [str(a) for a in args], cwd=cwd, env=env, capture_output=True, text=True, check=False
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
        if [str(a) for a in args[:2]] == ["docker", "compose"]:
            # Compose can quote a line of an env file in its message, and this
            # output gets pasted into tickets: its message is not repeated.
            raise Stop(
                f"`{shown}` failed (exit {done.returncode}). What compose printed is not "
                f"repeated here, since it can quote an env-file line: run it yourself to "
                f"read it.{hint}"
            )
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
    root = Path(tempfile.mkdtemp(prefix="rollout-27-"))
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
    except Stop:
        # The failed command ran in the throwaway copy, which is about to be
        # removed: naming it would send the operator to a directory that is gone.
        raise Stop(
            "`docker compose config` failed on a throwaway copy of the project"
            + (
                f" holding the edit this script would make ({', '.join(sorted(replacements))})"
                if replacements
                else ""
            )
            + f". The copy has been removed. Run `docker compose config` in {project.directory}: if the files "
            "as they are resolve, the edit is what compose refuses."
        ) from None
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
    # A file that already sets it (a second label is being added, say): replace that line.
    for path in candidates:
        text = path.read_text()
        existing = env_value(text, VAR)
        if existing is None:
            continue
        others = reaches({path.name: set_env_line(text, VAR, value)})
        if others is not None:
            edit = {
                "file": str(path),
                "kind": "replace",
                "line": f"{VAR}={value}",
                "was": f"{VAR}={existing}",
                "at": None,
            }
            return [edit], others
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
        existing = env_value(env_text, VAR)
        if existing is None:
            replacements[".env"] = add_env_line(env_text, VAR, value)
            edits.append(
                {"file": str(dot_env), "kind": "append", "line": f"{VAR}={value}", "at": None}
            )
        elif existing != value:
            replacements[".env"] = set_env_line(env_text, VAR, value)
            edits.append(
                {
                    "file": str(dot_env),
                    "kind": "replace",
                    "line": f"{VAR}={value}",
                    "was": f"{VAR}={existing}",
                    "at": None,
                }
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
        "No file in the compose project and no container was changed. This needs a look at how the compose file passes variables to the service."
    )


def git_state(context: Path) -> dict:
    code, out, said = run(["git", "-C", context, "rev-parse", "--show-toplevel"], check=False)
    if code != 0 and "not a git repository" not in said:
        raise Stop(f"git could not read the checkout at {context}: {said.strip()!r}")
    if code != 0:
        raise Stop(
            f"The image is built from {context}, which is not a git checkout; this script cannot update it."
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
            f"{upstream} ({target[:12]}) does not contain the protected-labels change yet "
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


def look_up_labels(project: Project) -> list:
    """
    Gmail's label list, asked for from inside the running container.

    A read as far as Gmail goes; the proxy's client may rewrite the stored
    token file on the way.
    """
    code, out, err = run(
        project.compose(
            "exec",
            "-T",
            project.service,
            "uv",
            "run",
            "--no-sync",
            "python",
            "-c",
            LOOKUP_CODE,
            token_file_of(project.container),
        ),
        check=False,
    )
    if code != 0:
        last = (err.strip().splitlines() or ["no message"])[-1]
        raise Stop(
            f"This script could not ask Gmail for the label list from inside the {project.service} "
            f"container (exit {code}: {last}). No file in the compose project and no container was changed. If the ids are known to be "
            "right, --label-ids with --skip-label-check goes on without this check."
        )
    return labels_from_lookup(out)


def recreate_covers(project: Project, config: dict, service_config: dict) -> dict:
    """
    What a recreate brings into force besides this script's own line.

    `pending_settings`: the names of environment settings whose value in the
    files differs from the running container's (names only: the values may be
    secrets). `config_digest`: a hash of the service's whole resolved
    configuration, the project's top-level volume, network, secret and config
    definitions, the project name and the compose file list, so that the plan
    code changes when any of that does between the dry run and the apply. The
    digest is not reversible to the values and is not printed.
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
            "shared": {
                key: config.get(key) for key in ("volumes", "networks", "secrets", "configs")
            },
            "project": project.name,
            "files": [str(file) for file in project.files],
        },
        sort_keys=True,
    )
    return {
        "pending_settings": pending,
        "config_digest": hashlib.sha256(canonical.encode()).hexdigest(),
    }


def build_plan(project: Project, labels, undo: bool) -> dict:
    """`labels` is [{"id", "name"}], name None when the check was skipped."""
    config = project.resolved()
    service_config = (config.get("services") or {}).get(project.service)
    if service_config is None:
        raise Stop(f"`docker compose config` shows no service named {project.service!r}.")
    running_value = container_env(project.container).get(VAR)
    covers = recreate_covers(project, config, service_config)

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
    value = ",".join(label["id"] for label in labels)
    git = git_state(Path(build["context"]))
    edits, also_seen_by = plan_edits(project, value)
    done = not edits and git["behind"] == 0 and running_value == value
    was = [part.strip() for part in (running_value or "").split(",") if part.strip()]
    return {
        "mode": "apply",
        "service": project.service,
        "project": str(project.directory),
        "value": value,
        "labels": labels,
        "dropped": sorted(set(was) - {label["id"] for label in labels}),
        "edits": edits,
        "also_seen_by": also_seen_by,
        "git": git,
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
        else f"Running container has no {VAR}: no label is protected now."
    )
    if plan["mode"] == "apply":
        say("Labels to protect (the whole list after this):")
        for label in plan["labels"]:
            if label["name"] is None:
                say(f"  {label['id']}  (NOT CHECKED against Gmail: --skip-label-check)")
            else:
                say(f"  {label['id']}  (named {label['name']!r} in Gmail)")
        if plan["dropped"]:
            say(f"NO LONGER PROTECTED after this: {', '.join(plan['dropped'])}")
    say("")
    if not plan["steps"]:
        say(
            "Nothing to change: the setting is already "
            + ("in place. What the proxy says:" if plan["mode"] == "apply" else "out.")
        )
        return "\n".join(out)
    if plan["mode"] == "undo":
        say(
            "NO LABEL IS PROTECTED after this: any caller of the proxy can then add those labels. "
            "Switch off whatever relies on them first."
        )
    say("This is what an apply will do, in order:")
    number = 0
    for edit in plan["edits"]:
        number += 1
        if edit["kind"] == "append":
            say(f"  {number}. Add this line at the end of {edit['file']}:")
            say(f"         {edit['line']}")
        elif edit["kind"] == "replace":
            say(f"  {number}. In {edit['file']}, where there is now {edit['was']}, set instead:")
            say(f"         {edit['line']}")
        elif edit["kind"] == "insert":
            say(
                f"  {number}. Insert this as line {edit['at']} of {edit['file']} (in the {service} service's environment block):"
            )
            say(f"         {edit['line'].strip()}")
        else:
            say(f"  {number}. Remove the {VAR}= line from {edit['file']}.")
    if plan["edits"]:
        say("     Each file is copied to <name>.bak-issue27-<time> first.")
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
            say(
                f"     That is everything merged to {git['upstream']} since, not this change alone."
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
            f"  {number}. Check the new container: running, {VAR}={plan['value']} in its environment,"
        )
        say(f'     and the proxy\'s startup line "{STARTUP_LISTS}…" listing exactly those ids.')
    else:
        say(
            f"  {number}. Check the new container: running, no {VAR} in its environment, no protected-labels startup line."
        )
    say("")
    others = plan.get("also_seen_by") or []
    if others:
        say(
            f"That env file is also read by: {', '.join(others)}. Those services are not restarted "
            "now. They will carry the extra variable (which they do not use) the next time "
            "something recreates them."
        )
    if plan["steps"]:
        say(
            "The recreate starts the service from its compose and env files as they are on disk "
            "at that moment, not only with this script's line."
        )
        pending = plan.get("pending_settings") or []
        if pending:
            say(
                "It will also bring into force these settings, which differ between the files "
                f"and the running container: {', '.join(pending)} (values not shown)."
            )
        say(
            "Only the environment is compared with the running container: a pending change to "
            "the service's ports, volumes or command would not be listed here."
        )
    say("The steps above restart the one service named and edit the files named.")
    return "\n".join(out)


# =============================================================================
# Doing it
# =============================================================================


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)  # noqa: UP017 (datetime.UTC needs Python 3.11)


def back_up(path: Path, stamp: str) -> Path:
    backup = path.with_name(f"{path.name}.bak-issue27-{stamp}")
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
        elif edit["kind"] == "replace":
            new = set_env_line(text, VAR, plan["value"])
        elif edit["kind"] == "remove":
            new = remove_env_lines(text, VAR)
        else:
            inserted = insert_environment_entry(text, plan["service"], VAR)
            if inserted is None:
                raise Stop(
                    f"{path} changed between working out the plan and editing it. "
                    "Run the dry run again."
                )
            new = inserted[0]
        # Written in place so the file keeps its owner and mode.
        with open(path, "w") as handle:
            handle.write(new)
        print(f"Edited {path} (copy of the old file: {backups[-1][1]})")


class signals_held:
    """Ignore Ctrl-C, hang-up and terminate for the length of a `with` block."""

    NAMES = ("SIGINT", "SIGHUP", "SIGTERM")

    def __enter__(self):
        self.old = {}
        for name in self.NAMES:
            if hasattr(signal, name):
                number = getattr(signal, name)
                self.old[number] = signal.signal(number, signal.SIG_IGN)

    def __exit__(self, *exc):
        for number, handler in self.old.items():
            signal.signal(number, handler)
        return False


def restore(backups: list) -> None:
    for path, backup in backups:
        shutil.copy2(backup, path)


# One record of the proxy's own log, whole, as `docker compose logs` prints it:
# compose's "<container>  | " prefix if it is there, then the time, the logger
# `api_proxy.main`, the level and the message, as main.py formats them.
_OWN_RECORD = re.compile(
    r"^(?:[A-Za-z0-9][A-Za-z0-9_.-]*\s+\| )?"
    r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} - api_proxy\.main - "
    r"(DEBUG|INFO|WARNING|ERROR|CRITICAL) - (.*)\Z",
    re.DOTALL,
)


def proxy_records(log_text: str) -> list:
    """
    (level, message) for each line of the log that is a record of the proxy's
    own startup logger, and nothing else.

    Most of what is in the log was chosen by whoever sent a request: the proxy
    logs each request's path before it checks the caller's key, and whatever
    else writes to the container's output does so in a format of its own. So a
    line counts only if it is in the proxy's format from its
    first character, and the level and message are read from where that format
    puts them. Lines end at a newline and nowhere else: `splitlines()` also
    breaks at characters a request path can hold (form feed, file separator,
    U+0085, U+2028 and others), and what followed one would stand as a line of
    its own.

    What a caller can still write is the message of a request-log record,
    which starts with the request's method and so cannot start with the text of
    a startup line.
    """
    records = []
    for line in log_text.split("\n"):
        match = _OWN_RECORD.match(line)
        if match:
            records.append((match.group(1), match.group(2)))
    return records


def startup_problems(log_text: str, plan: dict):
    """
    (problems, the proxy's startup line) from its log since it was recreated.

    Only records of the proxy's own (see `proxy_records`) are read, and only a
    message that starts with the startup text counts as that line. What is
    reported from the log goes through `repr`, so nothing in it reaches the
    terminal raw.
    """
    problems = []
    shown = None
    undo = plan["mode"] == "undo"
    records = proxy_records(log_text)
    listing = [m for level, m in records if level == "INFO" and m.startswith(STARTUP_LISTS)]
    for level, message in records:
        if level == "ERROR" and message.startswith(STARTUP_ERROR):
            problems.append("the proxy logged an ERROR about the setting: " + repr(message))
    if undo and listing:
        problems.append("the proxy still lists protected labels at startup")
    if not undo:
        wanted = set(plan["value"].split(","))
        if not listing:
            problems.append(
                "the proxy's startup line listing the protected labels has not appeared"
            )
        elif ids_in_startup_line(listing[-1]) != wanted:
            problems.append("the startup line lists different ids: " + repr(listing[-1]))
        else:
            shown = listing[-1]
    return problems, shown


def failure_advice(mode: str) -> str:
    """What to do when the proxy does not confirm the setting."""
    if mode == "apply":
        return (
            "Treat the labels as NOT PROTECTED until this is sorted out, and do not switch on "
            "anything that relies on them. `--undo` takes the setting out again."
        )
    return (
        "The proxy may still be refusing label adds, which is the safe side. Look at the "
        "service's log before relying on either."
    )


def check_container(project: Project, plan: dict, since: str, wait: float) -> list:
    """Problems with the recreated container; an empty list means it checks out."""
    undo = plan["mode"] == "undo"
    deadline = time.monotonic() + wait
    while True:
        problems = []
        shown = None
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
            found, shown = startup_problems(logs + errors, plan)
            problems += found
        if not problems and shown:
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
    except BaseException as error:
        # Whatever stopped it (a failed step, Ctrl-C, a hang-up, a bug): the
        # setting must not stay in the files for a later `up` to make live
        # with none of the checks. A further signal waits until that is done.
        with signals_held():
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
        raise
    since = _utc_now().strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"Recreating {service}…")
    # --force-recreate: compose may see no change in an env-file-only edit and
    # leave the old container, with the old setting, running.
    state_unknown = (
        "The files stay as this run left them. The service may be running its old container, "
        f"a new one or none: look with `docker compose ps {service}` in {project.directory}. "
        f"If there is none, `docker compose up -d --no-deps {service}` there starts it from "
        "the files as they are."
    )
    try:
        code, _, _ = run(
            project.compose("up", "-d", "--no-deps", "--force-recreate", service), check=False
        )
        if code != 0:
            raise Stop(
                f"`docker compose up` failed (exit {code}); run it by hand to see why.\n"
                f"{failure_advice(plan['mode'])}\n{state_unknown}"
            )
        problems = check_container(project, plan, since, wait)
    except KeyboardInterrupt:
        raise Stop(
            "Interrupted while the service was being recreated or checked.\n"
            f"{failure_advice(plan['mode'])}\n{state_unknown}"
        ) from None
    if problems:
        raise Stop(
            "The service was recreated but did not check out:\n  - "
            + "\n  - ".join(problems)
            + "\n"
            + failure_advice(plan["mode"])
            + " The files stay as this run left them."
            + (
                f" This run also moved the checkout to {plan['git']['target'][:12]} and "
                "rebuilt the image: `--undo` takes the setting out but keeps that code. If "
                "the fault is in the new code, the old code has to be checked out and built "
                "by hand."
                if "fast-forward" in plan["steps"]
                else ""
            )
        )
    print(
        "Done: "
        + (
            "the proxy refuses to add the label(s) listed in its startup line above."
            if plan["mode"] == "apply"
            else "the setting is out; no label is protected."
        )
    )
    unchecked = [label["id"] for label in plan.get("labels") or [] if label["name"] is None]
    if plan["mode"] == "apply" and unchecked:
        print(
            "These ids were NOT CHECKED against Gmail (--skip-label-check): "
            + ", ".join(unchecked)
            + ". The proxy lists whatever id it is given; an id that is not the label's "
            "protects nothing. Check them in Gmail's label list before relying on this."
        )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Roll out (or take back) protected Gmail labels.")
    parser.add_argument(
        "--label-ids", help="Comma-separated Gmail label ids to protect (the whole list)"
    )
    parser.add_argument(
        "--label-name",
        action="append",
        default=[],
        help="A label's exact name in Gmail; its id is looked up. May be given more than once.",
    )
    parser.add_argument(
        "--skip-label-check",
        action="store_true",
        help="Do not check the ids against Gmail's label list (only with --label-ids)",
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

    # A dropped SSH session or a kill is handled like Ctrl-C.
    for name in ("SIGHUP", "SIGTERM"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), _interrupt)
    try:
        ids = parse_ids(args.label_ids)
        labels = []
        looked_up = False
        if not args.undo:
            if not ids and not args.label_name:
                raise Stop(
                    "Say which label(s) to protect. "
                    + HOW_TO_MAKE_A_LABEL
                    + " Nothing was changed."
                )
            if args.skip_label_check and args.label_name:
                raise Stop(
                    "--skip-label-check cannot be used with --label-name: finding a label's id "
                    "by its name is that check. Nothing was changed."
                )
        project = find_project(args.service)
        if not args.undo:
            if args.skip_label_check:
                labels = [{"id": label_id, "name": None} for label_id in sorted(ids)]
            else:
                labels = choose_labels(look_up_labels(project), ids, args.label_name)
                looked_up = True
        plan = build_plan(project, labels, args.undo)
        code = plan_code(plan)
        print(describe(plan))
        if not plan["steps"]:
            # The files and the container agree with the plan. That is not yet
            # the proxy enforcing it: read what this container has logged.
            started = (project.container.get("State") or {}).get("StartedAt")
            window = ["--since", started] if started else ["--tail", "20000"]
            _, logs, errors = run(
                project.compose("logs", "--no-color", *window, args.service), check=False
            )
            problems, shown = startup_problems(logs + errors, plan)
            if problems:
                raise Stop(
                    "The setting is as asked in the files and in the container, but the "
                    "proxy's log does not confirm it:\n  - "
                    + "\n  - ".join(problems)
                    + "\n"
                    + failure_advice(plan["mode"])
                )
            if shown:
                print("  " + shown)
            return 0
        if not args.apply:
            flags = "".join(
                [
                    " --undo" if args.undo else "",
                    f" --label-ids {plan['value']}" if not args.undo else "",
                    " --skip-label-check" if args.skip_label_check and not args.undo else "",
                    f" --service {args.service}" if args.service != "api-proxy" else "",
                ]
            )
            did = []
            if not args.undo:
                did.append("ran `git fetch` in the checkout, to see what an update would bring")
            if looked_up:
                did.append(
                    "asked Gmail for the label list from inside the running container, a read; "
                    "the proxy's client may renew the stored token on the way, as it does in "
                    "normal running"
                )
            print(
                "\nDRY RUN: no file in the compose project, no setting and no container was changed."
                + (f" (It {' and '.join(did)}.)" if did else "")
                + f"\nTo do exactly this:\n  python3 {sys.argv[0]}{flags} --apply --plan {code}"
            )
            return 0
        if args.plan != code:
            raise Stop(
                f"The plan is now {code}, not {args.plan or '(none given)'}: something changed since the dry run, "
                "or --plan was left out. No file in the compose project and no container was changed. Read the plan above and run again with its code."
            )
        print()
        execute(project, plan, args.wait)
        return 0
    except Stop as stop:
        print(f"\nSTOPPED: {stop}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            "\nSTOPPED: Interrupted. Nothing further was done; what this run did before "
            "that is printed above.",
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
