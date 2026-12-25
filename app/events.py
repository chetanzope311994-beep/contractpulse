"""In-process publish/subscribe, delivered to browsers as server-sent events."""

import asyncio
import json
from collections import defaultdict
from collections.abc import AsyncIterator

HEARTBEAT_SECONDS = 15


class Broker:
    def __init__(self) -> None:
        self.subscribers: dict[int, set[asyncio.Queue[str]]] = defaultdict(set)

    def publish(self, user_id: int, **data) -> None:
        message = f"data: {json.dumps(data)}\n\n"
        for queue in self.subscribers.get(user_id, ()):
            # A full queue belongs to a stalled browser, which reloads on reconnect.
            if not queue.full():
                queue.put_nowait(message)

    async def stream(self, user_id: int) -> AsyncIterator[str]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self.subscribers[user_id].add(queue)
        try:
            yield "retry: 3000\n\n"
            while True:
                try:
                    yield await asyncio.wait_for(queue.get(), HEARTBEAT_SECONDS)
                except TimeoutError:
                    yield ": keep-alive\n\n"
        finally:
            self.subscribers[user_id].discard(queue)
            if not self.subscribers[user_id]:
                del self.subscribers[user_id]


broker = Broker()
