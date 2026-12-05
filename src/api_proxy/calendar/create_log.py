"""The event create log: a record of every calendar event create.

Each create writes two JSON lines to an append-only file
(``Config.event_create_log``): an ``intent`` line before the request goes to
Google and a ``result`` line after it, joined by ``create_id``. The intent
line matters on its own: a request can reach Google and create the event
without any answer coming back, and then the title and times in the intent
line are all there is to find the event by.

The file is separate from the proxy's ordinary log on purpose. It holds event
titles, which the ordinary log never does, and it is meant to be kept and
read long after the ordinary log has rotated away.

The record builders are pure; ``append_record`` and ``CreateRecord`` do the
writing.
"""

import errno
import json
import logging
import os
import uuid
from datetime import UTC, datetime
from pathlib import Path

logger = logging.getLogger(__name__)

# Caller-supplied values are clipped so one request cannot write an unbounded line.
MAX_SUMMARY = 1024
MAX_TIME = 64
MAX_KEY_NAME = 200

OUTCOME_CREATED = "created"  # the backend answered 2xx
OUTCOME_FAILED = "failed"  # the backend refused it (4xx): no event
OUTCOME_UNKNOWN = "unknown"  # no answer, or a server error: the event may exist


def new_create_id() -> str:
    """An id joining one create's intent line to its result line."""
    return uuid.uuid4().hex


def _clip(value, limit: int) -> str | None:
    return value[:limit] if isinstance(value, str) else None


def _timestamp(now: datetime) -> str:
    return now.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def recorded_time(value, zone) -> str | None:
    """
    An event time as the log keeps it: the time, then its zone if one was
    given beside it. A ``dateTime`` with no offset means nothing on its own.
    """
    if not isinstance(value, str):
        return None
    return f"{value} {zone}" if isinstance(zone, str) and zone else value


def intent_record(
    *,
    now: datetime,
    create_id: str,
    calendar_id: str,
    summary,
    start,
    end,
    recurring: bool,
    key_name,
    gate: str,
) -> dict:
    """The line written before the create is sent to the backend."""
    return {
        "ts": _timestamp(now),
        "phase": "intent",
        "create_id": create_id,
        "calendar_id": calendar_id,
        "summary": _clip(summary, MAX_SUMMARY),
        "start": _clip(start, MAX_TIME),
        "end": _clip(end, MAX_TIME),
        "recurring": bool(recurring),
        "key_name": _clip(key_name, MAX_KEY_NAME),
        "gate": gate,
    }


def outcome_for(status: int | None) -> str:
    """
    What a backend status says about whether the event now exists.

    Only a 4xx is a definite no. No answer at all (``None``), a 5xx or
    anything else leaves it open, and is recorded as unknown so the operator
    checks the calendar instead of trusting the line.
    """
    if status is None:
        return OUTCOME_UNKNOWN
    if 200 <= status < 300:
        return OUTCOME_CREATED
    if 400 <= status < 500:
        return OUTCOME_FAILED
    return OUTCOME_UNKNOWN


def result_record(
    *,
    now: datetime,
    create_id: str,
    calendar_id: str,
    status: int | None,
    event_id=None,
    error: str | None = None,
) -> dict:
    """The line written after the backend answered, or failed to."""
    return {
        "ts": _timestamp(now),
        "phase": "result",
        "create_id": create_id,
        "calendar_id": calendar_id,
        "outcome": outcome_for(status),
        "status": status,
        "event_id": _clip(event_id, MAX_SUMMARY),
        "error": error,
    }


def append_record(path: Path, record: dict) -> None:
    """
    Append one record as one JSON line and flush it to disk.

    ``json.dumps`` escapes every control character and, with its default
    ``ensure_ascii``, every non-ASCII one, so a title cannot break out of its
    line. The line goes out in a single ``write`` on an ``O_APPEND``
    descriptor. The file is created readable by its owner only. Raises
    ``OSError`` if it cannot be written, or if only part of the line was taken
    (the part that was written stays in the file).
    """
    line = (json.dumps(record) + "\n").encode("ascii")
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        written = os.write(fd, line)
        if written != len(line):
            # A filling disk can take part of the line and report no error.
            raise OSError(
                errno.ENOSPC, f"short write to the create log ({written} of {len(line)} bytes)"
            )
        os.fsync(fd)
    finally:
        os.close(fd)


def ensure_writable(path: Path) -> None:
    """
    Make sure the log can be appended to, creating it (and its directory) if
    it is not there yet. Writes nothing to an existing file. Raises
    ``OSError`` if the path cannot be used.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.close(fd)


class CreateRecord:
    """
    One create's pair of lines.

    ``begin`` writes the intent line and raises ``OSError`` if it cannot.
    Used as a context manager around the backend call, it then guarantees a
    result line: ``finish`` writes it from the backend's answer, and leaving
    the block without one (an exception, a cancelled request) writes an
    ``unknown`` result naming the exception type.

    A result line that cannot be written is reported in the ordinary log with
    the create id, status and event id, and is otherwise swallowed: by then
    the event exists or does not, and failing the request would not undo it.

    With ``path`` None nothing is written at all.
    """

    def __init__(self, path: Path | None, create_id: str, calendar_id: str):
        self._path = path
        self._create_id = create_id
        self._calendar_id = calendar_id
        self._finished = False

    @classmethod
    def disabled(cls) -> "CreateRecord":
        return cls(None, "", "")

    @classmethod
    def begin(
        cls,
        path: Path,
        *,
        calendar_id: str,
        summary,
        start,
        end,
        recurring: bool,
        key_name,
        gate: str,
    ) -> "CreateRecord":
        create_id = new_create_id()
        append_record(
            path,
            intent_record(
                now=datetime.now(UTC),
                create_id=create_id,
                calendar_id=calendar_id,
                summary=summary,
                start=start,
                end=end,
                recurring=recurring,
                key_name=key_name,
                gate=gate,
            ),
        )
        return cls(path, create_id, calendar_id)

    def finish(self, status: int, body: dict | None) -> None:
        """Record the backend's answer. ``body`` is its parsed JSON object, if any."""
        event_id = body.get("id") if isinstance(body, dict) else None
        self._write_result(status=status, event_id=event_id, error=None)

    def _write_result(self, *, status: int | None, event_id, error: str | None) -> None:
        self._finished = True
        if self._path is None:
            return
        record = result_record(
            now=datetime.now(UTC),
            create_id=self._create_id,
            calendar_id=self._calendar_id,
            status=status,
            event_id=event_id,
            error=error,
        )
        try:
            append_record(self._path, record)
        except OSError as e:
            logger.error(
                "Could not write the result line to the event create log "
                f"({type(e).__name__}): create_id={record['create_id']} "
                f"outcome={record['outcome']} status={record['status']} "
                f"event_id={record['event_id']} error={record['error']}"
            )

    def __enter__(self) -> "CreateRecord":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        if not self._finished:
            self._write_result(
                status=None,
                event_id=None,
                error=exc_type.__name__ if exc_type is not None else "no result recorded",
            )
        return False
