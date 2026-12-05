# API Proxy

A proxy server that enforces capability restrictions between AI agents and backend APIs. The proxy provides fine-grained access control that OAuth scopes cannot—allowing specific operations while blocking others that would be dangerous in agent hands.

## Overview

The proxy currently supports **Gmail** and **Google Calendar** APIs:

- **Gmail**: Allows read operations, label modifications, and draft management but **blocks all email sending capabilities**. This is necessary because Gmail's OAuth scopes don't provide fine-grained control: the `gmail.modify` scope (required for label changes) also grants send permission. The proxy provides the missing capability boundary.

- **Calendar**: Allows full event management (create, read, update, delete). Every event mutation — create, update, patch, delete, and RSVP — requires human confirmation when confirmation is enabled (the default `--confirm-modify` mode); reads never do. Operations that would send invitations to attendees are additionally highlighted in the confirmation prompt.

## Architecture

```
AI Agent (untrusted)
    │
    │ HTTP requests with API key (no backend credentials)
    ▼
api-proxy (this server)
    │
    ├──► Invalid/missing API key → 401 Unauthorized
    │
    ├──► Blocked operations → 403 Forbidden (always)
    │
    ├──► Allowed operations → [Human confirmation if enabled]
    │                              │
    │                              ├── Approved → Forward to backend API
    │                              ├── Rejected → 403 Forbidden
    │                              └── Expired (nobody responded) → 403 confirmation_expired
    │
    │ Backend APIs (with credentials)
    ▼
Backend Services (Gmail, Calendar, etc.)
```

The AI agent never receives backend API credentials. It only knows how to talk to this proxy using its API key. A human operator can optionally review and approve operations before they are forwarded to the backend.

## Quick Start

### Prerequisites

- Python 3.12+
- [uv](https://github.com/astral-sh/uv) package manager
- Google OAuth credentials (see [Google OAuth Setup](#google-oauth-setup))

### Installation

```bash
# Clone the repository
git clone <repository-url>
cd api-proxy

# Install dependencies
uv sync
```

### Create an API Key

```bash
uv run api-proxy-keys create --name "my-agent"
# Output: Created API key 'my-agent': aproxy_a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6
```

Save this key securely—it won't be shown again.

### Start the Server

```bash
# Default mode: confirmation required for modify operations
uv run api-proxy

# Or disable confirmation for testing
uv run api-proxy --no-confirm
```

### Make Your First Request

```bash
curl -X GET "http://localhost:8000/gmail/v1/users/me/labels" \
  -H "Authorization: Bearer aproxy_a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6"
```

## Agent Authentication

Agents must authenticate to the proxy using an API key. This provides:

- **Access control**: Only authorized agents can use the proxy
- **Audit trail**: All requests are associated with a specific API key
- **Revocation**: Compromised or retired agents can be disabled instantly

### API Key Format

API keys are opaque tokens with the prefix `aproxy_` followed by 32 random alphanumeric characters:

```
aproxy_a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6
```

### Authentication Header

Agents include the API key in the `Authorization` header:

```
Authorization: Bearer aproxy_a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6
```

### Key Management CLI

The proxy includes a CLI tool for managing API keys:

```bash
# Create a new API key
uv run api-proxy-keys create --name "email-agent-prod"
# Output: Created API key 'email-agent-prod': aproxy_a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6

# List all API keys
uv run api-proxy-keys list
# Output:
# NAME                 CREATED              LAST USED            ENABLED
# email-agent-prod     2025-01-15 10:30:00  2025-01-20 14:22:00  yes

# Disable an API key (keeps history, but rejects requests)
uv run api-proxy-keys disable --name "email-agent-prod"

# Re-enable a disabled API key
uv run api-proxy-keys enable --name "email-agent-prod"

# Revoke an API key (permanent deletion)
uv run api-proxy-keys revoke --name "email-agent-prod"

# Show details for a specific key
uv run api-proxy-keys show --name "email-agent-prod"
```

### Key Storage

API keys are stored in `api_keys.json` (configurable via `--api-keys-file`):

```json
{
  "keys": {
    "aproxy_a1b2c3d4...": {
      "name": "email-agent-prod",
      "created_at": "2025-01-15T10:30:00Z",
      "last_used_at": "2025-01-20T14:22:00Z",
      "enabled": true
    }
  }
}
```

### Authentication Errors

| Scenario | Status Code | Response |
|----------|-------------|----------|
| Missing `Authorization` header | 401 | `{"error": "auth_error", "message": "Missing Authorization header"}` |
| Invalid format (not `Bearer <key>`) | 401 | `{"error": "auth_error", "message": "Invalid Authorization header format"}` |
| Unknown API key | 401 | `{"error": "auth_error", "message": "Invalid API key"}` |
| Disabled API key | 403 | `{"error": "auth_error", "message": "API key is disabled"}` |

### All Status Codes

| Code | Error Type | Description |
|------|------------|-------------|
| 200 | - | Success |
| 400 | `proxy_error` | Invalid request parameter (userId, message_id, label_id format) |
| 401 | `auth_error` | Missing or invalid API key |
| 403 | `auth_error` | API key is disabled |
| 403 | `forbidden` | Blocked operation (send, drafts, etc.) |
| 403 | `forbidden` | Confirmation rejected by operator |
| 403 | `confirmation_expired` | Confirmation request expired before an operator responded |
| 422 | `proxy_error` | Request validation failed (malformed JSON, missing fields) |
| 502 | `backend_error` | Backend unreachable or authentication failed |
| 4xx/5xx | `backend_error` | Error passed through from Gmail API |

### Error Response Format

All errors follow this structure:

```json
{
  "error": "error_type",
  "message": "Human-readable description"
}
```

Backend errors from Gmail include additional details:

```json
{
  "error": "backend_error",
  "message": "Backend API error",
  "details": { ... }
}
```

## Google OAuth Setup

### 1. Create a Google Cloud Project

1. Go to [Google Cloud Console](https://console.cloud.google.com/)
2. Create a new project or select an existing one
3. Enable the Gmail API:
   - Go to "APIs & Services" → "Library"
   - Search for "Gmail API"
   - Click "Enable"

### 2. Create OAuth Credentials

1. Go to "APIs & Services" → "Credentials"
2. Click "Create Credentials" → "OAuth client ID"
3. Select "Desktop application" as the application type
4. Download the credentials JSON file

### 3. Generate token.json

Use the included helper script to generate `token.json`:

```bash
# If using uv (recommended)
uv run python scripts/generate_token.py --credentials credentials.json

# Or with pip
pip install google-auth-oauthlib
python scripts/generate_token.py --credentials credentials.json
```

The script will:
1. Open a browser window for Google authentication
2. Request the `gmail.modify` scope
3. Save the token with restricted permissions (600)

**Options:**

| Option | Default | Description |
|--------|---------|-------------|
| `--credentials`, `-c` | `credentials.json` | Path to OAuth client credentials |
| `--output`, `-o` | `token.json` | Path for output token file |

**Example with custom paths:**

```bash
python scripts/generate_token.py \
  --credentials ~/Downloads/client_secret.json \
  --output ~/.config/api-proxy/token.json
```

## Gmail API Reference

### Read Operations

#### List Messages

`GET /gmail/v1/users/{userId}/messages`

List messages in the user's mailbox.

**Query Parameters:**
- `maxResults` (int): Maximum number of messages to return
- `pageToken` (string): Page token for pagination
- `q` (string): Gmail search query (e.g., `is:unread`)
- `labelIds` (list): Filter by label IDs
- `includeSpamTrash` (bool): Include spam and trash

**Example:**
```bash
curl -X GET "http://localhost:8000/gmail/v1/users/me/messages?maxResults=10&q=is:unread" \
  -H "Authorization: Bearer aproxy_..."
```

#### Get Message

`GET /gmail/v1/users/{userId}/messages/{id}`

Get a specific message by ID.

**Query Parameters:**
- `format` (string): `full`, `metadata`, `minimal`, or `raw`
- `metadataHeaders` (list): Headers to include when format is `metadata`

**Example:**
```bash
curl -X GET "http://localhost:8000/gmail/v1/users/me/messages/18d5a1b2c3d4e5f6?format=metadata" \
  -H "Authorization: Bearer aproxy_..."
```

#### Get Thread

`GET /gmail/v1/users/{userId}/threads/{id}`

Get a specific thread by ID, including all messages in the thread.

**Query Parameters:**
- `format` (string): `full`, `metadata`, or `minimal`
- `metadataHeaders` (list): Headers to include when format is `metadata`

**Example:**
```bash
curl -X GET "http://localhost:8000/gmail/v1/users/me/threads/18d5a1b2c3d4e5f6?format=full" \
  -H "Authorization: Bearer aproxy_..."
```

#### List Labels

`GET /gmail/v1/users/{userId}/labels`

List all labels in the user's mailbox.

**Example:**
```bash
curl -X GET "http://localhost:8000/gmail/v1/users/me/labels" \
  -H "Authorization: Bearer aproxy_..."
```

#### Get Label

`GET /gmail/v1/users/{userId}/labels/{id}`

Get a specific label by ID.

**Example:**
```bash
curl -X GET "http://localhost:8000/gmail/v1/users/me/labels/INBOX" \
  -H "Authorization: Bearer aproxy_..."
```

### Modify Operations

#### Modify Message Labels

`POST /gmail/v1/users/{userId}/messages/{id}/modify`

Add or remove labels from a message.

**Approval:** in the default `--confirm-modify` mode a label change runs without a
prompt, except one that adds or removes the system label `TRASH` or `SPAM` (in any
case). Adding either is trashing by another name, so it waits for the operator as
`.../trash` does; removing either waits as `.../untrash` does. `--confirm-all`
prompts for every label change and `--no-confirm` for none.

Each label ID must have the form Gmail's IDs have (letters, digits, `_` and `-`:
`TRASH`, `CATEGORY_SOCIAL`, `Label_12`); any other is refused with 400 before
anything is asked or sent.

**Request Body:**
```json
{
  "addLabelIds": ["STARRED", "IMPORTANT"],
  "removeLabelIds": ["UNREAD"]
}
```

**Example:**
```bash
curl -X POST "http://localhost:8000/gmail/v1/users/me/messages/18d5a1b2c3d4e5f6/modify" \
  -H "Authorization: Bearer aproxy_..." \
  -H "Content-Type: application/json" \
  -d '{"addLabelIds": ["STARRED"], "removeLabelIds": ["UNREAD"]}'
```

#### Trash Message

`POST /gmail/v1/users/{userId}/messages/{id}/trash`

Move a message to trash.

**Example:**
```bash
curl -X POST "http://localhost:8000/gmail/v1/users/me/messages/18d5a1b2c3d4e5f6/trash" \
  -H "Authorization: Bearer aproxy_..."
```

#### Untrash Message

`POST /gmail/v1/users/{userId}/messages/{id}/untrash`

Remove a message from trash.

**Example:**
```bash
curl -X POST "http://localhost:8000/gmail/v1/users/me/messages/18d5a1b2c3d4e5f6/untrash" \
  -H "Authorization: Bearer aproxy_..."
```

### Draft Operations

#### List Drafts

`GET /gmail/v1/users/{userId}/drafts`

List drafts in the user's mailbox.

**Query Parameters:**
- `maxResults` (int): Maximum number of drafts to return
- `pageToken` (string): Page token for pagination
- `q` (string): Gmail search query

**Example:**
```bash
curl "http://localhost:8000/gmail/v1/users/me/drafts?maxResults=10" \
  -H "Authorization: Bearer aproxy_..."
```

#### Get Draft

`GET /gmail/v1/users/{userId}/drafts/{id}`

Get a specific draft by ID.

**Query Parameters:**
- `format` (string): Response format (`full`, `metadata`, `minimal`, `raw`)

**Example:**
```bash
curl "http://localhost:8000/gmail/v1/users/me/drafts/r1234567890" \
  -H "Authorization: Bearer aproxy_..."
```

#### Create Draft

`POST /gmail/v1/users/{userId}/drafts`

Create a new draft with a base64url-encoded RFC 2822 message. The optional
`threadId` attaches the draft to an existing Gmail conversation (reply
threading); without it, Gmail places the draft in a fresh thread.

The proxy validates the body before contacting Gmail:

- `threadId` must be a string of ASCII letters, digits, `_`, or `-` (no
  whitespace, newlines, or other characters anywhere in the value); strings
  that don't qualify are rejected with a 400 `proxy_error`. A bare JSON
  integer is also accepted and coerced to a string, and JSON `null` is
  treated as absent; any other non-string value (boolean, float, array,
  object) is rejected with a 422 `proxy_error`.
- Unknown fields are rejected with a 422 `proxy_error` naming the offending
  field, so a misspelled or misplaced `threadId` (e.g. `thread_id`, or
  `threadId` outside `message`) fails loudly instead of silently detaching
  the draft from its conversation.
- Output-only fields of the canonical Draft resource (`id`, plus
  `message.id`, `message.labelIds`, `message.snippet`, `message.historyId`,
  `message.internalDate`, and `message.sizeEstimate`) are accepted and
  ignored, so a `drafts.get(format="raw")` → modify → update round trip
  works; only `message.raw` and `message.threadId` are forwarded to Gmail.

For Gmail to actually thread the draft, the raw message itself must qualify
as a reply per [Gmail's threading rules](https://developers.google.com/gmail/api/guides/threads):
its `Subject` must match the thread's subject, and its `References` and
`In-Reply-To` headers must reference the message being replied to. A
`threadId` alone is not sufficient—if the raw message lacks these headers,
Gmail may reject the request with a 400 `backend_error` or ignore the
threading.

**Request Body:**
```json
{
  "message": {
    "raw": "base64url-encoded-RFC-2822-message",
    "threadId": "optional-gmail-thread-id"
  }
}
```

**Example:**
```bash
curl -X POST "http://localhost:8000/gmail/v1/users/me/drafts" \
  -H "Authorization: Bearer aproxy_..." \
  -H "Content-Type: application/json" \
  -d '{"message": {"raw": "dGVzdA=="}}'
```

#### Update Draft

`PUT /gmail/v1/users/{userId}/drafts/{id}`

Replace an existing draft's message content. The optional `threadId` keeps
or sets the draft's Gmail conversation; the update replaces the whole
message resource, so omitting it detaches a previously threaded draft.
The same `threadId` validation and threading-header requirements as
[Create Draft](#create-draft) apply.

**Request Body:**
```json
{
  "message": {
    "raw": "base64url-encoded-RFC-2822-message",
    "threadId": "optional-gmail-thread-id"
  }
}
```

**Example:**
```bash
curl -X PUT "http://localhost:8000/gmail/v1/users/me/drafts/r1234567890" \
  -H "Authorization: Bearer aproxy_..." \
  -H "Content-Type: application/json" \
  -d '{"message": {"raw": "dGVzdA=="}}'
```

#### Delete Draft

`DELETE /gmail/v1/users/{userId}/drafts/{id}`

Permanently delete a draft. Returns `204 No Content` on success.

**Example:**
```bash
curl -X DELETE "http://localhost:8000/gmail/v1/users/me/drafts/r1234567890" \
  -H "Authorization: Bearer aproxy_..."
```

## Calendar API Reference

### Read Operations

#### List Calendars

`GET /calendar/v3/users/me/calendarList`

List all calendars for the authenticated user.

**Query Parameters:**
- `maxResults` (int): Maximum number of calendars to return
- `pageToken` (string): Page token for pagination
- `showDeleted` (bool): Include deleted calendars
- `showHidden` (bool): Include hidden calendars

**Example:**
```bash
curl -X GET "http://localhost:8000/calendar/v3/users/me/calendarList" \
  -H "Authorization: Bearer aproxy_..."
```

#### Get Calendar

`GET /calendar/v3/calendars/{calendarId}`

Get metadata for a specific calendar.

**Example:**
```bash
curl -X GET "http://localhost:8000/calendar/v3/calendars/primary" \
  -H "Authorization: Bearer aproxy_..."
```

#### List Events

`GET /calendar/v3/calendars/{calendarId}/events`

List events in a calendar.

**Query Parameters:**
- `maxResults` (int): Maximum number of events to return
- `pageToken` (string): Page token for pagination
- `timeMin` (string): Lower bound (RFC3339 timestamp) for event start time
- `timeMax` (string): Upper bound (RFC3339 timestamp) for event start time
- `q` (string): Free text search terms
- `singleEvents` (bool): Expand recurring events into instances
- `orderBy` (string): Order by `startTime` or `updated`
- `showDeleted` (bool): Include deleted events
- `updatedMin` (string): Lower bound for event update time
- `syncToken` (string): Token for incremental sync

**Example:**
```bash
curl -X GET "http://localhost:8000/calendar/v3/calendars/primary/events?timeMin=2025-01-01T00:00:00Z&maxResults=10" \
  -H "Authorization: Bearer aproxy_..."
```

#### Get Event

`GET /calendar/v3/calendars/{calendarId}/events/{eventId}`

Get a specific event by ID.

**Query Parameters:**
- `timeZone` (string): Time zone for the response

**Example:**
```bash
curl -X GET "http://localhost:8000/calendar/v3/calendars/primary/events/abc123def456" \
  -H "Authorization: Bearer aproxy_..."
```

### Modify Operations

#### Create Event

`POST /calendar/v3/calendars/{calendarId}/events`

Create a new event in a calendar. Like every event mutation, this requires
operator confirmation when the proxy runs in `--confirm-modify` (default) or
`--confirm-all` mode, regardless of `sendUpdates`. When `sendUpdates` is
`all` or `externalOnly` the confirmation prompt additionally flags that
invitations would be sent.

**Query Parameters:**
- `sendUpdates` (string): Whether to send notifications (`all`, `externalOnly`, `none`)
- `conferenceDataVersion` (int): Version of conference data (0 or 1)

**Request Body:**
```json
{
  "summary": "Meeting with team",
  "description": "Weekly sync",
  "start": {
    "dateTime": "2025-01-20T10:00:00-05:00",
    "timeZone": "America/New_York"
  },
  "end": {
    "dateTime": "2025-01-20T11:00:00-05:00",
    "timeZone": "America/New_York"
  },
  "attendees": [
    {"email": "colleague@example.com"}
  ]
}
```

**Example:**
```bash
curl -X POST "http://localhost:8000/calendar/v3/calendars/primary/events" \
  -H "Authorization: Bearer aproxy_..." \
  -H "Content-Type: application/json" \
  -d '{"summary": "Meeting", "start": {"dateTime": "2025-01-20T10:00:00Z"}, "end": {"dateTime": "2025-01-20T11:00:00Z"}}'
```

#### Update Event (Full)

`PUT /calendar/v3/calendars/{calendarId}/events/{eventId}`

Replace an event entirely. Requires operator confirmation in
`--confirm-modify` (default) and `--confirm-all` modes, regardless of
`sendUpdates`.

**Query Parameters:**
- `sendUpdates` (string): Whether to send notifications (`all`, `externalOnly`, `none`)
- `conferenceDataVersion` (int): Version of conference data (0 or 1)

**Example:**
```bash
curl -X PUT "http://localhost:8000/calendar/v3/calendars/primary/events/abc123" \
  -H "Authorization: Bearer aproxy_..." \
  -H "Content-Type: application/json" \
  -d '{"summary": "Updated Meeting", "start": {"dateTime": "2025-01-20T14:00:00Z"}, "end": {"dateTime": "2025-01-20T15:00:00Z"}}'
```

#### Update Event (Partial)

`PATCH /calendar/v3/calendars/{calendarId}/events/{eventId}`

Partially update an event. Requires operator confirmation in
`--confirm-modify` (default) and `--confirm-all` modes, regardless of
`sendUpdates`.

**Query Parameters:**
- `sendUpdates` (string): Whether to send notifications (`all`, `externalOnly`, `none`)
- `conferenceDataVersion` (int): Version of conference data (0 or 1)

**Example:**
```bash
curl -X PATCH "http://localhost:8000/calendar/v3/calendars/primary/events/abc123" \
  -H "Authorization: Bearer aproxy_..." \
  -H "Content-Type: application/json" \
  -d '{"summary": "Renamed Meeting"}'
```

#### Delete Event

`DELETE /calendar/v3/calendars/{calendarId}/events/{eventId}`

Delete an event. This operation always requires confirmation.

**Query Parameters:**
- `sendUpdates` (string): Whether to send cancellation notifications (`all`, `externalOnly`, `none`)

**Example:**
```bash
curl -X DELETE "http://localhost:8000/calendar/v3/calendars/primary/events/abc123" \
  -H "Authorization: Bearer aproxy_..."
```

#### Respond to Event (RSVP)

`POST /calendar/v3/calendars/{calendarId}/events/{eventId}/respond`

RSVP to an event by setting **only your own** response status. Unlike `PUT`/`PATCH`,
the request body carries no attendee list — just a `responseStatus`. The proxy
resolves the caller's own attendee entry by fetching the authenticated account's
email address (via `GET /calendars/primary`) and matching it, case-insensitively,
against the event's attendee list. It deliberately does **not** trust the Calendar
API's `self` flag, which on a shared or delegated calendar marks the owner of that
calendar copy rather than the person actually making the request. The PATCH sent to
the backend carries only that single attendee entry plus `attendeesOmitted: true`,
so the Calendar API updates just the caller's response and never has to read back
or rewrite the rest of the guest list. `sendUpdates=none` is still forced, so **no
invitations or notifications are ever sent**. This is why RSVP is allowed even
though the generic create/update/patch routes reject any request containing
attendees: the attendee list sent to the backend is built server-side and the
caller can never add, remove, or alter other guests.

Like other modifying operations, this request is subject to confirmation when the
proxy runs in `--confirm-modify` (default) or `--confirm-all` mode; the operator
prompt shows the event and the RSVP response being set.

If the caller's email isn't found among the event's attendees, the proxy returns
`400 Bad Request` without writing anything to the backend (the event and the
caller's identity are still read from it). Requests with an invalid
`responseStatus` (anything other than `accepted`, `declined`, or `tentative`) fail
validation and return `422 Unprocessable Entity` before any backend calls are made.

**Request Body:**
- `responseStatus` (string, required): one of `accepted`, `declined`, `tentative`

**Example:**
```bash
curl -X POST "http://localhost:8000/calendar/v3/calendars/primary/events/abc123/respond" \
  -H "Authorization: Bearer aproxy_..." \
  -H "Content-Type: application/json" \
  -d '{"responseStatus": "accepted"}'
```

## Security Model

### Two-Layer Security

1. **API Key Authentication**: Validates that the caller is an authorized agent
2. **Operation Restrictions**: Enforces allowlist of permitted operations

### Allowlist Approach

The proxy uses an **allowlist** approach: only explicitly allowed operations are permitted. Any endpoint not on the allowlist returns `403 Forbidden`.

### Allowed Operations

**Gmail:**

| Method | Endpoint | Purpose |
|--------|----------|---------|
| `GET` | `/gmail/v1/users/{userId}/messages` | List messages |
| `GET` | `/gmail/v1/users/{userId}/messages/{id}` | Get message |
| `GET` | `/gmail/v1/users/{userId}/threads/{id}` | Get thread |
| `GET` | `/gmail/v1/users/{userId}/labels` | List labels |
| `GET` | `/gmail/v1/users/{userId}/labels/{id}` | Get label |
| `POST` | `/gmail/v1/users/{userId}/messages/{id}/modify` | Modify labels |
| `POST` | `/gmail/v1/users/{userId}/messages/{id}/trash` | Trash message |
| `POST` | `/gmail/v1/users/{userId}/messages/{id}/untrash` | Untrash message |
| `GET` | `/gmail/v1/users/{userId}/drafts` | List drafts |
| `GET` | `/gmail/v1/users/{userId}/drafts/{id}` | Get draft |
| `POST` | `/gmail/v1/users/{userId}/drafts` | Create draft |
| `PUT` | `/gmail/v1/users/{userId}/drafts/{id}` | Update draft |
| `DELETE` | `/gmail/v1/users/{userId}/drafts/{id}` | Delete draft |

**Calendar:**

| Method | Endpoint | Purpose |
|--------|----------|---------|
| `GET` | `/calendar/v3/users/me/calendarList` | List calendars |
| `GET` | `/calendar/v3/calendars/{calendarId}` | Get calendar |
| `GET` | `/calendar/v3/calendars/{calendarId}/events` | List events |
| `GET` | `/calendar/v3/calendars/{calendarId}/events/{eventId}` | Get event |
| `POST` | `/calendar/v3/calendars/{calendarId}/events` | Create event |
| `PUT` | `/calendar/v3/calendars/{calendarId}/events/{eventId}` | Update event (full) |
| `PATCH` | `/calendar/v3/calendars/{calendarId}/events/{eventId}` | Update event (partial) |
| `DELETE` | `/calendar/v3/calendars/{calendarId}/events/{eventId}` | Delete event |
| `POST` | `/calendar/v3/calendars/{calendarId}/events/{eventId}/respond` | RSVP (own status only, no notifications) |

### Blocked Operations (Critical)

These operations are **ALWAYS** blocked, regardless of confirmation settings:

| Method | Endpoint | Reason |
|--------|----------|--------|
| `POST` | `/gmail/v1/users/{userId}/messages/send` | Send email |
| `POST` | `/gmail/v1/users/{userId}/drafts/send` | Send draft |
| `POST` | `/gmail/v1/users/{userId}/messages/import` | Import message |
| `POST` | `/gmail/v1/users/{userId}/messages/insert` | Insert message |

### Credential Protection

- Google OAuth credentials are stored server-side only
- Agents never receive backend credentials
- API keys are stored separately from OAuth tokens
- Credentials are automatically refreshed when needed

## Human-in-the-Loop Confirmation

The proxy supports optional human confirmation before forwarding requests.

### Confirmation Modes

| Option | Behavior |
|--------|----------|
| `--confirm-all` | Require confirmation for ALL requests (read and modify) |
| `--confirm-modify` | Require confirmation only for modify operations (default) |
| `--no-confirm` | No confirmation required for any operations |

These options are mutually exclusive.

### Confirmation Prompt

When confirmation is required, the operator sees:

```
[CONFIRM] POST /gmail/v1/users/me/messages/abc123/modify
  Add labels: STARRED
  Remove labels: UNREAD
Allow this request? [y/N]:
```

Draft create/update prompts include the thread the draft attaches to, so the
operator can distinguish a fresh-thread draft from one that attaches content
to an existing conversation:

```
[CONFIRM] POST /gmail/v1/users/me/drafts
  Thread: 18d5a1b2c3d4e5f6 (attaches to existing conversation)
Allow this request? [y/N]:
```

- Enter `y` or `Y` to approve and forward the request
- Enter `n`, `N`, or just press Enter to reject (returns 403 `forbidden`,
  "Request rejected by operator", to the caller)
- If nobody responds within the confirmation timeout, the request **expires**
  (returns 403 with `{"error": "confirmation_expired", "message":
  "Confirmation request expired before an operator responded"}`). An expiry
  is deliberately distinguishable from a rejection: a rejection means a human
  said no (don't retry), an expiry means nobody ever saw the prompt
  (retrying later is reasonable).

### Important Notes

- Blocked operations are **NEVER** subject to confirmation—they are always rejected
- Confirmation prompts are synchronous—only one pending at a time
- Default timeout is 5 minutes (configurable via `--confirmation-timeout`)

### Approval-Exempt Calendars

A calendar can be designated as agent-owned so that event writes on it skip
the confirmation gate while every other calendar keeps it. Set
`APPROVAL_EXEMPT_CALENDARS` (or `--approval-exempt-calendars`) to a
comma-separated list of calendar ids:

```bash
APPROVAL_EXEMPT_CALENDARS="c_dee6…bf@group.calendar.google.com" uv run api-proxy --web-confirm
```

This is proxy deployment configuration, deliberately outside the calling
agent's reach: an agent can only widen its own write scope by asking an
operator to change this setting.

What it does, and what it leaves alone:

- **Covered:** `POST`, `PUT`, `PATCH` and `DELETE` on
  `/calendar/v3/calendars/{calendarId}/events…` when `{calendarId}` is in the
  list. These run without a confirmation prompt in both `--confirm-modify` and
  `--confirm-all` mode.
- **Not covered:** writes to any calendar not in the list (they queue exactly
  as before); reads, which in `--confirm-all` mode are still confirmed even on
  an exempt calendar; the RSVP endpoint (`…/respond`), which stays gated
  on every calendar because a response is visible to the event's organizer;
  and writes that would notify attendees — a `PUT`, `PATCH` or `DELETE` with
  `sendUpdates=all` or `sendUpdates=externalOnly` still queues, because the
  backend would email the event's existing attendees.
- **Matching is exact-string equality** on the calendar id as it appears in
  the request path after URL decoding — so `…%40group.calendar.google.com`
  and `…@group.calendar.google.com` are the same id. There is no substring,
  prefix or case-insensitive matching: an id that merely contains an exempt
  id, or differs from one only in case, is not exempt. Entries in the setting
  itself are taken verbatim, so write them with a plain `@`, not `%40` — a
  `%40` entry pasted from a URL will never match.
- Unset, empty or whitespace-only means no exemptions. Entries are trimmed
  and empty entries are ignored.
- **Every bypassed write is logged** at INFO with the method, path, calendar
  id and API key name, e.g.
  `Approval bypassed for exempt calendar: POST /calendars/<id>/events calendar_id=<id> (key: calendar-agent)`.
  The resolved list is also logged once at startup. In `--no-confirm` mode
  nothing is gated, so no bypass line is written.

If the setting is misread or missing, the failure direction is the previous
behaviour: everything queues for approval.

### Create-Only Exemption and the Event Create Log

`APPROVAL_EXEMPT_CALENDARS` above exempts every write on a calendar. For a
calendar where only *adding* events should go unprompted, list it in
`APPROVAL_EXEMPT_CREATE_CALENDARS` (or `--approval-exempt-create-calendars`)
instead. The same exact-match rule applies to the ids.

```bash
APPROVAL_EXEMPT_CREATE_CALENDARS="primary" \
  uv run api-proxy --web-confirm --event-create-log logs/event-creates.jsonl
```

- **Covered:** `POST /calendar/v3/calendars/{calendarId}/events` on a listed
  calendar, in `--confirm-modify` and `--confirm-all` mode.
- **Not covered, on the same calendar:** `PUT`, `PATCH`, `DELETE` and the RSVP
  endpoint (`…/respond`) wait for approval as on any other calendar. An edit or
  a delete destroys something a log line cannot give back; a create can be
  found and removed. A create with `sendUpdates=all` or `externalOnly` also
  waits, and a create with attendees is refused outright, as everywhere.
- **It works only together with the create log.** With no usable
  `--event-create-log` the list does nothing: creates wait for approval, and
  the proxy logs an ERROR at startup saying so. A log path that cannot be
  written at startup counts as no log.
- The two lists are independent. A calendar in both is fully exempt.

**The event create log** (`--event-create-log` / `EVENT_CREATE_LOG`) is an
append-only JSON-lines file that records event creates on **every** calendar,
however they got past the gate. It is on whenever the path is set, with or
without any exemption. Each create writes two lines joined by `create_id`:

```json
{"ts": "2031-03-01T12:30:45Z", "phase": "intent", "create_id": "5f0c…", "calendar_id": "primary", "summary": "Synthetic planning block", "start": "2031-03-04T14:00:00-05:00", "end": "2031-03-04T15:00:00-05:00", "recurring": false, "key_name": "calendar-agent", "gate": "exempt_create"}
{"ts": "2031-03-01T12:30:46Z", "phase": "result", "create_id": "5f0c…", "calendar_id": "primary", "outcome": "created", "status": 200, "event_id": "evt900001", "error": null}
```

- The `intent` line is written, and flushed to disk, before the request goes
  to Google. `gate` says how the create got through: `exempt_create` (this
  setting), `exempt_calendar` (`APPROVAL_EXEMPT_CALENDARS`), `approved` (the
  operator approved it) or `not_required` (`--no-confirm`).
- The `result` line's `outcome` is `created` (Google answered 2xx; `event_id`
  is the event to delete), `failed` (Google refused it with a 4xx: there is no
  event) or `unknown` (no answer, a timeout, or a server error: **the event
  may exist** even though no id came back, so look for it on the calendar by
  the title and times in the `intent` line). `error` names the kind of failure
  when no answer came back, and is `null` when Google answered.
- An `intent` line with no `result` line after it means the proxy stopped in
  between, or the line was written but could not be flushed to disk. In that
  second case a create with `gate: exempt_create` was refused with `503` and
  not sent, and a create with any other gate went ahead. Treat it as `unknown`.
- A request rejected or expired at the gate, or refused for attendees, writes
  nothing.
- The file holds event titles and times, which the ordinary log does not. It
  is created readable by its owner only. Descriptions and locations are not
  recorded. Titles are cut at 1024 characters. A time sent with a `timeZone`
  beside it is recorded as the time, a space, then the zone.
- **If the log cannot be written when a create arrives:** a create that
  skipped the gate through `APPROVAL_EXEMPT_CREATE_CALENDARS` is refused with
  `503` and nothing is sent to Google. Any other create goes ahead unrecorded
  and the proxy logs an ERROR. That includes a create on a calendar in
  `APPROVAL_EXEMPT_CALENDARS`, which also skips the gate: only the create-only
  exemption is tied to the record. If only the `result` line cannot be written,
  the caller still gets its answer and the ordinary log carries the event id.
- Nothing rotates or trims the file. A create writes two lines, a few hundred
  bytes together for an ordinary title. A line holds up to 1024 characters of
  title and 64 of each time, each written as up to 12 bytes, and the calendar
  id at whatever length it was sent, so a caller with a key can make a line of
  14 KB and more; nothing limits how many creates it sends.

In the Docker image the log is `/app/logs/event-creates.jsonl`, beside the
proxy log. Mount `/app/logs` from the host, or the record is lost whenever the
container is recreated. `scripts/rollout_create_exemption.py` adds the setting
on a Docker host and checks that mount first. Run with no arguments it lists
the calendar ids recent creates used; with `--calendars ID` it prints what it
would change. Until given `--apply` and the plan code it edits no file and
touches no container; it does run `git fetch` in the checkout the image is
built from.

Name the calendar exactly as callers send it. `primary` and the account's
address reach the same calendar but are different ids here, so a list holding
one does not exempt a request that uses the other.

To find what an agent added without approval, read the `intent` lines whose
`gate` is `exempt_create` or `exempt_calendar` and match each to its `result`
line:

```bash
grep -E '"gate": "exempt_(create|calendar)"' logs/event-creates.jsonl
grep '"phase": "result"' logs/event-creates.jsonl | grep -v '"outcome": "failed"'
```

### Confirmation Timeouts and Client Timeouts

The confirmation window must stay **strictly shorter** than the mutation
timeout of every client calling the proxy. If a client gives up before the
operator decides, the outcome becomes undeliverable — worst case, the
operator approves after the client has disconnected and the mutation
executes unobserved. calendar-agent calls all mutating routes with a
client-side timeout of `PROXY_CONFIRM_TIMEOUT` (default **330s**), chosen to
exceed this server's `confirmation_timeout` (default **300s**). Nothing
enforces that inequality across repositories, so **raising
`--confirmation-timeout` requires raising every client's mutation timeout
first** (see also the comment on `confirmation_timeout` in
`src/api_proxy/config.py`).

### Web-Based Confirmation

For containerized deployments where console stdin is unavailable, the proxy supports a web-based approval UI.

```bash
uv run api-proxy --web-confirm --confirm-modify
```

This starts a web UI at `http://localhost:8000/approval/` where operators, once logged in (see [Logging In to the Approval Page](#logging-in-to-the-approval-page)), can view pending requests and approve or reject them.

**Features:**
- Real-time updates via Server-Sent Events (SSE)
- FIFO queue of pending requests
- Keyboard shortcuts (`Y` to approve, `N` to reject first item)
- Full request details (method, path, labels, event info)

**Architecture:**
```
AI Agent → HTTP Request
    │
    ▼
[Confirmation Required?]
    │
    YES → Request added to queue
    │     │
    │     ▼
    │     Web UI shows pending request
    │     │
    │     ▼
    │     Operator clicks Approve/Reject
    │     │
    │     ▼
    │     Original request continues (or 403)
    │
    NO → Forward immediately
```

### Logging In to the Approval Page

The approval page and its API need a login. Without one, `GET /approval/` answers
401 with a password form and every `/approval/api/...` route answers 401. An API
key for the proxy's Gmail and Calendar routes is not a login, so an agent that
calls the proxy cannot approve its own gated request.

**Setting the password.** Run `uv run api-proxy-approval-password`. It prompts for
the password twice without echoing it and prints one line,
`APPROVAL_PASSWORD_HASH=scrypt:...`. Put that line in the proxy's environment and
restart the proxy. The proxy is given this scrypt hash, not the password, and
the hash has no `$`, so a compose `.env` file keeps it intact. The command refuses
fewer than 12 characters; a password manager's generated password is best.

If `APPROVAL_PASSWORD_HASH` is unset or malformed, the proxy still starts and serves
its Gmail and Calendar routes, logs an ERROR at startup, and the approval page
answers 503 to everyone. A gated request then cannot be approved and expires.

**Checking it after a deploy.** From a machine that is not logged in, such as the
agent's container:

```bash
curl -s -o /dev/null -w '%{http_code}\n' http://<proxy>:8000/approval/api/queue
```

`401` means the login is on. `503` means the hash didn't take (the startup log
names `APPROVAL_PASSWORD_HASH`). `404` means the proxy runs without `--web-confirm`.
`000` means no connection. `200` means the page is open: stop and revert.

**Undoing it.** The login came in with the gate on TRASH and SPAM label changes
(see Modify Message Labels). Going back to a build without them reopens the approval
page to any caller that can reach the proxy, which can then approve its own gated
requests, and lets a label change trash mail with no prompt. There is nothing to
migrate, and the `APPROVAL_PASSWORD_HASH` line can stay, since such a build ignores it.

**Logging in.** Open the page, or tap the "Review" button of an ntfy push, and
enter the password. After a login from a push the page opens at the request the
push linked to. The login is a cookie that lasts 30 days, or until the proxy
restarts: a restart ends every login, which is also how to log every device out
(after losing a phone, say). The cookie is `HttpOnly` and `SameSite=Lax`, scoped to
`/approval`, and marked `Secure` when `--external-base-url` starts with `https://`.
Over plain http a browser drops a `Secure` cookie, so it is not marked there.

A login works only from the address the proxy saw it made from. A browser sends the
cookie to every port on the page's hostname, so another listener there could receive
it; from another address the proxy refuses it. Where the proxy sees every caller at
one address (behind a reverse proxy, say), this tells no one apart. Serving the page on a hostname where nothing else
listens keeps the cookie from other listeners at all. If the address the proxy sees
for your phone changes (another network, say), log in again.

**Wrong passwords.** Logins from an address are refused (429) while five of its
attempts in the last 15 minutes failed, so a caller that keeps failing from that
address keeps it blocked; the log names the address on each refused or failed
attempt. A login already made keeps working. Attempts posted by a page on another
site are counted apart from the page's own: a browser names the posting page in the
`Origin` header, and only the external base URL's origin (or, without one, the
address the request was sent to) counts as the page's. So a page on another site,
open in your browser, can use up only its own attempts, not the page's. The header
never refuses a login, since a proxy in front can make the page's own form look
foreign (by rewriting `Host`, or with a no-referrer policy); such a login is just
counted with the other site's. A page reached under a name it rebinds to the
proxy's address is counted apart as well when `--external-base-url` is set.

**Approve and reject** also need the header `X-Approval-UI: 1`, which the page's
own script sends. A request without it, such as one made by a form on another
site through a logged-in browser, is refused with 403.

### Approval Notifications (ntfy)

In web-confirmation mode the proxy can push a phone/desktop notification via
[ntfy](https://ntfy.sh) whenever a request enters the approval queue, so an
operator learns about it even when the dashboard isn't open. Without a
notification, an unseen request simply expires after `--confirmation-timeout`
(default 5 minutes) and the caller is told it expired.

Notifications are enabled by setting the `NTFY_TOKEN` environment variable
(the bearer token for the ntfy topic; it is never logged or echoed). When
`NTFY_TOKEN` is unset, notifications are disabled cleanly (logged once at
startup of the first request, not per request). The topic URL defaults to
`https://ntfy.robergb.net/alerts-agent` and can be changed with `--ntfy-url`.

Each queued request sends one high-priority notification containing:

- **Title**: what is being approved (e.g. `Approval needed: Delete event: Team Sync`)
- **Body**: the method and resource, the exact expiry deadline, and what
  happens on no action (the request expires; the caller is told it expired,
  not that it was rejected)
- **A "Review" action button** deep-linking to the request on the dashboard
  (`/approval/#<request_id>`). Set `--external-base-url` to the proxy's
  externally reachable URL so the link works from a phone; it defaults to
  `http://HOST:PORT`.

When the request is resolved — approved, rejected, or expired — a short
low-priority follow-up is sent so a stale notification isn't acted on.

Notifications are strictly best-effort: sends are fire-and-forget with a
short timeout, and an ntfy outage can never fail, block, or delay the
approval flow. For privacy, notification titles and bodies never contain
third-party personal data — attendee names/emails and message senders are
deliberately excluded ("Delete event: <summary>" style only), since ntfy
messages are cached server-side and mirrored to every subscribed device.
Console-mode confirmations do not notify: the dashboard the notification
links to isn't mounted in console mode, and the prompt is already in front
of the operator at the terminal.

## Approval UI API Reference

These internal endpoints power the web-based approval UI. Each needs a login, the
session cookie set by `POST /approval/login` (see
[Logging In to the Approval Page](#logging-in-to-the-approval-page)). Without one they
answer `401`; with no usable `APPROVAL_PASSWORD_HASH` they answer `503`.

### Log In

`POST /approval/login`

Form-encoded body (at most 4 KB): `password`, and optionally `next`, a request id
to open after the login.

**Responses:**
- `303` to `/approval/` (or `/approval/#<next>`) with the session cookie: the password was right
- `401` with the login form: wrong password
- `429`: five failed attempts from this address within the last 15 minutes
- `413`: the body is over 4 KB
- `400`: not the login form (more fields than it has)
- `503`: no usable `APPROVAL_PASSWORD_HASH`

### List Pending Requests

`GET /approval/api/queue`

Get the current queue of pending confirmation requests.

**Response:**
```json
{
  "pending": [
    {
      "id": "550e8400-e29b-41d4-a716-446655440000",
      "method": "POST",
      "path": "/gmail/v1/users/me/messages/abc123/modify",
      "query_params": null,
      "labels_to_add": ["STARRED"],
      "labels_to_remove": ["UNREAD"],
      "event_summary": null,
      "event_attendees": null,
      "send_updates": null,
      "created_at": 1705678901.123
    }
  ]
}
```

### Approve Request

`POST /approval/api/{request_id}/approve`

Approve a pending request, allowing it to proceed to the backend.

**Response:**
```json
{
  "success": true,
  "message": "Request approved"
}
```

Needs the header `X-Approval-UI: 1`, which the approval page's script sends.

**Errors:**
- `401` - Not logged in
- `403` - No `X-Approval-UI: 1` header
- `404` - Request not found or already processed

### Reject Request

`POST /approval/api/{request_id}/reject`

Reject a pending request, returning 403 to the original caller.

**Response:**
```json
{
  "success": true,
  "message": "Request rejected"
}
```

Needs the header `X-Approval-UI: 1`, which the approval page's script sends.

**Errors:**
- `401` - Not logged in
- `403` - No `X-Approval-UI: 1` header
- `404` - Request not found or already processed

### Event Stream (SSE)

`GET /approval/api/events`

Server-Sent Events stream for real-time queue updates.

**Event Types:**
- `connected` - Initial connection with current queue state
- `request_added` - New request added to queue
- `request_approved` - Request was approved
- `request_rejected` - Request was rejected
- `request_timeout` - Request timed out

**Example:**
```bash
curl -N -b "approval_session=<session cookie>" http://localhost:8000/approval/api/events
# data: {"event": "connected", "pending": [...]}
# data: {"event": "request_added", "pending": [...]}
```

### Approval UI Page

`GET /approval/`

Serves the approval web interface (HTML page) when logged in. Otherwise it answers
`401` with the login form, or `503` when no usable `APPROVAL_PASSWORD_HASH` is set.

## Configuration

### Command-Line Options

```bash
uv run api-proxy [OPTIONS]
```

| Option | Default | Description |
|--------|---------|-------------|
| `--host` | `127.0.0.1` | Host to bind to |
| `--port` | `8000` | Port to bind to |
| `--api-keys-file` | `api_keys.json` | Path to API keys file |
| `--token-file` | `token.json` | Path to Google OAuth token file |
| `--confirm-all` | - | Require confirmation for all requests |
| `--confirm-modify` | (default) | Require confirmation for modify operations |
| `--no-confirm` | - | Disable confirmation |
| `--web-confirm` | - | Use web-based confirmation UI instead of console |
| `--confirmation-timeout` | `300` | Timeout for confirmation prompts (seconds). Must stay shorter than every client's mutation timeout — see [Confirmation Timeouts and Client Timeouts](#confirmation-timeouts-and-client-timeouts) |
| `--ntfy-url` | `https://ntfy.robergb.net/alerts-agent` | ntfy topic URL for approval notifications (sent only in web-confirmation mode with `NTFY_TOKEN` set) |
| `--external-base-url` | `http://HOST:PORT` | Externally reachable base URL used for the dashboard link in approval notifications |
| `--approval-exempt-calendars` | (none) | Comma-separated calendar ids whose event writes bypass the approval gate — see [Approval-Exempt Calendars](#approval-exempt-calendars) |
| `--approval-exempt-create-calendars` | (none) | Comma-separated calendar ids on which creating an event, and nothing else, bypasses the approval gate. Does nothing without `--event-create-log` — see [Create-Only Exemption and the Event Create Log](#create-only-exemption-and-the-event-create-log) |
| `--event-create-log` | (none) | Append-only JSON-lines file recording every calendar event create. The Docker image sets it to `/app/logs/event-creates.jsonl` |
| `--reload` | - | Enable auto-reload for development |
| `--log-file` | - | Write logs to file (in addition to console) |

### Environment Variables

| Variable | Description |
|----------|-------------|
| `API_KEYS_FILE` | Path to API keys file (alternative to `--api-keys-file`) |
| `NTFY_TOKEN` | Bearer token for approval notifications via ntfy. Unset disables notifications. Never logged or echoed |
| `APPROVAL_PASSWORD_HASH` | scrypt hash of the approval page's password, made with `api-proxy-approval-password`. Unset or malformed: the approval page answers 503 to everyone. Read from the environment only, never a flag. See [Logging In to the Approval Page](#logging-in-to-the-approval-page) |
| `EXTERNAL_BASE_URL` | Externally reachable base URL for the dashboard deep link in approval notifications (alternative to `--external-base-url`; the flag wins when both are set). Blank counts as unset |
| `APPROVAL_EXEMPT_CALENDARS` | Comma-separated calendar ids whose event writes (create/update/patch/delete) bypass the approval gate; exact-id match after URL decoding (alternative to `--approval-exempt-calendars`; the flag wins when both are set). Blank counts as unset — no exemptions. See [Approval-Exempt Calendars](#approval-exempt-calendars) |
| `APPROVAL_EXEMPT_CREATE_CALENDARS` | Comma-separated calendar ids on which creating an event, and nothing else, bypasses the approval gate (alternative to `--approval-exempt-create-calendars`; the flag wins when both are set). Blank counts as unset. Does nothing without an event create log. See [Create-Only Exemption and the Event Create Log](#create-only-exemption-and-the-event-create-log) |
| `EVENT_CREATE_LOG` | Path of the event create log (alternative to `--event-create-log`; the flag wins when both are set, and the Docker image passes the flag). Blank counts as unset |

## Development

### Setup Development Environment

```bash
# Install with dev dependencies
uv sync --all-extras

# Or install dev dependencies explicitly
uv pip install -e ".[dev]"
```

### Run Tests

```bash
uv run pytest
```

### Run Linting

```bash
uv run ruff check .
uv run ruff format --check .
```

### Format Code

```bash
uv run ruff format .
```

## Adding New APIs

The architecture supports additional APIs. To add a new API:

1. Create a new module under `src/api_proxy/` (e.g., `calendar/`)
2. Implement handlers following the Gmail pattern
3. Define allowed and blocked operations
4. Add the router to `main.py`
5. Update tests and documentation

## Deployment Considerations

### Running in Production

1. **Use a process manager**: Run with systemd, supervisord, or similar
2. **Reverse proxy**: Put behind nginx/Caddy for TLS termination
3. **Choose confirmation mode carefully**: `--no-confirm` for automation, `--confirm-modify` for oversight

### Protecting Sensitive Files

- Store `api_keys.json` with restricted permissions (`chmod 600`)
- Store `token.json` with restricted permissions (`chmod 600`)
- Never commit these files to version control

### Logging and Monitoring

The proxy logs:
- All requests (method, path, status code, API key name)
- Authentication failures (WARNING level)
- Blocked operation attempts (WARNING level)
- Confirmation decisions (INFO level)
- Approval bypasses for exempt calendars, with the calendar id (INFO level)
- Approval bypasses for create-exempt calendars, with the calendar id (INFO level)
- Approval page logins, with the connecting address: succeeded (INFO), failed or throttled (WARNING)

Sensitive data is **never** logged:
- Full API keys (only name or last 4 characters)
- Request/response bodies (may contain email content)

One file is the exception, and it is not the proxy log: the
[event create log](#create-only-exemption-and-the-event-create-log), when
configured, records the title and times of each calendar event created.

## Error Response Format

Errors clearly indicate their origin:

**Proxy errors:**
```json
{
  "error": "proxy_error",
  "message": "Backend authentication failed"
}
```

**Backend errors:**
```json
{
  "error": "backend_error",
  "message": "Not found",
  "details": { ... }
}
```

**Authentication errors:**
```json
{
  "error": "auth_error",
  "message": "Invalid API key"
}
```

**Forbidden operations:**
```json
{
  "error": "forbidden",
  "message": "This operation is not allowed"
}
```
