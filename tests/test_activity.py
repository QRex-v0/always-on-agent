"""Activity view: API scoping, schedule delete, and the page itself (Playwright) with live updates."""

import pytest
from anthropic.types import TextBlock, ToolUseBlock
from playwright.sync_api import expect

from agent import config, db, schedules, telegram, tools
from agent.fetch import FetchResult
from agent.sandbox import LocalSandbox
from agent.worker import process_one
from aoa_helpers import FakeTelegram, add_conversation, callback_update, link_chat, reset
from test_loop import FakeLLM, make_response
from test_web import ALICE, BOB, as_user, live_server, make_client  # noqa: F401 - live_server is a fixture

CHAT = 777001


@pytest.fixture
def conn():
    with db.connect(config.TEST_DATABASE_URL) as c:
        reset(c)
        yield c


@pytest.fixture(autouse=True)
def fake_fetch(monkeypatch):
    page = {"text": "Status: all good"}

    def fake(url):
        return FetchResult(url=url, status=200, content_type="text/html", text=page["text"], truncated=False)

    monkeypatch.setattr(tools, "fetch_url", fake)
    return page


def call(tool_id, name, args):
    return ToolUseBlock(type="tool_use", id=tool_id, name=name, input=args)


def scheduled_turn(conn, tmp_path, *, notify: str | None):
    """Fire Alice's due schedule and run its turn: fetch, maybe notify, answer."""
    conn.execute("UPDATE schedules SET next_due_at = now() - interval '1 second' WHERE owner_email = %s", (ALICE,))
    schedules.tick(conn)
    first = [call("f1", "fetch", {"url": "https://status.example.com/"})]
    if notify:
        first.append(call("n1", "notify", {"message": notify}))
    llm = FakeLLM([
        make_response(*first, stop_reason="tool_use"),
        make_response(TextBlock(type="text", text="Changed." if notify else "Unchanged; nothing sent."),
                      stop_reason="end_turn"),
    ])
    api = FakeTelegram()
    process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path, telegram_api=api)
    return api


def seed(conn, tmp_path):
    link_chat(conn, CHAT, ALICE)
    add_conversation(conn, "w-alice", ALICE)
    add_conversation(conn, "w-bob", BOB)
    alice = schedules.create(conn, ALICE, "w-alice", "check status.example.com, tell me if it changed",
                             interval_minutes=15)
    bob = schedules.create(conn, BOB, "w-bob", "bob's private task", interval_minutes=30)
    api = scheduled_turn(conn, tmp_path, notify="Status page changed: now degraded")
    # The run read a page before notifying, so the message carries the untrusted-content notice.
    notice = tools.NOTIFY_UNTRUSTED_NOTICE.format(domains="status.example.com")
    assert api.texts() == [f"#1 {notice}\n\nStatus page changed: now degraded"]
    return alice, bob


def test_activity_api_is_owner_scoped(conn, tmp_path):
    alice, bob = seed(conn, tmp_path)
    with make_client() as client:
        body = client.get("/api/activity", headers=as_user(ALICE)).json()
        assert [s["id"] for s in body["schedules"]] == [alice["id"]]
        assert body["schedules"][0]["when"] == "every 15 min" and body["schedules"][0]["runs"] == 1
        kinds = [i["kind"] for i in body["items"]]
        assert sorted(kinds) == ["fetch", "notify", "scheduled_run"]
        run = next(i for i in body["items"] if i["kind"] == "scheduled_run")
        assert (run["status"], run["result"]) == ("done", "Changed.")
        fetched = next(i for i in body["items"] if i["kind"] == "fetch")
        assert "HTTP 200" in fetched["detail"] and fetched["status"] == "done"
        assert "bob's private task" not in str(body)

        bob_view = client.get("/api/activity", headers=as_user(BOB)).json()
        assert [s["id"] for s in bob_view["schedules"]] == [bob["id"]]
        assert bob_view["items"] == []


def test_schedule_delete_is_owner_scoped_and_same_origin(conn, tmp_path):
    alice, bob = seed(conn, tmp_path)
    with make_client() as client:
        r = client.post(f"/api/schedules/{alice['id']}/delete", json={}, headers=as_user(BOB))
        assert r.status_code == 404
        r = client.post(f"/api/schedules/{alice['id']}/delete", json={},
                        headers={**as_user(ALICE), "Origin": "https://evil.test"})
        assert r.status_code == 403
        r = client.post(f"/api/schedules/{alice['id']}/delete", json={}, headers=as_user(ALICE))
        assert r.status_code == 200 and r.json()["schedules"] == []
    assert schedules.tick(conn) == []


def test_activity_page_shows_runs_live_and_deletes_schedules(live_server, page, conn, tmp_path):
    alice, _ = seed(conn, tmp_path)
    page.set_extra_http_headers(as_user(ALICE))
    page.goto(live_server + "/#/activity")
    expect(page.get_by_test_id("activity")).to_be_visible()
    expect(page.get_by_test_id("composer")).to_be_hidden()
    expect(page.get_by_test_id("schedule")).to_have_count(1)
    expect(page.get_by_test_id("schedule")).to_contain_text("every 15 min")
    items = page.get_by_test_id("activity-item")
    expect(items).to_have_count(3)
    expect(page.locator('[data-kind="notify"]')).to_contain_text("Status page changed: now degraded")
    expect(page.locator('[data-kind="scheduled_run"]')).to_contain_text("Changed.")
    page.wait_for_function("state.events?.readyState === EventSource.OPEN")

    # A second, unchanged run arrives while the page is open: it shows up without a reload, with no notify.
    scheduled_turn(conn, tmp_path, notify=None)
    expect(items).to_have_count(5)
    expect(page.locator('[data-kind="scheduled_run"]').first).to_contain_text("Unchanged; nothing sent.")
    expect(page.locator('[data-kind="notify"]')).to_have_count(1)

    page.once("dialog", lambda d: d.accept())
    page.get_by_test_id("schedule-delete").click()
    expect(page.get_by_test_id("schedule")).to_have_count(0)
    expect(page.get_by_text("No schedules.")).to_be_visible()
    assert schedules.list_for(conn, ALICE) == []

    # Back to chat: the conversation link opens it, and the chat view returns.
    page.locator('[data-kind="scheduled_run"]').first.get_by_text("Open conversation").click()
    expect(page.get_by_test_id("composer")).to_be_visible()
    expect(page.get_by_test_id("activity")).to_be_hidden()
    expect(page.get_by_test_id("turn")).to_have_count(2)
    page.screenshot(path=str(tmp_path / "chat.png"))

def test_unknown_deliveries_are_shown_until_resolved(live_server, page, conn, tmp_path):
    seed(conn, tmp_path)
    lost = telegram.queue_message(conn, CHAT, "Your answer: 42", kind="answer", owner_email=ALICE)
    conn.execute("UPDATE telegram_outbox SET status = 'unknown', error = 'sendMessage: TimeoutError' WHERE id = %s",
                 (lost,))
    with make_client() as client:
        assert client.post(f"/api/deliveries/{lost}/resolve", json={"resolution": "delivered"},
                           headers=as_user(BOB)).status_code == 404
        assert client.post(f"/api/deliveries/{lost}/resolve", json={"resolution": "resend"},
                           headers=as_user(ALICE)).status_code == 422
    page.set_extra_http_headers(as_user(ALICE))
    page.goto(live_server + "/#/activity")
    item = page.get_by_test_id("delivery")
    expect(item).to_have_count(1)
    expect(item).to_contain_text("Your answer: 42")
    expect(item).to_contain_text("TimeoutError")
    page.screenshot(path=str(tmp_path / "check.png"))
    item.get_by_test_id("delivery-arrived").click()
    expect(page.get_by_test_id("deliveries")).to_be_hidden()
    row = conn.execute("SELECT status, resolution FROM telegram_outbox WHERE id = %s", (lost,)).fetchone()
    assert (row["status"], row["resolution"]) == ("unknown", "delivered")

def test_pending_approvals_are_listed_until_answered(live_server, page, conn, tmp_path):
    from agent import approvals

    seed(conn, tmp_path)
    event = conn.execute("SELECT * FROM events ORDER BY id LIMIT 1").fetchone()
    conn.execute("UPDATE events SET tainted_domains = '{status.example.com}' WHERE id = %s", (event["id"],))
    req = approvals.request_create(conn, ALICE, event, "watch the status page", cron=None, interval_minutes=30,
                                   conversation_id=None, tainted_domains=["status.example.com"])
    stale = approvals.request_create(conn, ALICE, event, "old request", cron=None, interval_minutes=30,
                                     conversation_id=None, tainted_domains=[])
    conn.execute("UPDATE schedule_requests SET expires_at = now() - interval '1 second' WHERE id = %s", (stale["id"],))
    with make_client() as client:
        body = client.get("/api/activity", headers=as_user(ALICE)).json()
        assert [a["id"] for a in body["approvals"]] == [req["id"]]  # the expired one is not waiting any more
        assert body["approvals"][0]["tainted_domains"] == ["status.example.com"]
        assert client.get("/api/activity", headers=as_user(BOB)).json()["approvals"] == []

    page.set_extra_http_headers(as_user(ALICE))
    page.goto(live_server + "/#/activity")
    item = page.get_by_test_id("approval")
    expect(item).to_have_count(1)
    expect(item).to_contain_text("Request #")
    expect(item).to_contain_text("every 30 min")
    expect(item).to_contain_text("watch the status page")
    expect(item).to_contain_text("a new conversation")
    expect(item.get_by_test_id("approval-taint")).to_contain_text(
        "Requested in a turn that read untrusted content: status.example.com")
    page.wait_for_function("state.events?.readyState === EventSource.OPEN")
    page.screenshot(path=str(tmp_path / "approvals.png"))

    # Rejected in Telegram while the page is open: it leaves the list and shows up in the timeline.
    api = FakeTelegram()
    api.updates = [callback_update(1, CHAT, f"sr:r:{req['id']}:{req['token']}")]
    telegram.poll_once(conn, api)
    expect(page.get_by_test_id("approvals")).to_be_hidden()
    expect(page.locator('[data-kind="approval"]').first).to_contain_text(f"Request #{req['id']}")
    expect(page.locator('[data-kind="approval"]').first).to_contain_text("rejected")
