"""
Admission for the expensive part of an analysis: clone, parsing, embedding.

At most MAX_CONCURRENT_ANALYSES analyses do that work at once. Later ones wait here, first come
first served, instead of being turned away, and are told their place in line whenever it changes.
Only a fresh run waits: an analysis served from the cache, or one that shows another session's
run of the same commit, does none of that work and never queues.

Every method is called on the event loop thread.
"""
import asyncio
from typing import Callable, List, Optional, Set, Tuple

from app.core import config

BUSY_RETRY_SECONDS = 60

# (position in line starting at 1, people waiting, analyses running)
PositionCallback = Callable[[int, int, int], None]


class QueueFull(Exception):
    """Every slot is busy and MAX_QUEUED_ANALYSES analyses are already waiting."""


def busy_message() -> str:
    if config.MAX_QUEUED_ANALYSES > 0:
        return ("The server is busy: every analysis slot is taken and the waiting line is full. "
                "Please try again in a few minutes.")
    return "The server is busy analyzing other repositories. Please try again in a minute."


class AnalysisQueue:
    def __init__(self):
        self._running: Set[object] = set()
        self._waiting: List[Tuple[object, asyncio.Future, Optional[PositionCallback]]] = []

    @staticmethod
    def limit() -> int:
        return max(1, config.MAX_CONCURRENT_ANALYSES)

    @property
    def running(self) -> int:
        return len(self._running)

    @property
    def waiting(self) -> int:
        return len(self._waiting)

    def full(self) -> bool:
        """A new fresh run would be refused: every slot busy, and the line at its limit."""
        return len(self._running) >= self.limit() and len(self._waiting) >= max(0, config.MAX_QUEUED_ANALYSES)

    def position(self, owner: object) -> Optional[int]:
        for i, (waiter, _, _) in enumerate(self._waiting):
            if waiter is owner:
                return i + 1
        return None

    async def acquire(self, owner: object, on_position: Optional[PositionCallback] = None) -> None:
        """Return once `owner` may start; until then `on_position` hears about every move in line.
        Cancelling the waiting task leaves the line (or gives back a slot granted meanwhile).
        Raises QueueFull when the line is already full."""
        if owner in self._running:
            return
        if not self._waiting and len(self._running) < self.limit():
            self._running.add(owner)
            return
        if self.full():
            raise QueueFull()
        granted = asyncio.get_running_loop().create_future()
        self._waiting.append((owner, granted, on_position))
        self._announce()
        try:
            await granted
        except BaseException:
            if granted.done() and not granted.cancelled():
                self.release(owner)   # the slot arrived just as the wait was cancelled
            else:
                self._leave_line(owner)
            raise

    def release(self, owner: object) -> None:
        """`owner` is finished (or gave up): its slot goes to the next in line. Idempotent."""
        self._running.discard(owner)
        self._leave_line(owner)

    def _leave_line(self, owner: object) -> None:
        self._waiting = [w for w in self._waiting if w[0] is not owner]
        self._grant()

    def _grant(self) -> None:
        while self._waiting and len(self._running) < self.limit():
            owner, granted, _ = self._waiting.pop(0)
            if granted.done():   # cancelled meanwhile
                continue
            self._running.add(owner)
            granted.set_result(None)
        self._announce()

    def _announce(self) -> None:
        waiting = len(self._waiting)
        for i, (_, granted, on_position) in enumerate(self._waiting):
            if on_position and not granted.done():
                on_position(i + 1, waiting, len(self._running))

    def reset(self) -> None:
        """Forget every analysis (tests)."""
        self._running.clear()
        self._waiting.clear()


analysis_queue = AnalysisQueue()
