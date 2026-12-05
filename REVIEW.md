# Reviewing api-proxy

A reviewer's guide: what this repo is, what a change here can break, and what reviews tend to
miss. Read it before reviewing a pull request; `CLAUDE.md` holds the invariants.

## What it is

A FastAPI gateway between AI agents and Brian's Gmail and Google Calendar. An agent holds an API
key. The proxy lets it read, label and draft, blocks every send, and holds the writes that matter
(trash, untrash, calendar changes, a label change that adds or removes TRASH or SPAM) until Brian
approves them, at the console or on the approval page that an ntfy push links to. It is in daily
use, and agent containers can reach its port.

## The threat model

The caller is the adversary. An agent may be prompt-injected, and it holds a valid API key and
can reach the proxy's port. For any change, ask what such a caller, or one with network reach and
no key, can now do that Brian hasn't approved:

- send mail, or trash or delete it;
- change the calendar;
- approve its own request;
- read what it shouldn't;
- learn a secret: a key, the OAuth token, the approval password or its hash.

## What a change here can break

- **The allowlist and `BLOCKED_PATHS`** in `main.py`, which run before routing. Look at path
  normalisation (case, trailing slashes, percent-encoding, doubled slashes), methods, and the order
  of the checks.
- **The confirmation gate.** It is `requires_confirmation()` plus the `operation_type` each handler
  passes, in each mode: default, `--confirm-modify`, `--no-confirm`,
  `APPROVAL_EXEMPT_CALENDARS`, and `APPROVAL_EXEMPT_CREATE_CALENDARS` (creates only, and only
  with a usable event create log). A write labelled as a lesser operation skips the gate; G6 was
  that. Anything passing `is_create=True` other than `create_event` would be the same mistake.
- **The event create log** (`calendar/create_log.py`). It is the operator's only way to find
  events created without a prompt, so look for a create path that skips it, a result line that
  depends on which exceptions a handler catches, and anything that puts a title in the
  ordinary log.
- **The approval page**: its login (session cookie, wrong-password throttle, password hash), the
  `X-Approval-UI` header on approve and reject, and every `/approval/*` route (invariant 5).
- **API-key authentication** (`auth.py`; the keys file is reloaded on every request).
- **Errors** that leak a key, the token, the password or its hash, or mail content (invariant 4).
- **Startup.** A missing or bad setting should shut the part it guards and leave the rest
  running.

## What counts as an interface

- The HTTP routes, their status codes and their error shapes. The email labeller, the assistant's
  tools and calendar-agent depend on them.
- The environment variables and command-line flags.
- The event create log's line format, which is read by hand long after it was written.
- `scripts/rollout_create_exemption.py`, which edits a live host's env file and recreates
  the service: its dry run must edit no file and touch no container (it does run
  `git fetch` in the build checkout), and it must never run a bare `up -d`.
- The approval page's URLs, which pushes link to.
- The password-hash format and `api-proxy-approval-password`.

## What reviews tend to miss

- **Concurrency.** Handlers are async, so throttles, locks and queues see parallel requests.
- **Where the client address comes from:** Docker's NAT, a reverse proxy, `X-Forwarded-For`.
- **Cookies:** `Secure`, `SameSite`, `Path`, expiry. Sessions held in memory end at a restart.
- **Tests that mock the piece that matters.** A pytest-httpx mock can hide a request that never
  happens, or one that happens unasked.
- **Opt-in browser tests.** They (`-m functional`) are left out of the default run and of CI.
- **`tests/test_docs.py`**, which keeps the README's tables in step with the code.

## Running it

```bash
uv run --extra dev pytest -q                              # the suite, without the browser tests
uv run --extra dev pytest -m functional --require-browser -q   # the approval page in Chromium
uv run --extra dev ruff check src/ tests/ && uv run --extra dev ruff format --check src/ tests/
```
