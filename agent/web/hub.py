"""Fan-out of PostgreSQL turn_progress notifications to each signed-in user's browser streams.

One LISTEN connection per web process. A notification names a conversation; the
hub looks up its owner and hands the note to that owner's open streams only.
"""

import asyncio
import json
import logging
from collections.abc import Callable

import psycopg
from starlette.concurrency import run_in_threadpool

from agent import db

log = logging.getLogger(__name__)

QUEUE_SIZE = 1000
MAX_OWNER_CACHE = 10_000
RESYNC = {"k": "resync"}


class Hub:
    def __init__(self, database_url: str, owner_of: Callable[[str], str | None]) -> None:
        self._url = database_url
        self._owner_of = owner_of
        self._subs: dict[str, set[asyncio.Queue]] = {}
        # Owners never change, and CLI conversations never gain one, so caching None is safe too.
        self._owners: dict[str, str | None] = {}
        self.connected = asyncio.Event()

    def subscribe(self, email: str) -> asyncio.Queue:
        queue: asyncio.Queue = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._subs.setdefault(email, set()).add(queue)
        return queue

    def unsubscribe(self, email: str, queue: asyncio.Queue) -> None:
        subs = self._subs.get(email)
        if subs is not None:
            subs.discard(queue)
            if not subs:
                del self._subs[email]

    async def run(self) -> None:
        """LISTEN forever, reconnecting with backoff. Streams are told to resync after a reconnect."""
        backoff = 0.5
        first = True
        while True:
            try:
                async with await psycopg.AsyncConnection.connect(self._url, autocommit=True) as conn:
                    await conn.execute(f"LISTEN {db.PROGRESS_CHANNEL}")
                    self.connected.set()
                    if not first:
                        log.info("LISTEN connection restored")
                        self._broadcast(RESYNC)
                    first, backoff = False, 0.5
                    async for note in conn.notifies():
                        await self._dispatch(note.payload)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - keep listening through database restarts
                self.connected.clear()
                log.error("LISTEN connection lost: %s: %s; retrying in %.1f s", type(exc).__name__, exc, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 10.0)

    async def _dispatch(self, payload: str) -> None:
        try:
            note = json.loads(payload)
            conversation_id = note["c"]
        except (ValueError, KeyError, TypeError):
            log.warning("ignoring malformed progress notification")
            return
        owner = await self._owner(conversation_id)
        if owner is None:
            return
        for queue in list(self._subs.get(owner, ())):
            self._put(queue, note)

    async def _owner(self, conversation_id: str) -> str | None:
        if conversation_id not in self._owners:
            if len(self._owners) >= MAX_OWNER_CACHE:
                self._owners.clear()
            self._owners[conversation_id] = await run_in_threadpool(self._owner_of, conversation_id)
        return self._owners[conversation_id]

    def _broadcast(self, note: dict) -> None:
        for subs in self._subs.values():
            for queue in subs:
                self._put(queue, note)

    @staticmethod
    def _put(queue: asyncio.Queue, note: dict) -> None:
        try:
            queue.put_nowait(note)
        except asyncio.QueueFull:
            # A stalled browser: drop what it missed and tell it to reload state instead.
            while not queue.empty():
                queue.get_nowait()
            queue.put_nowait(RESYNC)
