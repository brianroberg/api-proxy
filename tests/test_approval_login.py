"""The approval page needs a login (S2).

Before this, /approval/* had no authentication at all: any caller that could open
a connection to the proxy's port could list the queue and approve its own gated
request. Now the page and its API answer 401 until the operator logs in with the
password whose hash is in APPROVAL_PASSWORD_HASH; the login is a session cookie.
The password here is a fake.
"""

import asyncio
import logging
import time
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from api_proxy.approval import login
from api_proxy.approval.handlers import router
from api_proxy.approval.password import hash_password
from api_proxy.config import Config, ConfirmationMode, set_config
from api_proxy.main import app
from api_proxy.web_confirmation import get_web_queue, reset_web_queue

FAKE_PASSWORD = "fake-approval-password-1"
FAKE_HASH = hash_password(FAKE_PASSWORD, n=2**4)
UI = {"X-Approval-UI": "1"}
REQUEST_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
DAY = 24 * 3600


def _config(api_keys_file, token_file, **overrides):
    values = {
        "api_keys_file": api_keys_file,
        "token_file": token_file,
        "confirmation_mode": ConfirmationMode.MODIFY,
        "confirmation_timeout": 5.0,
        "web_confirmation": True,
        "approval_password_hash": FAKE_HASH,
    }
    values.update(overrides)
    config = Config(**values)
    set_config(config)
    return config


@pytest.fixture
def mounted():
    reset_web_queue()
    routes_before = list(app.router.routes)
    app.include_router(router)
    yield
    app.router.routes[:] = routes_before


@pytest.fixture
def phone(mounted, api_keys_file, token_file):
    _config(api_keys_file, token_file)
    return TestClient(app)


@pytest.fixture
def clock():
    """A settable clock for the session store and the login throttle."""
    now = {"t": 1000.0}
    login.reset_login_state(clock=lambda: now["t"])
    return now


def log_in(client, password=FAKE_PASSWORD, **extra):
    return client.post(
        "/approval/login", data={"password": password, **extra}, follow_redirects=False
    )


# --- without a login --------------------------------------------------------------


def test_without_a_login_the_page_answers_401_with_a_password_form(phone):
    response = phone.get("/approval/")

    assert response.status_code == 401
    assert response.headers["content-type"].startswith("text/html")
    html = response.text
    assert '<form method="post" action="/approval/login"' in html
    assert 'type="password"' in html and 'name="password"' in html


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/approval/api/queue"),
        ("POST", f"/approval/api/{REQUEST_ID}/approve"),
        ("POST", f"/approval/api/{REQUEST_ID}/reject"),
        ("GET", "/approval/api/events"),
    ],
)
def test_without_a_login_every_approval_api_route_answers_401(phone, method, path):
    response = phone.request(method, path, headers=UI)

    assert response.status_code == 401
    assert response.json()["error"] == "auth_error"


def test_every_approval_route_but_the_page_and_the_login_depends_on_require_login():
    # Review of #29: the test above lists routes by hand, so a new route without the
    # login would fail nothing (CLAUDE.md invariant 5 says "every"). This reads the
    # router itself. The page (GET /approval/) checks the login in its own body.
    from fastapi.routing import APIRoute

    from api_proxy.approval.handlers import require_login

    unchecked = []
    for route in router.routes:
        if not isinstance(route, APIRoute) or route.path in ("/approval/", "/approval/login"):
            continue
        if require_login not in [d.call for d in route.dependant.dependencies]:
            unchecked.append(route.path)
    assert unchecked == []
    assert len([r for r in router.routes if isinstance(r, APIRoute)]) >= 6


def test_an_api_key_does_not_open_the_approval_page(phone, auth_headers):
    # A caller of the proxy's Gmail/Calendar API holds a key; that is not a login.
    assert phone.get("/approval/api/queue", headers=auth_headers).status_code == 401
    response = phone.post(f"/approval/api/{REQUEST_ID}/approve", headers={**auth_headers, **UI})
    assert response.status_code == 401


def test_a_new_login_drops_the_session_the_browser_presented(mounted, api_keys_file, token_file):
    # Review of #29, T3: after an address change each new login added a session and kept
    # the old one, so a phone moving between networks filled the 20-login store and
    # pushed other devices' logins out.
    _config(api_keys_file, token_file)
    at_home = TestClient(app, client=("198.51.100.40", 50000))
    assert log_in(at_home).status_code == 303
    old = at_home.cookies.get(login.SESSION_COOKIE)

    elsewhere = TestClient(app, client=("198.51.100.41", 50000))
    elsewhere.cookies.set(login.SESSION_COOKIE, old, path="/approval")
    assert elsewhere.get("/approval/api/queue").status_code == 401
    assert log_in(elsewhere).status_code == 303

    back = TestClient(app, client=("198.51.100.40", 50001))
    back.cookies.set(login.SESSION_COOKIE, old, path="/approval")
    assert back.get("/approval/api/queue").status_code == 401


def test_a_made_up_session_cookie_is_refused(phone):
    phone.cookies.set(login.SESSION_COOKIE, "not-a-session", path="/approval")
    assert phone.get("/approval/api/queue").status_code == 401
    assert phone.get("/approval/").status_code == 401


def test_a_login_cookie_replayed_from_another_address_is_refused(
    mounted, api_keys_file, token_file
):
    # Review of #29, A1: cookies aren't isolated by port, so any listener on the page's
    # hostname can receive the session cookie; it then works only from the address the
    # login was made from.
    _config(api_keys_file, token_file)
    phone = TestClient(app, client=("198.51.100.40", 50000))
    assert log_in(phone).status_code == 303
    cookie = phone.cookies.get(login.SESSION_COOKIE)
    assert phone.get("/approval/api/queue").status_code == 200

    elsewhere = TestClient(app, client=("203.0.113.5", 40000))
    elsewhere.cookies.set(login.SESSION_COOKIE, cookie, path="/approval")
    assert elsewhere.get("/approval/api/queue").status_code == 401
    assert elsewhere.post(f"/approval/api/{REQUEST_ID}/approve", headers=UI).status_code == 401


def test_without_a_login_a_pending_request_cannot_be_approved(phone):
    queue = get_web_queue()
    loop = asyncio.new_event_loop()
    task = loop.create_task(queue.add_request(method="DELETE", path="/calendar/v3/x"))
    loop.run_until_complete(asyncio.sleep(0.05))
    try:
        [pending] = loop.run_until_complete(queue.get_pending())

        response = phone.post(f"/approval/api/{pending['id']}/approve", headers=UI)

        assert response.status_code == 401
        assert [p["id"] for p in loop.run_until_complete(queue.get_pending())] == [pending["id"]]
    finally:
        task.cancel()
        loop.run_until_complete(asyncio.gather(task, return_exceptions=True))
        loop.close()


# --- logging in -------------------------------------------------------------------


def test_the_right_password_sets_a_30_day_http_only_lax_cookie_for_the_approval_page(phone):
    response = log_in(phone)

    assert response.status_code == 303
    assert response.headers["location"] == "/approval/"
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{login.SESSION_COOKIE}=")
    attributes = {part.strip().lower() for part in cookie.split(";")[1:]}
    assert {"httponly", "samesite=lax", "path=/approval", f"max-age={30 * DAY}"} <= attributes
    assert "secure" not in attributes


def test_after_logging_in_the_page_and_its_api_answer(phone):
    log_in(phone)

    page = phone.get("/approval/")
    assert page.status_code == 200
    assert (
        page.text
        == (Path(__file__).parents[1] / "src/api_proxy/approval/static/index.html").read_text()
    )
    assert phone.get("/approval/api/queue").json() == {"pending": []}


def test_a_wrong_password_answers_401_and_sets_no_cookie(phone):
    response = log_in(phone, password="fake-approval-password-2")

    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert "Wrong password" in response.text
    assert phone.get("/approval/api/queue").status_code == 401


def test_neither_login_outcome_logs_the_password(phone, caplog):
    caplog.set_level(logging.DEBUG)
    log_in(phone, password="fake-approval-password-2")
    log_in(phone)

    assert "fake-approval-password" not in caplog.text
    assert "Approval page login failed" in caplog.text
    assert "Approval page login succeeded" in caplog.text


@pytest.mark.parametrize(
    "next_value,location",
    [
        (REQUEST_ID, f"/approval/#{REQUEST_ID}"),
        ("", "/approval/"),
        ("https://example.com/", "/approval/"),
        ("x\r\nSet-Cookie: a=b", "/approval/"),
        ("a" * 65, "/approval/"),
    ],
)
def test_the_deep_link_to_a_request_survives_the_login_and_nothing_else_does(
    phone, next_value, location
):
    response = log_in(phone, next=next_value)

    assert response.headers["location"] == location


@pytest.mark.parametrize(
    "next_id, kept",
    [(REQUEST_ID, True), ('"><script>x</script>', False), ('abc"><script>x</script>', False)],
)
def test_a_wrong_password_keeps_the_deep_link_in_the_form(phone, next_id, kept):
    # Review of #29, C8.
    response = log_in(phone, password="fake-approval-password-2", next=next_id)
    assert response.status_code == 401
    assert (f'name="next" value="{REQUEST_ID}"' in response.text) is kept
    assert "<script>x</script>" not in response.text


@pytest.mark.parametrize(
    "external,secure",
    [("https://proxy.example.com", True), ("http://proxy.example.com:8000", False), (None, False)],
)
def test_the_cookie_is_secure_only_when_the_external_url_is_https(
    mounted, api_keys_file, token_file, external, secure
):
    _config(api_keys_file, token_file, external_base_url=external)

    response = log_in(TestClient(app))

    attributes = {part.strip().lower() for part in response.headers["set-cookie"].split(";")}
    assert ("secure" in attributes) is secure


def test_a_login_lasts_30_days(phone, clock):
    log_in(phone)

    clock["t"] += 30 * DAY - 1
    assert phone.get("/approval/api/queue").status_code == 200
    clock["t"] += 1
    assert phone.get("/approval/api/queue").status_code == 401
    assert phone.get("/approval/").status_code == 401


def test_a_restart_ends_every_login(phone):
    log_in(phone)
    assert phone.get("/approval/api/queue").status_code == 200

    login.reset_login_state()  # what a new process starts with

    assert phone.get("/approval/api/queue").status_code == 401


def test_five_wrong_passwords_block_the_next_attempt_for_15_minutes_even_a_right_one(phone, clock):
    for _ in range(5):
        assert log_in(phone, password="fake-approval-password-2").status_code == 401

    blocked = log_in(phone)
    assert blocked.status_code == 429
    assert "set-cookie" not in blocked.headers
    assert "15 minutes" in blocked.text

    clock["t"] += 15 * 60
    assert log_in(phone).status_code == 303


# --- what the throttle does through the routes (review of #29, C2: each of these was a
# mutant the suite let through) ----------------------------------------------------


def test_the_block_lasts_until_the_fifth_failure_is_15_minutes_old_not_less(phone, clock):
    for _ in range(5):
        assert log_in(phone, password="fake-approval-password-2").status_code == 401
    clock["t"] += 15 * 60 - 1
    assert log_in(phone).status_code == 429
    clock["t"] += 2
    assert log_in(phone).status_code == 303


def test_an_empty_password_is_a_wrong_password_at_the_login(phone):
    response = log_in(phone, password="")
    assert response.status_code == 401
    assert "approval_session" not in response.headers.get("set-cookie", "")


def test_wrong_passwords_from_one_address_dont_block_another(
    mounted, api_keys_file, token_file, clock
):
    _config(api_keys_file, token_file)
    guesser = TestClient(app, client=("203.0.113.5", 40000))
    for _ in range(5):
        assert log_in(guesser, password="fake-approval-password-2").status_code == 401
    assert log_in(guesser).status_code == 429
    phone = TestClient(app, client=("198.51.100.40", 50000))
    assert log_in(phone).status_code == 303


def test_a_login_already_made_keeps_working_while_its_address_is_blocked(
    mounted, api_keys_file, token_file, clock
):
    _config(api_keys_file, token_file)
    phone = TestClient(app, client=("198.51.100.40", 50000))
    assert log_in(phone).status_code == 303
    same_address = TestClient(app, client=("198.51.100.40", 50001))
    for _ in range(5):
        assert log_in(same_address, password="fake-approval-password-2").status_code == 401
    assert log_in(same_address).status_code == 429
    assert phone.get("/approval/api/queue").status_code == 200


def test_a_right_password_clears_the_addresss_count(phone, clock):
    for _ in range(4):
        assert log_in(phone, password="fake-approval-password-2").status_code == 401
    assert log_in(phone).status_code == 303
    for _ in range(4):
        assert log_in(phone, password="fake-approval-password-2").status_code == 401
    assert log_in(phone).status_code == 303


def test_a_login_body_over_4_kb_is_refused_without_checking_it(phone):
    with patch("api_proxy.approval.handlers.verify_password") as verify:
        response = phone.post(
            "/approval/login", data={"password": "x" * 5000}, follow_redirects=False
        )
    assert response.status_code == 413
    verify.assert_not_called()


def test_a_login_body_with_more_than_four_fields_is_a_400_not_a_500(phone, caplog):
    # Review of #29, A4/C4: parse_qs's max_num_fields raised ValueError, an unhandled 500.
    caplog.set_level(logging.INFO)
    response = phone.post(
        "/approval/login",
        data={"password": FAKE_PASSWORD, "next": "x", "a": "1", "b": "2", "c": "3"},
        follow_redirects=False,
    )
    assert response.status_code == 400
    assert "approval_session" not in response.headers.get("set-cookie", "")
    assert "Approval page login refused (not a login form) from testclient" in caplog.text


def test_an_oversized_login_body_is_logged_with_its_address(phone, caplog):
    # Review of #29, A2: a counted attempt that logged no line naming the address.
    caplog.set_level(logging.INFO)
    assert phone.post("/approval/login", content=b"password=" + b"x" * 5000).status_code == 413
    assert "Approval page login refused (body over 4096 bytes) from testclient" in caplog.text


# Review of #29: A2 (round 1) and S1-S3/T1/T2/U1-U3/U5 (round 2). Attempts posted by
# another site's page are counted apart from the page's own, so such a page can block only
# attempts like its own; the Origin never refuses a login, since a proxy that rewrites Host,
# a no-referrer policy or a page opened under another name would make Brian's own form look
# foreign.

FOREIGN = {"Origin": "https://elsewhere.example"}


def post_login(client, password=FAKE_PASSWORD, headers=None, **fields):
    return client.post(
        "/approval/login",
        data={"password": password, **fields},
        headers=headers or {},
        follow_redirects=False,
    )


def test_another_sites_attempts_dont_count_against_the_pages_own_logins(phone, clock, caplog):
    caplog.set_level(logging.INFO)
    for _ in range(5):
        assert post_login(phone, "wrong", FOREIGN).status_code == 401
    assert "posted by another site's page" in caplog.text
    assert post_login(phone, "wrong", FOREIGN).status_code == 429  # its own bucket is full
    assert post_login(phone).status_code == 303  # the page's own login is untouched
    assert post_login(phone, headers={"Origin": "http://testserver"}).status_code == 303


@pytest.mark.parametrize(
    "origin",
    ["null", "http://[", "http://[zz]", "not a url", ""],
    ids=["null", "bracket", "bad host", "text", "empty"],
)
def test_a_login_with_an_odd_origin_still_logs_in_and_never_500s(phone, origin):
    assert post_login(phone, "wrong", {"Origin": origin}).status_code == 401
    assert post_login(phone, headers={"Origin": origin}).status_code == 303


@pytest.mark.parametrize(
    "external, origin",
    [
        ("https://approvals.example", "https://approvals.example"),
        ("https://approvals.example:443", "https://approvals.example"),
        ("https://approvals.example", "https://approvals.example:443"),
        ("http://approvals.example:80", "http://approvals.example"),
    ],
    ids=["same", "explicit :443 in the url", "explicit :443 in the origin", "explicit :80"],
)
def test_the_external_urls_origin_is_the_pages_own_behind_a_proxy_that_rewrites_host(
    mounted, api_keys_file, token_file, clock, external, origin
):
    _config(api_keys_file, token_file, external_base_url=external)
    client = TestClient(app)
    upstream = {"Host": "upstream:8000"}
    for _ in range(5):
        assert post_login(client, "wrong", {**upstream, **FOREIGN}).status_code == 401
    assert post_login(client, headers={**upstream, "Origin": origin}).status_code == 303


def test_a_name_rebound_to_the_proxy_counts_as_another_site_when_the_url_is_set(
    mounted, api_keys_file, token_file, clock
):
    # A DNS-rebinding page posts with Origin and Host both at its own name.
    _config(api_keys_file, token_file, external_base_url="https://approvals.example")
    client = TestClient(app)
    rebound = {"Host": "rebound.example:8000", "Origin": "http://rebound.example:8000"}
    for _ in range(5):
        assert post_login(client, "wrong", rebound).status_code == 401
    assert post_login(client, headers={"Origin": "https://approvals.example"}).status_code == 303


def test_a_malformed_external_url_doesnt_break_the_login(mounted, api_keys_file, token_file):
    _config(api_keys_file, token_file, external_base_url="http://[bad")
    client = TestClient(app)
    assert post_login(client, headers={"Origin": "http://testserver"}).status_code == 303


def test_a_long_origin_is_cut_short_in_the_log(phone, caplog):
    caplog.set_level(logging.INFO)
    post_login(phone, "wrong", {"Origin": "https://" + "x" * 5000 + ".example"})
    line = next(
        r.getMessage() for r in caplog.records if "Approval page login failed" in r.getMessage()
    )
    assert len(line) < 400


def test_the_login_page_asks_for_its_origin_to_be_sent_even_under_no_referrer():
    # A proxy in front that adds Referrer-Policy: no-referrer makes a form send
    # Origin: null; the page's own meta policy keeps its origin.
    html = (Path(__file__).parent.parent / "src/api_proxy/approval/static/login.html").read_text()
    assert '<meta name="referrer" content="same-origin">' in html


# --- approve and reject come only from the page -----------------------------------


@pytest.mark.parametrize("action", ["approve", "reject"])
def test_approve_and_reject_need_the_page_header_even_when_logged_in(phone, action):
    log_in(phone)

    response = phone.post(f"/approval/api/{REQUEST_ID}/{action}")

    assert response.status_code == 403
    assert response.json()["error"] == "forbidden"


def test_the_page_script_sends_the_header_and_reloads_to_the_login_on_401():
    html = (Path(__file__).parents[1] / "src/api_proxy/approval/static/index.html").read_text()
    assert "'X-Approval-UI': '1'" in html
    assert html.count("status === 401") >= 2  # approve/reject, and the event stream's check


# --- no password set ----------------------------------------------------------------


@pytest.mark.parametrize("configured", [None, "", "scrypt:16:8:1:c2FsdA"])
def test_with_no_usable_password_hash_the_page_refuses_everyone_with_503(
    mounted, api_keys_file, token_file, configured
):
    _config(api_keys_file, token_file, approval_password_hash=configured)
    client = TestClient(app)

    page = client.get("/approval/")
    assert page.status_code == 503
    assert "APPROVAL_PASSWORD_HASH" in page.text
    assert client.get("/approval/api/queue").status_code == 503
    assert log_in(client).status_code == 503
    assert log_in(client, password="").status_code == 503


# --- the pages' headers ------------------------------------------------------------


def test_the_login_page_and_the_approval_page_forbid_framing_and_caching(phone):
    for response in (phone.get("/approval/"), (log_in(phone), phone.get("/approval/"))[1]):
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["cache-control"] == "no-store"


# --- the session store and the throttle, directly ----------------------------------


def test_the_session_store_keeps_at_most_20_logins_and_drops_the_oldest():
    now = {"t": 0.0}
    store = login.SessionStore(clock=lambda: now["t"])
    tokens = []
    for _ in range(21):
        tokens.append(store.create("198.51.100.40"))
        now["t"] += 1

    assert not store.valid(tokens[0], "198.51.100.40")
    assert all(store.valid(t, "198.51.100.40") for t in tokens[1:])


def test_the_throttle_counts_each_peer_separately():
    throttle = login.LoginThrottle(clock=lambda: 0.0)
    for _ in range(5):
        throttle.failed("10.0.0.2")

    assert throttle.blocked("10.0.0.2")
    assert not throttle.blocked("10.0.0.3")
    throttle.succeeded("10.0.0.2")
    assert not throttle.blocked("10.0.0.2")


async def test_concurrent_wrong_passwords_are_throttled_before_any_is_checked(phone):
    """Each attempt counts before the (slow) password check, so a burst of parallel
    guesses cannot all pass the throttle while the first ones are still being checked."""
    checked = []

    def slow_wrong(password, encoded):
        checked.append(password)
        time.sleep(0.05)
        return False

    transport = httpx.ASGITransport(app=app)
    with patch("api_proxy.approval.handlers.verify_password", slow_wrong):
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            responses = await asyncio.gather(
                *(
                    client.post("/approval/login", data={"password": f"guess-{i}"})
                    for i in range(10)
                )
            )

    assert len(checked) == 5
    assert sorted(r.status_code for r in responses) == [401] * 5 + [429] * 5


# --- the event stream (review of #29, the first verifier's nit) -----------------------


def test_an_open_event_stream_stops_when_its_login_ends(clock):
    # The stream's login was checked only at connect, so an open stream kept sending the
    # queue after the login expired or was dropped by newer ones.
    from api_proxy.approval.handlers import while_logged_in

    sessions = login.get_sessions()
    token = sessions.create("198.51.100.40")

    async def events():
        for n in range(3):
            if n == 1:
                clock["t"] += login.SESSION_LIFETIME_SECONDS  # the login expires mid-stream
            yield f"data: {n}\n\n"

    async def collect():
        return [e async for e in while_logged_in(events(), token, "198.51.100.40")]

    assert asyncio.run(collect()) == ["data: 0\n\n"]


# --- claims the code makes that had no test (review of #29, C6) ----------------------


def test_a_cross_origin_preflight_for_approve_is_granted_nothing(phone):
    # login.py: a script on another origin can't send X-Approval-UI without a CORS
    # preflight the proxy never grants.
    response = phone.options(
        f"/approval/api/{REQUEST_ID}/approve",
        headers={
            "Origin": "https://elsewhere.example",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "x-approval-ui",
        },
    )
    assert not any(h.lower().startswith("access-control-allow") for h in response.headers)


def test_no_session_token_reaches_the_log(phone, caplog):
    caplog.set_level(logging.DEBUG)
    assert log_in(phone).status_code == 303
    token = phone.cookies.get(login.SESSION_COOKIE)
    assert token
    assert phone.get("/approval/api/queue").status_code == 200
    assert token not in caplog.text


# --- mutants of the round-1 fixes the suite let through (review of #29, round 2, U4) ----


async def test_the_event_route_stream_ends_when_its_login_ends(clock):
    from starlette.requests import Request

    from api_proxy.approval.handlers import event_stream

    token = login.get_sessions().create("127.0.0.1")
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/approval/api/events",
            "query_string": b"",
            "headers": [(b"cookie", f"{login.SESSION_COOKIE}={token}".encode())],
            "client": ("127.0.0.1", 50000),
        }
    )
    reset_web_queue()
    response = await event_stream(request)
    stream = response.body_iterator
    try:
        await asyncio.wait_for(stream.__anext__(), 5)  # connected
        clock["t"] += login.SESSION_LIFETIME_SECONDS
        added = asyncio.create_task(
            get_web_queue().add_request(method="DELETE", path="/x/events/1")
        )
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(stream.__anext__(), 5)
    finally:
        await stream.aclose()
        added.cancel()


def test_a_login_posted_from_another_port_on_the_same_host_counts_as_another_sites(phone, clock):
    for _ in range(5):
        assert post_login(phone, "wrong", {"Origin": "http://testserver:8081"}).status_code == 401
    assert post_login(phone, headers={"Origin": "http://testserver"}).status_code == 303


def test_a_refused_and_a_failed_login_each_log_the_address(phone, clock, caplog):
    caplog.set_level(logging.INFO)
    for _ in range(5):
        log_in(phone, password="fake-approval-password-2")
    log_in(phone)
    failed = [r.getMessage() for r in caplog.records if "login failed" in r.getMessage()]
    refused = [
        r.getMessage() for r in caplog.records if "too many wrong passwords" in r.getMessage()
    ]
    assert failed and all(m.endswith("from testclient") for m in failed)
    assert refused and refused[0].endswith("from testclient")
