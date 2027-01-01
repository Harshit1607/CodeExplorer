"""In-memory registry of analysis sessions with TTL / size based eviction."""
import threading
import time
from typing import Dict, List, Optional, TYPE_CHECKING

from app.core import config

if TYPE_CHECKING:
    from app.services.streaming_pipeline import StreamingPipeline


class SessionStore:
    """Used from the event loop and from the threads that run sync endpoints (chat, search,
    call graph), so every access to the registry holds a lock: an unguarded sweep iterating
    the dict while another thread adds a session fails with "dictionary changed size"."""

    def __init__(self, ttl_seconds: int, max_sessions: int):
        self.ttl = ttl_seconds
        self.max_sessions = max_sessions
        self._sessions: Dict[str, "StreamingPipeline"] = {}
        self._lock = threading.RLock()

    def get(self, session_id: Optional[str]) -> Optional["StreamingPipeline"]:
        with self._lock:
            self.sweep()
            if not session_id:
                return None
            pipeline = self._sessions.get(session_id)
        if pipeline:
            pipeline.touch()
        return pipeline

    def add(self, session_id: str, pipeline: "StreamingPipeline") -> None:
        with self._lock:
            self.sweep()
            self._sessions[session_id] = pipeline
            self._enforce_limit()

    def sweep(self) -> None:
        """Drop cancelled sessions, and finished ones nobody has touched for `ttl` seconds."""
        now = time.time()
        with self._lock:
            expired = [sid for sid, p in self._sessions.items()
                       if p.is_done and not p.clients and (p.cancelled or now - p.last_access > self.ttl)]
            for sid in expired:
                self._sessions.pop(sid, None)

    def _enforce_limit(self) -> None:
        if len(self._sessions) <= self.max_sessions:
            return
        # Evict the least recently used *finished* sessions first.
        finished = sorted((p.last_access, sid) for sid, p in self._sessions.items()
                          if p.is_done and not p.clients)
        for _, sid in finished[:len(self._sessions) - self.max_sessions]:
            self._sessions.pop(sid, None)

    def _all(self) -> List["StreamingPipeline"]:
        with self._lock:
            return list(self._sessions.values())

    def running_for_client(self, client_key: str) -> List["StreamingPipeline"]:
        """Unfinished analyses started by one client."""
        return [p for p in self._all() if p.running and p.client_key == client_key]

    def __len__(self) -> int:
        return len(self._sessions)


sessions = SessionStore(config.SESSION_TTL_SECONDS, config.MAX_SESSIONS)
