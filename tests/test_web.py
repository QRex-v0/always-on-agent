"""Web server tests: sign-in, allowlist, ownership, budgets, rate limits, turn views, and the SSE stream.

Runs against TEST_DATABASE_URL with FakeLLM: no API calls, no Cloudflare.
"""

import dataclasses
import json
import threading
import time

import httpx
import jwt
import pytest
import uvicorn
from anthropic.types import TextBlock
from fastapi.testclient import TestClient

from agent import config, db
from agent.cli import dev_mode_problem
from agent.sandbox import LocalSandbox
from agent.web.app import create_app
from agent.web.auth import CloudflareAccessVerifier
from agent.web.settings import WebSettings
from agent.worker import process_one
from test_loop import FakeLLM, bash_call, make_response
from test_progress import StreamingFakeLLM
from webtest_helpers import AUD, TEAM_DOMAIN, FakeKeySource, make_token, new_key

HOST = "agent.example.test"
ALICE, BOB, CAROL = "alice@example.com", "bob@example.com", "carol@example.com"

SETTINGS = WebSettings(
    public_hostname=HOST,
    team_domain=TEAM_DOMAIN,
    aud=AUD,
    allowed_emails=frozenset({ALICE, BOB}),
    rate_per_minute=100,
    rate_per_hour=1000,
)


def verifier() -> CloudflareAccessVerifier:
    return CloudflareAccessVerifier(TEAM_DOMAIN, AUD, keys=FakeKeySource())


def as_user(email: str) -> dict[str, str]:
    return {"Cf-Access-Jwt-Assertion": make_token(email)}


@pytest.fixture
def conn():
    with db.connect(config.TEST_DATABASE_URL) as c:
        db.apply_schema(c)
        c.execute("TRUNCATE llm_calls, action_log, messages, events, conversations RESTART IDENTITY CASCADE")
        yield c


def make_client(settings: WebSettings = SETTINGS) -> TestClient:
    app = create_app(settings, database_url=config.TEST_DATABASE_URL, verifier=verifier())
    return TestClient(app, base_url="http://127.0.0.1" if settings.dev_mode else f"http://{HOST}")


@pytest.fixture
def client(conn):
    with make_client() as c:
        yield c


def post(client, path: str, email: str, message: str, **headers) -> httpx.Response:
    return client.post(path, json={"message": message}, headers={**as_user(email), **headers})


# Sign-in
def test_request_without_access_token_is_refused(client):
    r = client.get("/api/me")
    assert r.status_code == 401
    assert "not signed in" in r.json()["error"]
    page = client.get("/")
    assert page.status_code == 401
    assert 'data-testid="auth-error"' in page.text


def test_allowlisted_user_is_signed_in(client):
    r = client.get("/api/me", headers=as_user(ALICE))
    assert r.status_code == 200
    body = r.json()
    assert body["email"] == ALICE
    assert body["dev_mode"] is False
    assert body["budget"]["user_budget"] == config.USER_DAILY_BUDGET_USD


def test_email_is_compared_case_insensitively(client):
    assert client.get("/api/me", headers=as_user("Alice@Example.COM")).json()["email"] == ALICE


def test_verified_user_not_on_the_allowlist_is_refused(client):
    r = client.get("/api/me", headers=as_user(CAROL))
    assert r.status_code == 403
    assert r.json()["error"] == f"You're signed in as {CAROL}, but that email isn't on the invite list."
    page = client.get("/", headers=as_user(CAROL))
    assert page.status_code == 403 and "invite list" in page.text


@pytest.mark.parametrize(
    "token",
    [
        pytest.param(lambda: make_token(ALICE, aud="another-app"), id="wrong-audience"),
        pytest.param(lambda: make_token(ALICE, iss="https://evil.cloudflareaccess.com"), id="wrong-issuer"),
        pytest.param(lambda: make_token(ALICE, expires_in=-120), id="expired"),
        pytest.param(lambda: make_token(ALICE, key=new_key()), id="signed-by-another-key"),
        pytest.param(lambda: make_token(ALICE, kid="unknown"), id="unknown-key-id"),
        pytest.param(lambda: make_token(None), id="no-email"),
        pytest.param(
            lambda: jwt.encode({"email": ALICE, "aud": AUD, "iss": f"https://{TEAM_DOMAIN}", "exp": 2**31},
                               None, algorithm="none", headers={"kid": "k1"}),
            id="alg-none",
        ),
        pytest.param(lambda: "not-a-jwt", id="garbage"),
    ],
)
def test_invalid_tokens_are_refused(client, token):
    r = client.get("/api/me", headers={"Cf-Access-Jwt-Assertion": token()})
    assert r.status_code == 403
    assert "@" not in r.json()["error"] or "no email" in r.json()["error"]


def test_identity_headers_other_than_the_jwt_are_ignored(client):
    r = client.get("/api/me", headers={"Cf-Access-Authenticated-User-Email": ALICE})
    assert r.status_code == 401


def test_unconfigured_server_refuses_everyone(conn):
    settings = dataclasses.replace(SETTINGS, aud=None, allowed_emails=frozenset())
    with make_client(settings) as c:
        r = c.get("/api/me", headers=as_user(ALICE))
    assert r.status_code == 503
    assert "missing CF_ACCESS_AUD, ALLOWED_EMAILS" in r.json()["error"]


def test_unknown_host_is_refused(client):
    r = client.get("/api/me", headers={**as_user(ALICE), "Host": "evil.example"})
    assert r.status_code == 421


def test_health_check_needs_no_sign_in(client):
    assert client.get("/healthz").json() == {"ok": True}


def test_responses_carry_security_headers(client):
    r = client.get("/api/me", headers=as_user(ALICE))
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


# Dev mode
def test_dev_mode_signs_in_the_dev_user(conn):
    with make_client(dataclasses.replace(SETTINGS, dev_user="dev@localhost")) as c:
        r = c.get("/api/me")
    assert r.status_code == 200
    assert r.json() == r.json() | {"email": "dev@localhost", "dev_mode": True}


def test_dev_mode_refuses_non_loopback_hosts(conn):
    with make_client(dataclasses.replace(SETTINGS, dev_user="dev@localhost")) as c:
        assert c.get("/api/me", headers={"Host": HOST}).status_code == 421


@pytest.mark.parametrize("header", ["Cf-Ray", "Cf-Connecting-Ip", "Cf-Access-Jwt-Assertion", "CDN-Loop"])
def test_dev_mode_refuses_requests_that_came_through_cloudflare(conn, header):
    with make_client(dataclasses.replace(SETTINGS, dev_user="dev@localhost")) as c:
        r = c.get("/api/me", headers={header: "x"})
    assert r.status_code == 403
    assert "dev mode" in r.json()["error"]


def test_dev_mode_is_refused_off_loopback_or_on_the_production_port():
    assert dev_mode_problem("127.0.0.1", 8788, 8787) is None
    assert "loopback" in dev_mode_problem("0.0.0.0", 8788, 8787)
    assert "WEB_PORT" in dev_mode_problem("127.0.0.1", 8787, 8787)


def test_dev_user_is_never_read_from_the_environment(monkeypatch):
    monkeypatch.setenv("DEV_USER", "dev@localhost")
    monkeypatch.setenv("AGENT_DEV_USER", "dev@localhost")
    assert WebSettings.from_config().dev_mode is False


def test_cli_refuses_dev_mode_on_a_public_address(capsys):
    from agent import cli

    assert cli.main(["web", "--dev-user", "dev@localhost", "--host", "0.0.0.0"]) == 2
    assert "refusing to start" in capsys.readouterr().err


# Conversations and ownership
def test_new_conversation_is_created_with_its_first_message(client, conn):
    r = post(client, "/api/conversations", ALICE, "  Create fib.py that prints   fibonacci numbers  ")
    assert r.status_code == 201
    conversation = r.json()["conversation"]
    assert conversation["id"].startswith("w-")
    assert conversation["title"] == "Create fib.py that prints fibonacci numbers"
    assert conversation["busy"] is True
    assert conversation["sandbox_state"] == "asleep"
    event = conn.execute("SELECT * FROM events WHERE id = %s", (r.json()["event_id"],)).fetchone()
    assert (event["conversation_id"], event["payload"], event["status"]) == (
        conversation["id"], "Create fib.py that prints   fibonacci numbers", "pending",
    )


def test_long_first_message_gives_a_short_title(client):
    r = post(client, "/api/conversations", ALICE, "word " * 50)
    title = r.json()["conversation"]["title"]
    assert len(title) <= 60 and title.endswith("…")


def test_users_see_only_their_own_conversations(client):
    alice_id = post(client, "/api/conversations", ALICE, "alice's secret").json()["conversation"]["id"]
    post(client, "/api/conversations", BOB, "bob's question")

    alice_list = client.get("/api/conversations", headers=as_user(ALICE)).json()["conversations"]
    bob_list = client.get("/api/conversations", headers=as_user(BOB)).json()["conversations"]
    assert [c["title"] for c in alice_list] == ["alice's secret"]
    assert [c["title"] for c in bob_list] == ["bob's question"]

    assert client.get(f"/api/conversations/{alice_id}", headers=as_user(BOB)).status_code == 404
    r = post(client, f"/api/conversations/{alice_id}/messages", BOB, "let me in")
    assert r.status_code == 404
    assert client.get(f"/api/conversations/{alice_id}", headers=as_user(ALICE)).status_code == 200


def test_second_message_waits_for_the_running_turn(client, conn, tmp_path):
    conversation_id = post(client, "/api/conversations", ALICE, "first").json()["conversation"]["id"]
    r = post(client, f"/api/conversations/{conversation_id}/messages", ALICE, "second")
    assert r.status_code == 409
    assert "still working" in r.json()["error"]

    process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), FakeLLM([text("ok")]), runs_dir=tmp_path)
    r = post(client, f"/api/conversations/{conversation_id}/messages", ALICE, "second")
    assert r.status_code == 201


@pytest.mark.parametrize("message,code", [("   ", "empty"), ("x" * 8001, "too_long")])
def test_invalid_messages_are_refused(client, message, code):
    r = post(client, "/api/conversations", ALICE, message)
    assert (r.status_code, r.json()["code"]) == (400, code)


def test_cross_site_writes_are_refused(client):
    r = post(client, "/api/conversations", ALICE, "hi", Origin="https://evil.example")
    assert r.status_code == 403
    r = client.post("/api/conversations", content="message=hi",
                    headers={**as_user(ALICE), "Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 415
    assert post(client, "/api/conversations", ALICE, "hi", Origin=f"http://{HOST}").status_code == 201


# Budgets and rate limits
def spend(conn, email: str, usd: float) -> None:
    conn.execute("INSERT INTO conversations (id, owner_email, title) VALUES ('spent-' || %s, %s, 'old') "
                 "ON CONFLICT DO NOTHING", (email, email))
    event_id = conn.execute("INSERT INTO events (conversation_id, payload, status) VALUES ('spent-' || %s, 'x', 'done') "
                            "RETURNING id", (email,)).fetchone()["id"]
    conn.execute("INSERT INTO llm_calls (event_id, step_no, input_tokens, output_tokens, cost_usd, attempt) "
                 "VALUES (%s, 1, 0, 0, %s, 1)", (event_id, usd))


def test_over_budget_user_is_refused_with_an_explanation(client, conn, monkeypatch):
    monkeypatch.setattr(config, "USER_DAILY_BUDGET_USD", 0.25)
    spend(conn, ALICE, 0.25)
    before = conn.execute("SELECT count(*) AS n FROM events").fetchone()["n"]

    r = post(client, "/api/conversations", ALICE, "one more please")

    assert r.status_code == 402
    assert r.json()["code"] == "over_budget"
    assert r.json()["error"].startswith("You've used $0.25 of your $0.25 daily budget. It resets at 00:00 UTC")
    assert conn.execute("SELECT count(*) AS n FROM events").fetchone()["n"] == before
    me = client.get("/api/me", headers=as_user(ALICE)).json()["budget"]
    assert me["left"] == 0 and me["exceeded"]
    # Bob has his own budget.
    assert post(client, "/api/conversations", BOB, "hi").status_code == 201


def test_global_budget_refuses_everyone(client, conn, monkeypatch):
    monkeypatch.setattr(config, "GLOBAL_DAILY_BUDGET_USD", 0.10)
    spend(conn, ALICE, 0.10)
    r = post(client, "/api/conversations", BOB, "hi")
    assert r.status_code == 402
    assert "shared daily budget for all users" in r.json()["error"]


def test_rate_limit_per_minute(conn):
    with make_client(dataclasses.replace(SETTINGS, rate_per_minute=2)) as c:
        assert post(c, "/api/conversations", ALICE, "1").status_code == 201
        assert post(c, "/api/conversations", ALICE, "2").status_code == 201
        r = post(c, "/api/conversations", ALICE, "3")
        assert r.status_code == 429
        assert r.json()["error"].startswith("You can send 2 messages per minute. Try again in ")
        assert 1 <= int(r.headers["Retry-After"]) <= 61
        assert post(c, "/api/conversations", BOB, "bob is not limited by alice").status_code == 201


def test_conversation_cap_is_per_user_and_allows_followups(conn):
    with make_client(dataclasses.replace(SETTINGS, max_conversations_per_user=1)) as c:
        first = post(c, "/api/conversations", ALICE, "first")
        cid = first.json()["conversation"]["id"]
        assert first.status_code == 201
        refused = post(c, "/api/conversations", ALICE, "second")
        assert refused.status_code == 409 and refused.json()["code"] == "conversation_limit"
        assert post(c, "/api/conversations", BOB, "other user").status_code == 201
        conn.execute("UPDATE events SET status = 'done' WHERE conversation_id = %s", (cid,))
        assert post(c, f"/api/conversations/{cid}/messages", ALICE, "follow-up").status_code == 201


def test_rate_limit_holds_under_concurrent_requests(conn):
    with make_client(dataclasses.replace(SETTINGS, rate_per_minute=3)) as c:
        results: list[int] = []

        def send(i: int) -> None:
            results.append(post(c, "/api/conversations", ALICE, f"m{i}").status_code)

        threads = [threading.Thread(target=send, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert sorted(results) == [201] * 3 + [429] * 5


# Turn views
def text(t: str):
    return make_response(TextBlock(type="text", text=t), stop_reason="end_turn", input_tokens=100, output_tokens=20)


def test_conversation_view_shows_steps_tools_and_stats(client, conn, tmp_path):
    conversation_id = post(client, "/api/conversations", ALICE, "run it").json()["conversation"]["id"]
    llm = FakeLLM([
        make_response(TextBlock(type="text", text="Running."), bash_call("toolu_1", "echo hi; echo oops >&2; exit 3"),
                      stop_reason="tool_use", input_tokens=50, output_tokens=10, cache_read_input_tokens=5),
        text("It exited with 3."),
    ])
    process_one(conn, LocalSandbox(tmp_path / "ws", require_approval=False), llm, runs_dir=tmp_path)

    body = client.get(f"/api/conversations/{conversation_id}", headers=as_user(ALICE)).json()
    assert body["conversation"]["steps"] == 2 and body["conversation"]["busy"] is False
    (turn,) = body["turns"]
    assert (turn["message"], turn["status"], turn["stop_reason"], turn["error"]) == ("run it", "done", "end_turn", None)
    step1, step2 = turn["steps"]
    assert step1["text"] == "Running." and step2["text"] == "It exited with 3."
    (tool,) = step1["tools"]
    assert tool["name"] == "bash" and tool["args"] == {"command": "echo hi; echo oops >&2; exit 3"}
    assert (tool["status"], tool["exit_code"], tool["output"], tool["stderr"]) == ("done", 3, "hi\n", "oops\n")
    assert tool["duration_ms"] is not None
    stats = turn["stats"]
    assert stats["model_calls"] == 2
    assert (stats["tokens_in"], stats["tokens_out"]) == (155, 30)
    assert stats["enqueue_to_claim_ms"] >= 0 and stats["total_ms"] >= 0


def test_retried_turn_shows_only_the_latest_attempt(client, conn, tmp_path):
    conversation_id = post(client, "/api/conversations", ALICE, "go").json()["conversation"]["id"]

    class FailsAfterTool(FakeLLM):
        def complete(self, system, messages, tools):
            if self.calls:
                raise ConnectionError("connection reset")
            return super().complete(system, messages, tools)

    sandbox = LocalSandbox(tmp_path / "ws", require_approval=False)
    process_one(conn, sandbox, FailsAfterTool([make_response(bash_call("t1", "echo one"), stop_reason="tool_use")]),
                runs_dir=tmp_path)
    turn = client.get(f"/api/conversations/{conversation_id}", headers=as_user(ALICE)).json()["turns"][0]
    assert turn["status"] == "pending" and turn["error"] == "The last attempt failed; retrying."
    # Until attempt 2 is claimed, the failed attempt stays visible under the "retrying" note.
    assert [t["args"]["command"] for t in turn["steps"][0]["tools"]] == ["echo one"]

    process_one(conn, sandbox, FakeLLM([text("second try")]), runs_dir=tmp_path)
    turn = client.get(f"/api/conversations/{conversation_id}", headers=as_user(ALICE)).json()["turns"][0]
    assert (turn["status"], turn["attempt"]) == ("done", 2)
    assert [s["text"] for s in turn["steps"]] == ["second try"]


def test_internal_errors_are_not_shown_to_users(client, conn, tmp_path):
    conversation_id = post(client, "/api/conversations", ALICE, "go").json()["conversation"]["id"]
    conn.execute("UPDATE events SET status = 'failed', error = 'psycopg.OperationalError: secret detail'")
    turn = client.get(f"/api/conversations/{conversation_id}", headers=as_user(ALICE)).json()["turns"][0]
    assert "secret detail" not in json.dumps(turn)
    assert "internal error" in turn["error"]


# Live stream (a real server, so the SSE response actually streams)
@pytest.fixture
def live_server(conn):
    app = create_app(SETTINGS, database_url=config.TEST_DATABASE_URL, verifier=verifier())
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    port = server.servers[0].sockets[0].getsockname()[1]
    hub = app.state.hub
    while not hub.connected.is_set():
        assert time.monotonic() < deadline, "hub did not connect"
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(timeout=10)


def read_sse(lines, until, timeout_s: float = 10.0) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    name = None
    deadline = time.monotonic() + timeout_s
    for line in lines:
        assert time.monotonic() < deadline, f"timed out; got {[e[0] for e in events]}"
        if line.startswith("event: "):
            name = line[7:]
        elif line.startswith("data: ") and name:
            events.append((name, json.loads(line[6:])))
            if until(events):
                return events
    raise AssertionError("stream ended")


def test_stream_delivers_deltas_turn_snapshots_and_budget(live_server, conn, tmp_path, monkeypatch):
    monkeypatch.setattr("agent.worker.DELTA_FLUSH_S", 0.0)
    base = live_server
    alice_id = post(httpx, f"{base}/api/conversations", ALICE, "hello").json()["conversation"]["id"]
    bob_id = post(httpx, f"{base}/api/conversations", BOB, "bob's turn").json()["conversation"]["id"]

    with httpx.stream("GET", f"{base}/api/stream", headers=as_user(ALICE), timeout=15) as r:
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("text/event-stream")
        lines = r.iter_lines()
        assert next(lines) == "retry: 2000"

        def run_turns():
            sandbox = LocalSandbox(tmp_path / "ws", require_approval=False)
            with db.connect(config.TEST_DATABASE_URL) as worker_conn:
                process_one(worker_conn, sandbox, StreamingFakeLLM([text("Hello there, Alice!")]), runs_dir=tmp_path)
                process_one(worker_conn, sandbox, StreamingFakeLLM([text("Hi Bob")]), runs_dir=tmp_path)

        threading.Thread(target=run_turns).start()
        events = read_sse(lines, lambda ev: any(n == "budget" for n, _ in ev)
                          and any(n == "conversation" and d["busy"] is False for n, d in ev))

    names = [n for n, _ in events]
    deltas = [d for n, d in events if n == "delta"]
    assert "".join(d["text"] for d in deltas) == "Hello there, Alice!"
    assert {d["conversation_id"] for d in deltas} == {alice_id}
    final = [d for n, d in events if n == "turn"][-1]
    assert final["status"] == "done" and final["steps"][0]["text"] == "Hello there, Alice!"
    assert names.index("delta") < len(names) - 1 - names[::-1].index("turn")
    # Nothing from Bob's conversation reached Alice's stream.
    assert bob_id not in json.dumps(events)


def test_stream_requires_sign_in(live_server):
    assert httpx.get(f"{live_server}/api/stream").status_code == 401
    assert httpx.get(f"{live_server}/api/stream", headers=as_user(CAROL)).status_code == 403
