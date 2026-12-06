"""The web server: pages, JSON API, and a server-sent-events stream per signed-in user."""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from agent import budget, config, db
from agent.web import store
from agent.web.auth import Authenticator, AuthError, CloudflareAccessVerifier, User
from agent.web.hub import Hub
from agent.web.settings import WebSettings

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).with_name("static")
HEARTBEAT_S = 15.0
# Kinds after which the user's spend may have changed.
_BUDGET_KINDS = {"model", "done", "failed"}

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "font-src 'self'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
}


class MessageIn(BaseModel):
    message: str


class ResolutionIn(BaseModel):
    resolution: str


def create_app(
    settings: WebSettings | None = None,
    *,
    database_url: str | None = None,
    verifier: CloudflareAccessVerifier | None = None,
) -> FastAPI:
    settings = settings or WebSettings.from_config()
    database_url = database_url or config.DATABASE_URL
    authenticate = Authenticator(settings, verifier)
    pool = ConnectionPool(
        database_url, min_size=1, max_size=10, open=False,
        kwargs={"autocommit": True, "row_factory": dict_row},
    )

    def owner_of(conversation_id: str) -> str | None:
        with pool.connection() as conn:
            return store.conversation_owner(conn, conversation_id)

    hub = Hub(database_url, owner_of)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        pool.open(wait=True, timeout=30)
        with pool.connection() as conn:
            db.apply_schema(conn)
        if settings.dev_mode:
            log.warning("DEV MODE: every request is signed in as %s", settings.dev_user)
        elif settings.missing():
            log.error("sign-in not configured, all requests will get 503: missing %s", ", ".join(settings.missing()))
        task = asyncio.create_task(hub.run())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
            pool.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.hub = hub
    app.state.pool = pool
    app.state.settings = settings

    allowed_hosts = {"127.0.0.1", "localhost", "[::1]"}
    if settings.public_hostname and not settings.dev_mode:
        allowed_hosts.add(settings.public_hostname.lower())
    # Without a public hostname every request gets the "not configured" 503 anyway.
    check_host = settings.dev_mode or bool(settings.public_hostname)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        host = (request.headers.get("host") or "").lower()
        hostname = host if host.endswith("]") else host.rsplit(":", 1)[0]
        if check_host and hostname not in allowed_hosts:
            return JSONResponse({"error": "Unknown host."}, status_code=421)
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        return response

    @app.exception_handler(AuthError)
    async def on_auth_error(request: Request, exc: AuthError) -> Response:
        if request.url.path.startswith("/api/"):
            return JSONResponse({"error": exc.message, "code": "auth"}, status_code=exc.status)
        return HTMLResponse(_error_page(settings, exc), status_code=exc.status)

    @app.exception_handler(store.Rejected)
    async def on_rejected(request: Request, exc: store.Rejected) -> Response:
        headers = {"Retry-After": str(exc.retry_after_s)} if exc.retry_after_s else None
        return JSONResponse({"error": exc.message, "code": exc.code}, status_code=exc.status, headers=headers)

    def current_user(request: Request) -> User:
        return authenticate(request)

    def same_origin(request: Request) -> None:
        """Refuse cross-site writes: the Origin, when sent, must match the Host the request went to."""
        origin = request.headers.get("origin")
        if origin is not None and urlsplit(origin).netloc.lower() != (request.headers.get("host") or "").lower():
            raise store.Rejected(403, "bad_origin", "Cross-site request refused.")
        if "application/json" not in (request.headers.get("content-type") or ""):
            raise store.Rejected(415, "bad_content_type", "Send JSON.")

    @app.get("/healthz")
    def healthz() -> dict[str, Any]:
        return {"ok": True}

    @app.get("/")
    def index(user: User = Depends(current_user)) -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html", headers={"Cache-Control": "no-cache"})

    @app.get("/api/me")
    def me(user: User = Depends(current_user)) -> dict[str, Any]:
        with pool.connection() as conn:
            status = budget.status(conn, user.email)
        return {
            "email": user.email,
            "dev_mode": settings.dev_mode,
            "brand": settings.brand,
            "product_name": settings.product_name,
            "sandbox_label": settings.sandbox_label,
            "max_message_chars": settings.max_message_chars,
            "budget": status.as_dict(),
        }

    @app.get("/api/conversations")
    def conversations(user: User = Depends(current_user)) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"conversations": store.list_conversations(conn, user.email)}

    @app.post("/api/conversations", status_code=201, dependencies=[Depends(same_origin)])
    def create_conversation(body: MessageIn, user: User = Depends(current_user)) -> dict[str, Any]:
        with pool.connection() as conn:
            conversation_id, event_id = store.enqueue_message(conn, settings, user.email, body.message)
            return {"conversation": store.get_conversation(conn, conversation_id, user.email), "event_id": event_id}

    @app.get("/api/conversations/{conversation_id}")
    def conversation(conversation_id: str, user: User = Depends(current_user)) -> dict[str, Any]:
        with pool.connection() as conn:
            row = store.get_conversation(conn, conversation_id, user.email)
            if row is None:
                raise store.Rejected(404, "not_found", "Conversation not found.")
            return {"conversation": row, "turns": store.conversation_turns(conn, conversation_id, user.email)}

    @app.post("/api/conversations/{conversation_id}/messages", status_code=201, dependencies=[Depends(same_origin)])
    def send(conversation_id: str, body: MessageIn, user: User = Depends(current_user)) -> dict[str, Any]:
        with pool.connection() as conn:
            _, event_id = store.enqueue_message(conn, settings, user.email, body.message, conversation_id)
            return {"conversation": store.get_conversation(conn, conversation_id, user.email), "event_id": event_id}

    @app.get("/api/activity")
    def activity(user: User = Depends(current_user)) -> dict[str, Any]:
        with pool.connection() as conn:
            return {"items": store.activity(conn, user.email), "schedules": store.schedules_view(conn, user.email),
                    "deliveries": store.unresolved_deliveries(conn, user.email),
                    "approvals": store.pending_approvals(conn, user.email)}

    @app.post("/api/deliveries/{outbox_id}/resolve", dependencies=[Depends(same_origin)])
    def resolve_delivery(outbox_id: int, body: ResolutionIn, user: User = Depends(current_user)) -> dict[str, Any]:
        with pool.connection() as conn:
            store.resolve_delivery(conn, user.email, outbox_id, body.resolution)
            return {"deliveries": store.unresolved_deliveries(conn, user.email)}

    @app.post("/api/schedules/{schedule_id}/delete", dependencies=[Depends(same_origin)])
    def delete_schedule(schedule_id: int, user: User = Depends(current_user)) -> dict[str, Any]:
        with pool.connection() as conn:
            store.delete_schedule(conn, user.email, schedule_id)
            return {"schedules": store.schedules_view(conn, user.email)}

    @app.get("/api/stream")
    async def stream(request: Request, user: User = Depends(current_user)) -> StreamingResponse:
        queue = hub.subscribe(user.email)

        async def events() -> AsyncIterator[str]:
            try:
                yield "retry: 2000\n\n"
                yield _sse("ready", {})
                while True:
                    try:
                        note = await asyncio.wait_for(queue.get(), timeout=HEARTBEAT_S)
                    except TimeoutError:
                        if await request.is_disconnected():
                            return
                        yield ": ping\n\n"
                        continue
                    batch = [note]
                    while not queue.empty() and len(batch) < 500:
                        batch.append(queue.get_nowait())
                    for chunk in await run_in_threadpool(render_batch, batch, user.email):
                        yield chunk
            finally:
                hub.unsubscribe(user.email, queue)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    def render_batch(batch: list[dict[str, Any]], email: str) -> list[str]:
        """Turn a burst of notifications into SSE messages: deltas as-is, then one fresh
        snapshot per changed turn and conversation, then the budget if it may have moved."""
        out: list[str] = []
        event_ids: dict[int, None] = {}
        conversation_ids: dict[str, None] = {}
        budget_changed = False
        for note in batch:
            kind = note.get("k")
            if kind == "resync":
                return [_sse("resync", {})]
            if kind == "delta":
                out.append(_sse("delta", {"conversation_id": note["c"], "event_id": note["e"],
                                          "attempt": note["attempt"],
                                          "step": note.get("step"), "text": note.get("text", "")}))
                continue
            if note.get("e") is not None:
                event_ids[note["e"]] = None
            conversation_ids[note["c"]] = None
            budget_changed |= kind in _BUDGET_KINDS
        if not event_ids and not conversation_ids:
            return out
        with pool.connection() as conn:
            for event_id in event_ids:
                snapshot = store.turn(conn, event_id, email)
                if snapshot is not None:
                    out.append(_sse("turn", snapshot))
            for conversation_id in conversation_ids:
                row = store.get_conversation(conn, conversation_id, email)
                if row is not None:
                    out.append(_sse("conversation", row))
            if budget_changed:
                out.append(_sse("budget", budget.status(conn, email).as_dict()))
        return out

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, separators=(',', ':'))}\n\n"


def _error_page(settings: WebSettings, exc: AuthError) -> str:
    import html

    title = {401: "Sign in required", 403: "No access", 503: "Not available"}.get(exc.status, "Error")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · {html.escape(settings.product_name)}</title>
<link rel="stylesheet" href="/static/style.css"></head>
<body class="error-page"><main class="error-card" data-testid="auth-error">
<h1>{html.escape(title)}</h1><p>{html.escape(exc.message)}</p>
<p class="muted">{html.escape(settings.brand)} · {html.escape(settings.product_name)} is invite-only.
If you think you should have access, ask the person who invited you.</p>
</main></body></html>"""
