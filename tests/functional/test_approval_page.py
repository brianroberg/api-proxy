"""The approval page in a real browser against a seeded proxy (regression-kit).

Run with `uv run pytest -m functional --require-browser -q`. The unit tests in
tests/test_approval_login.py prove the server's answers; these prove the pages,
the login form, the page's script and the deep link work as a phone meets them.
"""

import re

import httpx
import pytest
from playwright.sync_api import expect

from tests.functional.seeded_server import FAKE_PASSWORD

pytestmark = pytest.mark.functional


def pending(live_app) -> dict[str, str]:
    """{subject or event summary: request id} of what is still pending."""
    with httpx.Client(base_url=live_app.base_url) as client:
        client.post("/approval/login", data={"password": FAKE_PASSWORD})
        queue = client.get("/approval/api/queue").json()["pending"]
    return {p["message_subject"] or p["event_summary"]: p["id"] for p in queue}


def log_in(page, password=FAKE_PASSWORD):
    page.get_by_label("Password").fill(password)
    page.get_by_role("button", name="Log in").click()


def test_a_push_deep_link_shows_the_login_then_highlights_the_linked_request(live_app, page):
    target = pending(live_app)["Fictional planning meeting"]

    response = page.goto(live_app.url(f"/approval/#{target}"))

    assert response.status == 401
    expect(page.get_by_label("Password")).to_be_visible()
    log_in(page)
    expect(page).to_have_url(live_app.url(f"/approval/#{target}"))
    expect(page.locator(f'[data-request-id="{target}"]')).to_have_class(re.compile("deep-linked"))


def test_the_deep_link_survives_a_wrong_password(live_app, page):
    # Review of #29, C8: the form after a wrong password is served at /approval/login,
    # with no fragment, so the linked request was lost.
    target = pending(live_app)["Fictional planning meeting"]
    page.goto(live_app.url(f"/approval/#{target}"))
    log_in(page, "fake-approval-password-2")
    expect(page.get_by_text("Wrong password.")).to_be_visible()
    log_in(page)
    expect(page).to_have_url(live_app.url(f"/approval/#{target}"))


def test_a_wrong_password_keeps_the_login_form_with_a_message(live_app, page):
    page.goto(live_app.url("/approval/"))

    log_in(page, "fake-approval-password-2")

    expect(page.get_by_text("Wrong password.")).to_be_visible()
    expect(page.get_by_label("Password")).to_be_visible()


def test_a_trash_label_card_says_so_in_a_row_of_its_own(live_app, page):
    # Review of #29, B1: TRASH was one item in the green "Add labels" row.
    page.goto(live_app.url("/approval/"))
    log_in(page)
    card = page.locator("[data-request-id]", has_text="Fictional receipt")
    expect(card.locator(".labels-trash")).to_have_text(re.compile("Adds TRASH"))


@pytest.mark.parametrize(
    "subject,button,toast",
    [
        ("Fictional newsletter", "Approve", "Request approved"),
        ("Fictional receipt", "Reject", "Request rejected"),  # the G6 trash label
    ],
)
def test_approve_and_reject_on_the_page_resolve_the_request(live_app, page, subject, button, toast):
    target = pending(live_app)[subject]
    page.goto(live_app.url("/approval/"))
    log_in(page)
    card = page.locator(f'[data-request-id="{target}"]')
    expect(card).to_be_visible()

    card.get_by_role("button", name=re.compile(button)).click()

    expect(page.get_by_text(toast)).to_be_visible()
    expect(card).to_have_count(0)
    assert target not in pending(live_app).values()


def test_when_the_login_ends_an_action_returns_to_the_login_form_and_changes_nothing(
    live_app, page, context
):
    target = pending(live_app)["Fictional planning meeting"]
    page.goto(live_app.url("/approval/"))
    log_in(page)
    card = page.locator(f'[data-request-id="{target}"]')
    expect(card).to_be_visible()

    context.clear_cookies()
    card.get_by_role("button", name=re.compile("Approve")).click()

    expect(page.get_by_label("Password")).to_be_visible()
    assert target in pending(live_app).values()
