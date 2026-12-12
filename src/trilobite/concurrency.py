"""Global concurrency gate for automatically created sessions.

Subagents and WBS auto sessions are produced in batches by the program, so a
single ``task`` call or one scheduler tick can otherwise fire dozens of runs at
the upstream API at once. ``AutoSessionLimiter`` is one process-wide counter for
exactly those sessions; hand-made sessions never touch it.

Two acquisition styles exist on purpose:

* ``acquire()`` blocks (a subagent waits its turn inside a ``task`` call),
* ``try_acquire()`` does not (the 1s scheduler tick must never stall; it just
  comes back next tick).

``yield_slot()`` lets a parent that is waiting for its children hand its own
quota back first, which is what keeps parent/child pairs from deadlocking.
"""

import asyncio
import logging

_log = logging.getLogger(__name__)

DEFAULT_LIMIT = 4


class AutoSessionLimiter:
    def __init__(self, limit: int = DEFAULT_LIMIT):
        self.limit = max(1, int(limit))
        self.running = 0
        self.waiting = 0
        self._waiters: list[asyncio.Future] = []

    def try_acquire(self) -> bool:
        """Take a slot without blocking; ``False`` means "come back later"."""
        if self.running < self.limit:
            self.running += 1
            return True
        return False

    async def acquire(self) -> None:
        if self.try_acquire():
            return
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self.waiting += 1
        self._waiters.append(fut)
        try:
            await fut
        finally:
            self.waiting -= 1
            if fut in self._waiters:
                self._waiters.remove(fut)
                if not fut.done():
                    fut.cancel()

    def release(self) -> None:
        if self.running <= 0:
            return
        # Hand the freed slot straight to the oldest waiter, keeping the count.
        while self._waiters:
            fut = self._waiters.pop(0)
            if not fut.done():
                fut.set_result(True)
                return
        self.running -= 1

    def yield_slot(self) -> None:
        """Hand the current run's slot back (used before waiting on children)."""
        self.release()

    def snapshot(self) -> dict:
        return {"running": self.running, "limit": self.limit, "queued": self.waiting}


def create_limiter(config: dict) -> AutoSessionLimiter:
    raw = config.get("max_auto_sessions", DEFAULT_LIMIT)
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        _log.warning(
            "invalid max_auto_sessions %r; falling back to %s", raw, DEFAULT_LIMIT
        )
        limit = DEFAULT_LIMIT
    if limit < 1:
        _log.warning("max_auto_sessions must be >= 1; falling back to %s", DEFAULT_LIMIT)
        limit = DEFAULT_LIMIT
    return AutoSessionLimiter(limit)
