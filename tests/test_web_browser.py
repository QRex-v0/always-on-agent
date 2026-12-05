"""Playwright tests against the real web server, PostgreSQL, and an offline model double."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

from anthropic.types import TextBlock
from playwright.sync_api import expect

from agent import config, db
from agent.budget import status
from agent.worker import process_one
from test_docker_sandbox import make_sandbox, needs_docker
from test_loop import FakeLLM, bash_call, make_response
from test_web import ALICE, BOB, CAROL, as_user, conn, live_server, spend, text


@needs_docker
def test_invited_user_sees_live_turn_and_tool_result(live_server, page, browser, make_sandbox, tmp_path):
    resume = Event()
    sandbox = make_sandbox("browser")

    class GatedModel(FakeLLM):
        streams_text = True

        def complete(self, system, messages, tools, on_text=None):
            if not self.calls:
                on_text("Preparing the sandbox result.")
                assert resume.wait(timeout=15), "browser did not observe the live text"
            return super().complete(system, messages, tools)

    model = GatedModel([
        make_response(
            TextBlock(type="text", text="Preparing the sandbox result."),
            bash_call("toolu_web", "printf 'hello from Docker\\n'"),
            stop_reason="tool_use",
            input_tokens=50,
            output_tokens=10,
        ),
        text("Finished the sandbox task."),
    ])

    def run_worker():
        with db.connect(config.TEST_DATABASE_URL) as worker_conn:
            return process_one(worker_conn, sandbox, model, runs_dir=tmp_path, hibernate_mode="stop")

    page.set_extra_http_headers(as_user(ALICE))
    page.goto(live_server)
    expect(page.get_by_test_id("email")).to_have_text(ALICE)
    page.wait_for_function("state.events?.readyState === EventSource.OPEN")
    expect(page.get_by_test_id("last-turn")).to_have_attribute("open", "")
    page.get_by_test_id("message-input").fill("Run a harmless Docker command")
    page.get_by_test_id("send").click()
    expect(page.get_by_test_id("status-line")).to_contain_text("Queued")
    with ThreadPoolExecutor(max_workers=1) as executor:
        turn = executor.submit(run_worker)
        try:
            expect(page.get_by_test_id("streaming-text")).to_have_text("Preparing the sandbox result.")
            expect(page.get_by_test_id("sandbox-chip")).to_contain_text("Sandbox awake")
            expect(page.get_by_test_id("send")).to_be_disabled()
        finally:
            resume.set()
        assert turn.result(timeout=20) is not None

    expect(page.get_by_test_id("agent-answer").last).to_have_text("Finished the sandbox task.")
    expect(page.get_by_test_id("status-line")).to_have_text("Turn done · 2 model calls · sandbox asleep")
    expect(page.get_by_test_id("conversation-item")).to_contain_text("2 steps")
    card = page.get_by_test_id("tool-card")
    expect(card.get_by_test_id("tool-status")).to_contain_text("exit 0")
    expect(card.locator(".tool-body")).to_contain_text("hello from Docker")
    card.locator("summary").click()
    expect(card.locator(".tool-body")).to_be_hidden()
    card.locator("summary").click()
    expect(card.locator(".tool-body")).to_be_visible()
    expect(page.get_by_test_id("m-tokens-in")).to_have_text("150")

    phone = browser.new_page(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True)
    try:
        phone.set_extra_http_headers(as_user(ALICE))
        phone.goto(page.url)
        expect(phone.get_by_test_id("email")).to_be_visible()
        expect(phone.get_by_test_id("status-line")).to_contain_text("Turn done")
        panel = phone.get_by_test_id("last-turn")
        expect(panel.locator(".details-body")).to_be_hidden()
        panel.locator("summary").click()
        expect(panel.locator(".details-body")).to_be_visible()
        assert phone.evaluate("document.documentElement.scrollWidth === innerWidth")
    finally:
        phone.close()


def test_uninvited_user_is_rejected(live_server, page):
    page.set_extra_http_headers(as_user(CAROL))
    assert page.goto(live_server).status == 403
    expect(page.get_by_test_id("auth-error")).to_contain_text("isn't on the invite list")
    expect(page.get_by_test_id("composer")).to_have_count(0)


def test_over_budget_message_is_not_enqueued(live_server, page, conn):
    spend(conn, ALICE, status(conn, ALICE).user_budget)
    page.set_extra_http_headers(as_user(ALICE))
    page.goto(live_server)
    expect(page.get_by_test_id("budget")).to_have_text("Daily budget used up")
    page.get_by_test_id("message-input").fill("A message that must not reach the queue")
    with page.expect_response(lambda r: r.url.endswith("/api/conversations") and r.request.method == "POST") as sent:
        page.get_by_test_id("send").click()
    assert sent.value.status == 402
    expect(page.get_by_test_id("composer-error")).to_contain_text("daily budget")
    assert conn.execute("SELECT count(*) AS n FROM events").fetchone()["n"] == 1


def test_second_user_cannot_open_first_users_conversation(live_server, page, browser):
    page.set_extra_http_headers(as_user(ALICE))
    page.goto(live_server)
    expect(page.get_by_test_id("email")).to_have_text(ALICE)
    page.get_by_test_id("message-input").fill("Alice's private conversation")
    page.get_by_test_id("send").click()
    expect(page.get_by_test_id("user-message")).to_have_text("Alice's private conversation")

    other = browser.new_page(extra_http_headers=as_user(BOB))
    try:
        other.goto(page.url)
        expect(other.get_by_test_id("email")).to_have_text(BOB)
        expect(other.get_by_test_id("composer-error")).to_contain_text("isn't yours")
        expect(other.get_by_test_id("conversation-item")).to_have_count(0)
        expect(other.get_by_text("Alice's private conversation")).to_have_count(0)
        other.get_by_test_id("message-input").fill("Bob's own conversation")
        other.get_by_test_id("send").click()
        expect(other.get_by_test_id("user-message")).to_have_text("Bob's own conversation")
        expect(other.get_by_test_id("conversation-item")).to_have_count(1)
    finally:
        other.close()
