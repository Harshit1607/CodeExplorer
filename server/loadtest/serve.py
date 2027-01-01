"""
The real CodeExplorer app, instrumented for the load harness (python -m loadtest.serve PORT).

Only the outside world is replaced, so everything the server itself does runs for real
(clone, parsing, call graph, chunking, cache, SSE, chat/search endpoints):

- GitHub: clones and `git ls-remote` reach local fixture repositories through a git
  `url.<fixtures>.insteadOf=https://github.com/` rule the harness passes in the environment;
  the GitHub API metadata request is answered locally.
- Embeddings: a fake model that sleeps LOADTEST_EMBED_MS per chunk (ONNX inference releases
  the GIL the same way) and returns deterministic vectors, so no model download is needed.
- Groq: GROQ_BASE_URL points the official SDK at the harness's mock server.

POST /__loadtest/forget?repo= drops every in-memory copy of a finished analysis (as hours of
other traffic would), so the next request of it is replayed from the on-disk cache.

GET /__loadtest/stats[?reset=1] reports what the harness can't see from outside: event-loop
lag (a 10 ms ticker on the server loop), thread count and RSS peaks, clones started, chunks
embedded and analysis-cache errors (SQLite "database is locked" and the like).
"""
import asyncio
import gc
import hashlib
import logging
import os
import sqlite3
import sys
import threading
import time

import numpy as np
import uvicorn

from app.main import app
from app.services import analysis_cache, streaming_pipeline
from app.services.analysis_cache import analysis_key
from app.services.session_store import sessions
from app.services.streaming_pipeline import StreamingPipeline
from app.services.vector_index import Embedder

TICK = 0.01
EMBED_SECONDS_PER_CHUNK = float(os.getenv("LOADTEST_EMBED_MS", "2")) / 1000
DIM = 384


def _rss_mb() -> float:
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2 ** 20
    except (OSError, ValueError, AttributeError):
        return 0.0


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.clones = 0
        self.embedded_chunks = 0
        self.cache_errors = 0
        self.reset()

    def reset(self):
        self.lags = []
        self.peak_threads = threading.active_count()
        self.peak_rss_mb = _rss_mb()
        self.since = time.monotonic()


stats = Stats()


# --------------------------------------------------------------------- outside world
async def _local_meta(self):
    await asyncio.sleep(0.05)   # an API round trip
    self.repo_meta.update({"name": self.repo_url.rsplit("/", 1)[-1], "description": "load-test fixture",
                           "stars": 0, "language": "Python", "size": 100, "default_branch": "main"})
    self.emit("repo_meta", "Cloning", 2, self.repo_meta)


_real_run_clone = StreamingPipeline._run_clone


def _counting_clone(self, progress):
    with stats.lock:
        stats.clones += 1
    return _real_run_clone(self, progress)


def _vector(text: str) -> "np.ndarray":
    seed = int.from_bytes(hashlib.sha1(text.encode("utf-8", "replace")).digest()[:4], "little")
    v = np.random.default_rng(seed).standard_normal(DIM).astype(np.float32)
    return v / np.linalg.norm(v)


def _embed_documents(cls, texts):
    time.sleep(EMBED_SECONDS_PER_CHUNK * len(texts))
    with stats.lock:
        stats.embedded_chunks += len(texts)
    return np.stack([_vector(t) for t in texts])


def _embed_query(cls, text):
    time.sleep(0.005)
    return _vector(text)


def _counting_print(*args, **kwargs):
    if any("failed" in str(a) for a in args):
        with stats.lock:
            stats.cache_errors += 1
    print(*args, **kwargs)


def install() -> None:
    StreamingPipeline._fetch_repo_meta = _local_meta
    StreamingPipeline._run_clone = _counting_clone
    Embedder.is_enabled = classmethod(lambda cls: True)
    Embedder.get_model = classmethod(lambda cls: object())
    Embedder.embed_documents = classmethod(_embed_documents)
    Embedder.embed_query = classmethod(_embed_query)
    analysis_cache.print = _counting_print   # the cache reports its SQLite errors by printing


# --------------------------------------------------------------------------- stats
def _percentile(values, q):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(q * len(ordered)))]


@app.get("/__loadtest/stats")
async def loadtest_stats(reset: bool = False):
    lags = stats.lags
    out = {
        "window_seconds": round(time.monotonic() - stats.since, 1),
        "loop_lag_ms": {
            "p50": round(_percentile(lags, 0.50) * 1000, 1),
            "p99": round(_percentile(lags, 0.99) * 1000, 1),
            "max": round(max(lags, default=0) * 1000, 1),
            "over_100ms": sum(1 for v in lags if v > 0.1),
            "over_500ms": sum(1 for v in lags if v > 0.5),
        },
        "threads": threading.active_count(),
        "peak_threads": stats.peak_threads,
        "rss_mb": round(_rss_mb(), 1),
        "peak_rss_mb": round(stats.peak_rss_mb, 1),
        "clones": stats.clones,
        "embedded_chunks": stats.embedded_chunks,
        "cache_errors": stats.cache_errors,
    }
    if reset:
        stats.reset()
    return out


@app.post("/__loadtest/forget")
async def loadtest_forget(repo: str):
    cache = analysis_cache.get_cache()
    for _ in range(600):   # the finished run is written to the cache in the background
        with sqlite3.connect(cache.path) as conn:
            if conn.execute("SELECT 1 FROM analyses WHERE repo = ?", (repo,)).fetchone():
                break
        await asyncio.sleep(0.1)
    with sessions._lock:
        for sid in [sid for sid, p in sessions._sessions.items() if p.repo_url == repo and p.is_done]:
            del sessions._sessions[sid]
    prefix = analysis_key(repo, "")
    for key in [k for k in list(streaming_pipeline._live_analyses.keys()) if k.startswith(prefix)]:
        streaming_pipeline._live_analyses.pop(key, None)
    gc.collect()
    return {"ok": True}


async def _monitor():
    n = 0
    while True:
        t = time.perf_counter()
        await asyncio.sleep(TICK)
        stats.lags.append(max(0.0, time.perf_counter() - t - TICK))
        n += 1
        if n % 10 == 0:
            stats.peak_threads = max(stats.peak_threads, threading.active_count())
            stats.peak_rss_mb = max(stats.peak_rss_mb, _rss_mb())


async def main(port: int) -> None:
    slow_ms = float(os.getenv("LOADTEST_SLOW_CALLBACK_MS") or 0)
    if slow_ms:   # log every event-loop step that blocks longer than this (asyncio debug mode)
        logging.basicConfig(level=logging.WARNING)
        loop = asyncio.get_running_loop()
        loop.set_debug(True)
        loop.slow_callback_duration = slow_ms / 1000
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    monitor = asyncio.create_task(_monitor())
    try:
        await server.serve()
    finally:
        monitor.cancel()


if __name__ == "__main__":
    cpus = os.getenv("LOADTEST_CPUS")
    if cpus and hasattr(os, "sched_getaffinity") and hasattr(os, "sched_setaffinity"):
        try:
            requested = int(cpus)
            available = sorted(os.sched_getaffinity(0))
            selected = set(available[:requested]) if requested > 0 else set(available)
            if selected:
                os.sched_setaffinity(0, selected)
            else:
                print("[loadtest] CPU affinity unavailable; running without pinning", flush=True)
        except (OSError, ValueError):
            print("[loadtest] CPU affinity unavailable; running without pinning", flush=True)
    elif cpus:
        print("[loadtest] CPU affinity unavailable; running without pinning", flush=True)
    install()
    asyncio.run(main(int(sys.argv[1])))
