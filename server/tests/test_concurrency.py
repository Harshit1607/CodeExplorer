"""
Several people at once: analyses beyond the global limit wait in line (and see their position)
instead of being refused, people analyzing the same commit at the same time share one run, all
analyses share one bounded thread pool, and a used-up AI quota (shared by every user) is
answered at once with a clear message instead of a minute-long wait per question.
"""
import asyncio
import json
import re
import subprocess
import sys
import threading
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api import analyze as analyze_api
from app.core import config, rate_limit
from app.core.rate_limit import RateLimiter, limiter, parse_limits
from app.main import app
from app.services import ai_analyzer, chat_service, streaming_pipeline
from app.services.analysis_queue import AnalysisQueue, analysis_queue
from app.services.llm import client_kwargs, llm_cooldown, map_llm_error
from app.services.semantic_search import expand_query, keyword_search
from app.services.session_store import SessionStore, sessions
from app.services.streaming_pipeline import PipelineError, StreamingPipeline

REPO = "https://github.com/pallets/itsdangerous"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CLONE_DIR", str(tmp_path / "clones"))
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(config, "VECTOR_SEARCH_ENABLED", False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    sessions._sessions.clear()
    limiter.reset()
    yield
    sessions._sessions.clear()


def _events(pipeline):
    return [json.loads(m[len("data: "):]) for m in pipeline.history]


def _drain(q: asyncio.Queue):
    """Every event a viewer received so far (coalesced events included, unlike the history)."""
    out = []
    while not q.empty():
        msg, _terminal = q.get_nowait()
        out.append(json.loads(msg[len("data: "):]))
    return out


def _positions(received):
    return [e["data"]["position"] for e in received if e["event"] == "queued"]


async def _until(predicate, timeout=10.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


def _stub_pipeline(gate: asyncio.Event, started: list, name: str) -> StreamingPipeline:
    """A pipeline whose stages are stubs: no network, no clone. Its "clone" waits for `gate`."""
    p = StreamingPipeline(REPO, str(uuid.uuid4()))

    async def nothing(*_a):
        return None

    async def clone():
        started.append(name)
        await gate.wait()

    p._load_cached = nothing
    p._fetch_repo_meta = nothing
    p._clone_repo = clone
    p._scan_files = nothing
    p._run_deep_analysis = nothing
    p._generate_ai_report = nothing
    p._build_search_index = nothing
    return p


# --------------------------------------------------------------------------- the line
def test_analyses_beyond_the_limit_wait_in_line_and_see_their_position(monkeypatch):
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 1)

    async def scenario():
        gate, started = asyncio.Event(), []
        pipelines = [_stub_pipeline(gate, started, n) for n in ("first", "second", "third")]
        queues = []
        for p in pipelines:
            queues.append(p.subscribe()[1])
            p.start()
            await asyncio.sleep(0.01)
        await _until(lambda: analysis_queue.waiting == 2)
        assert started == ["first"]
        gate.set()
        await _until(lambda: all(p.is_done for p in pipelines))
        return started, pipelines, [_drain(q) for q in queues]

    started, pipelines, received = asyncio.run(scenario())
    assert started == ["first", "second", "third"]   # first come, first served
    assert _positions(received[0]) == []
    assert _positions(received[1]) == [1]
    assert _positions(received[2]) == [2, 1]
    queued = next(e for e in received[2] if e["event"] == "queued")
    assert queued["data"] == {"position": 2, "waiting": 2, "running": 1, "slots": 1}
    for p in pipelines:
        assert _events(p)[-1]["event"] == "analysis_complete"
    assert analysis_queue.running == 0 and analysis_queue.waiting == 0


def test_started_waiter_does_not_replay_stale_queue_state(monkeypatch):
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 1)
    monkeypatch.setattr(config, "MAX_QUEUED_ANALYSES", 1)

    async def scenario():
        blocker = object()
        analysis_queue._running = {blocker}
        pipeline = StreamingPipeline(REPO, str(uuid.uuid4()))
        pipeline.emit("clone_progress", "Cloning", 1, {"phase": "Checking"})
        pipeline.emit("repo_meta", "Cloning", 2, {"name": "demo"})
        waiter = asyncio.create_task(pipeline._wait_for_slot())
        await asyncio.sleep(0)
        waiting_history, _ = pipeline.subscribe()
        analysis_queue.release(blocker)
        await waiter
        started_history, _ = pipeline.subscribe()
        analysis_queue.release(pipeline)
        return waiting_history, started_history

    waiting, started = asyncio.run(scenario())
    waiting_events = [json.loads(raw[len("data: "):])["event"] for raw in waiting]
    started_events = [json.loads(raw[len("data: "):])["event"] for raw in started]
    assert waiting_events == ["clone_progress", "repo_meta", "queued"]
    assert started_events == ["clone_progress", "repo_meta"]


def test_shared_follower_drops_queue_state_when_leader_starts(monkeypatch):
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 1)
    monkeypatch.setattr(config, "MAX_QUEUED_ANALYSES", 1)

    async def scenario():
        blocker = object()
        analysis_queue._running = {blocker}
        leader = StreamingPipeline(REPO, str(uuid.uuid4()))
        leader.emit("clone_progress", "Cloning", 1, {"phase": "Checking"})
        leader.emit("repo_meta", "Cloning", 2, {"name": "demo"})
        leader_waiter = asyncio.create_task(leader._wait_for_slot())
        await asyncio.sleep(0)

        follower = StreamingPipeline(REPO, str(uuid.uuid4()))
        follower_task = asyncio.create_task(follower._follow(leader))
        while not leader.followers:
            await asyncio.sleep(0)
        while "queued" not in [json.loads(raw[len("data: "):])["event"] for raw in follower.history]:
            await asyncio.sleep(0)

        analysis_queue.release(blocker)
        await leader_waiter
        leader.emit("analysis_complete", "Complete", 100, {"message": "All done"}, terminal=True)
        await follower_task
        analysis_queue.release(leader)
        return follower

    follower = asyncio.run(scenario())
    events = [json.loads(raw[len("data: "):])["event"] for raw in follower.history]
    assert events == ["shared_run", "clone_progress", "repo_meta"]


def test_an_abandoned_analysis_leaves_the_line(monkeypatch):
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 1)
    monkeypatch.setattr(config, "ANALYSIS_ABANDON_GRACE_SECONDS", 0)

    async def scenario():
        gate, started = asyncio.Event(), []
        first, second, third = (_stub_pipeline(gate, started, n) for n in ("first", "second", "third"))
        queues = {}
        for p in (first, second, third):
            queues[p] = p.subscribe()[1]
            p.start()
            await asyncio.sleep(0.01)
        await _until(lambda: analysis_queue.waiting == 2)
        second.unsubscribe(queues[second])   # its tab was closed
        await _until(lambda: second.is_done)
        await _until(lambda: analysis_queue.position(third) == 1)
        gate.set()
        await _until(lambda: first.is_done and third.is_done)
        return started, second, _drain(queues[third])

    started, second, third_received = asyncio.run(scenario())
    assert second.cancelled
    assert started == ["first", "third"]
    assert _positions(third_received) == [2, 1]


def test_a_slot_granted_to_a_cancelled_waiter_goes_to_the_next(monkeypatch):
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 1)

    async def scenario():
        line = AnalysisQueue()
        await line.acquire("a")
        b = asyncio.create_task(line.acquire("b"))
        c = asyncio.create_task(line.acquire("c"))
        await asyncio.sleep(0)
        assert line.waiting == 2
        line.release("a")   # b is granted the slot...
        b.cancel()          # ...but cancelled before it could take it
        await asyncio.gather(b, return_exceptions=True)
        await asyncio.wait_for(c, 1)
        return line

    line = asyncio.run(scenario())
    assert line.running == 1 and line.waiting == 0


def test_get_reaches_pipeline_when_the_waiting_line_is_full(local_repo, tmp_path, monkeypatch, gated_clone):
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 1)
    monkeypatch.setattr(config, "MAX_QUEUED_ANALYSES", 0)
    gate, clones = gated_clone
    acquisitions = []
    real_acquire = analysis_queue.acquire

    async def count_acquire(owner, on_position=None):
        acquisitions.append(owner)
        return await real_acquire(owner, on_position)

    monkeypatch.setattr(analysis_queue, "acquire", count_acquire)

    async def scenario():
        leader = StreamingPipeline(str(local_repo))
        leader_task = asyncio.create_task(leader.run())
        await _until(lambda: leader in streaming_pipeline._in_flight.values())

        follower = StreamingPipeline(str(local_repo))
        follower_task = asyncio.create_task(follower.run())
        await _until(lambda: leader.followers)

        gate.set()
        await asyncio.gather(leader_task, follower_task)

        analysis_queue._running = {object()}
        cached = StreamingPipeline(str(local_repo))
        await cached.run()

        fresh_repo = _make_repo(tmp_path / "fresh" / "owner" / "new-repo")
        fresh = StreamingPipeline(str(fresh_repo))
        await fresh.run()
        return leader, follower, cached, fresh

    leader, follower, cached, fresh = asyncio.run(scenario())
    assert len(clones) == 1
    assert follower._leader is leader
    assert _events(follower)[-1]["event"] == "analysis_complete"
    assert cached.from_cache and _events(cached)[-1]["event"] == "analysis_complete"
    assert _events(fresh)[-1]["event"] == "error"
    assert _events(fresh)[-1]["data"]["rate_limited"] is True
    assert _events(fresh)[-1]["data"]["retry_after"] == analyze_api.BUSY_RETRY_SECONDS
    assert len(acquisitions) == 2


def test_a_run_that_finds_the_line_full_is_refused_then(monkeypatch):
    # Admitted while there was room, but the line filled up before it needed a slot.
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 1)
    monkeypatch.setattr(config, "MAX_QUEUED_ANALYSES", 1)

    async def scenario():
        gate, started = asyncio.Event(), []
        pipelines = [_stub_pipeline(gate, started, n) for n in ("first", "second", "third")]
        for p in pipelines:
            p.start()
            await asyncio.sleep(0.01)
        await _until(lambda: pipelines[2].is_done)
        gate.set()
        await _until(lambda: all(p.is_done for p in pipelines))
        return pipelines

    first, second, third = asyncio.run(scenario())
    assert _events(first)[-1]["event"] == _events(second)[-1]["event"] == "analysis_complete"
    last = _events(third)[-1]
    assert last["event"] == "error"
    assert "waiting line is full" in last["data"]["message"]
    assert last["data"]["rate_limited"] is True
    assert last["data"]["retry_after"] == analyze_api.BUSY_RETRY_SECONDS


def test_rate_limiter_refund_removes_the_exact_hit():
    clock = [100.0]
    limiter_for_test = RateLimiter(clock=lambda: clock[0])
    limits = parse_limits("1/minute")

    allowed, stamp = limiter_for_test.reserve("analyze", "client", limits)
    assert allowed is None and stamp == 100.0
    assert limiter_for_test.hit("analyze", "client", limits) is not None
    limiter_for_test.refund("analyze", "client", stamp)
    assert limiter_for_test.hit("analyze", "client", limits) is None
    assert limiter_for_test.hit("analyze", "client", limits) is not None

    limiter_for_test.refund("analyze", "other-client", None)
    assert limiter_for_test.hit("analyze", "other-client", limits) is None


def test_rate_limiter_refund_does_not_remove_a_later_successful_hit():
    clock = [100.0]
    limiter_for_test = RateLimiter(clock=lambda: clock[0])
    limits = parse_limits("2/minute")

    _, stamp_a = limiter_for_test.reserve("analyze", "client", limits)
    clock[0] = 110.0
    _, stamp_b = limiter_for_test.reserve("analyze", "client", limits)
    limiter_for_test.refund("analyze", "client", stamp_a)
    assert stamp_b == 110.0

    clock[0] = 159.0
    assert limiter_for_test.hit("analyze", "client", limits) is None
    clock[0] = 161.0
    assert limiter_for_test.hit("analyze", "client", limits) is not None


def test_busy_fresh_runs_refund_analyze_quota(local_repo, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setitem(rate_limit.RULES, "analyze", parse_limits("2/minute"))
    monkeypatch.setattr(config, "MAX_ANALYSES_PER_CLIENT", 0)
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 1)
    monkeypatch.setattr(config, "MAX_QUEUED_ANALYSES", 0)
    analysis_queue._running = {object()}

    async def no_cache(self):
        return None

    async def no_meta(self):
        return None

    monkeypatch.setattr(StreamingPipeline, "_load_cached", no_cache)
    monkeypatch.setattr(StreamingPipeline, "_fetch_repo_meta", no_meta)

    from starlette.requests import Request
    request = Request({"type": "http", "method": "GET", "path": "/api/analyze/stream",
                      "headers": [], "client": ("203.0.113.9", 1234), "scheme": "http"})

    async def scenario():
        pipelines = []
        for _ in range(3):
            pipeline = await analyze_api._start_new(request, str(local_repo), str(uuid.uuid4()))
            await pipeline._task
            pipelines.append(pipeline)
        return pipelines

    pipelines = asyncio.run(scenario())
    assert len(pipelines) == 3
    assert all(_events(p)[-1]["data"]["rate_limited"] is True for p in pipelines)
    assert rate_limit.check("analyze", request) is None
    assert rate_limit.check("analyze", request) is None
    assert rate_limit.check("analyze", request) is not None


def test_cached_replay_keeps_its_analyze_hit(local_repo, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setitem(rate_limit.RULES, "analyze", parse_limits("1/minute"))
    monkeypatch.setattr(config, "MAX_ANALYSES_PER_CLIENT", 0)

    async def cached(self):
        return {"cached": True}

    async def replay(self, _payload):
        self.from_cache = True
        return None

    monkeypatch.setattr(StreamingPipeline, "_load_cached", cached)
    monkeypatch.setattr(StreamingPipeline, "_replay_cached", replay)
    from starlette.requests import Request
    request = Request({"type": "http", "method": "GET", "path": "/api/analyze/stream",
                      "headers": [], "client": ("203.0.113.10", 1234), "scheme": "http"})

    async def scenario():
        pipeline = await analyze_api._start_new(request, str(local_repo), str(uuid.uuid4()))
        await pipeline._task
        return pipeline

    pipeline = asyncio.run(scenario())
    assert pipeline.from_cache
    assert rate_limit.check("analyze", request) is not None


# --------------------------------------------------------------------------- shared runs
def test_a_session_waits_for_cache_persistence_before_replaying(local_repo, monkeypatch):
    write_started, release_write = threading.Event(), threading.Event()
    clones = []
    real_clone = StreamingPipeline._clone_repo
    real_store = StreamingPipeline._store_in_cache

    async def clone(self):
        clones.append(self)
        await real_clone(self)

    def slow_store(self):
        write_started.set()
        assert release_write.wait(10)
        real_store(self)

    monkeypatch.setattr(StreamingPipeline, "_clone_repo", clone)
    monkeypatch.setattr(StreamingPipeline, "_store_in_cache", slow_store)

    async def scenario():
        leader = StreamingPipeline(str(local_repo))
        leader_task = asyncio.create_task(leader.run())
        assert await asyncio.to_thread(write_started.wait, 10)

        follower = StreamingPipeline(str(local_repo))
        follower_task = asyncio.create_task(follower.run())
        await asyncio.sleep(0.1)
        assert len(clones) == 1
        assert not follower_task.done()

        release_write.set()
        await asyncio.gather(leader_task, follower_task)
        return leader, follower

    leader, follower = asyncio.run(scenario())
    assert len(clones) == 1
    assert not leader.cancelled
    assert follower.from_cache
    assert _events(follower)[-1]["event"] == "analysis_complete"


def _make_repo(path):
    (path / "src").mkdir(parents=True)
    (path / "src" / "core.py").write_text("from src.util import helper\n\n\ndef run():\n    return helper()\n")
    (path / "src" / "util.py").write_text("def helper():\n    return 2\n")
    git = ["git", "-C", str(path), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(git[:3] + ["init", "-q", "-b", "main"], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
    return path


@pytest.fixture
def local_repo(tmp_path, monkeypatch):
    async def no_meta(self):
        return None
    monkeypatch.setattr(StreamingPipeline, "_fetch_repo_meta", no_meta)
    return _make_repo(tmp_path / "remote" / "owner" / "demo")


@pytest.fixture
def gated_clone(monkeypatch):
    """Clones wait for the returned event; the list counts the clones that really ran."""
    gate, clones = asyncio.Event(), []
    real = StreamingPipeline._clone_repo

    async def clone(self):
        await gate.wait()
        clones.append(self)
        await real(self)

    monkeypatch.setattr(StreamingPipeline, "_clone_repo", clone)
    return gate, clones


def test_people_analyzing_the_same_commit_at_once_share_one_run(local_repo, monkeypatch):
    clones = []
    real = StreamingPipeline._run_clone
    monkeypatch.setattr(StreamingPipeline, "_run_clone", lambda self, progress: clones.append(self) or real(self, progress))

    async def scenario():
        a, b = StreamingPipeline(str(local_repo)), StreamingPipeline(str(local_repo))
        await asyncio.gather(a.run(), b.run())
        return a, b

    a, b = asyncio.run(scenario())
    assert len(clones) == 1
    leader, follower = (a, b) if clones[0] is a else (b, a)
    assert follower._leader is leader
    for p in (a, b):
        assert _events(p)[-1]["event"] == "analysis_complete", _events(p)[-1]
    assert follower.analyzer.files is leader.analyzer.files and "src/core.py" in follower.analyzer.files
    assert follower.call_graph_query().summary() == leader.call_graph_query().summary()
    shared = [e for e in _events(follower) if e["event"] == "shared_run"]
    assert len(shared) == 1 and "instead of running it twice" in shared[0]["data"]["message"]
    kinds = lambda p: sorted(e["event"] for e in _events(p) if e["event"] not in ("clone_progress", "shared_run"))
    assert kinds(follower) == kinds(leader)
    assert not streaming_pipeline._in_flight


def test_a_shared_run_outlives_its_own_viewers(local_repo, gated_clone, monkeypatch):
    monkeypatch.setattr(config, "ANALYSIS_ABANDON_GRACE_SECONDS", 0)
    gate, clones = gated_clone

    async def scenario():
        a = StreamingPipeline(str(local_repo))
        _, qa = a.subscribe()
        a.start()
        await _until(lambda: a in streaming_pipeline._in_flight.values())
        b = StreamingPipeline(str(local_repo))
        b.subscribe()
        b.start()
        await _until(lambda: a.followers)
        a.unsubscribe(qa)   # the person who started it left; the other one still watches
        await asyncio.sleep(0.1)
        assert a.running
        gate.set()
        await _until(lambda: a.is_done and b.is_done)
        return a, b

    a, b = asyncio.run(scenario())
    assert not a.cancelled and len(clones) == 1
    assert _events(b)[-1]["event"] == "analysis_complete"


def test_when_every_viewer_of_a_shared_run_leaves_it_is_cancelled(local_repo, gated_clone, monkeypatch):
    monkeypatch.setattr(config, "ANALYSIS_ABANDON_GRACE_SECONDS", 0)

    async def scenario():
        a = StreamingPipeline(str(local_repo))
        _, qa = a.subscribe()
        a.start()
        await _until(lambda: a in streaming_pipeline._in_flight.values())
        b = StreamingPipeline(str(local_repo))
        _, qb = b.subscribe()
        b.start()
        await _until(lambda: a.followers)
        a.unsubscribe(qa)
        b.unsubscribe(qb)
        await _until(lambda: a.is_done and b.is_done)
        return a, b

    a, b = asyncio.run(scenario())
    assert a.cancelled and b.cancelled


def test_a_failed_shared_run_fails_its_followers_with_the_same_message(local_repo, monkeypatch):
    gate = asyncio.Event()

    async def failing_clone(self):
        await gate.wait()
        raise PipelineError("Clone failed: repository not found")

    monkeypatch.setattr(StreamingPipeline, "_clone_repo", failing_clone)

    async def scenario():
        a = StreamingPipeline(str(local_repo))
        a.start()
        await _until(lambda: a in streaming_pipeline._in_flight.values())
        b = StreamingPipeline(str(local_repo))
        b.start()
        await _until(lambda: a.followers)
        gate.set()
        await _until(lambda: a.is_done and b.is_done)
        return a, b

    for p in asyncio.run(scenario()):
        last = _events(p)[-1]
        assert last["event"] == "error" and last["data"]["message"] == "Clone failed: repository not found"


def test_leaving_a_shared_run_keeps_it_going_for_the_others():
    p = StreamingPipeline(REPO, str(uuid.uuid4()))
    p.client_key = "203.0.113.1"
    p.followers.add(object())
    p.leave()   # its starter began another analysis: no longer counts against them
    assert not p.cancelled and p.client_key is None
    p.followers.clear()
    p.leave()
    assert p.cancelled


# --------------------------------------------------------------------------- threads
def test_analyses_share_one_bounded_thread_pool(tmp_path, monkeypatch):
    async def no_meta(self):
        return None
    monkeypatch.setattr(StreamingPipeline, "_fetch_repo_meta", no_meta)
    monkeypatch.setattr(config, "ANALYSIS_WORKERS", 2)
    monkeypatch.setattr(streaming_pipeline, "_executor", None)
    repos = [_make_repo(tmp_path / "remote" / "owner" / f"repo{i}") for i in range(3)]

    async def scenario():
        pipelines = [StreamingPipeline(str(r)) for r in repos]
        await asyncio.gather(*(p.run() for p in pipelines))
        return pipelines

    try:
        pipelines = asyncio.run(scenario())
        pool_threads = len(streaming_pipeline._executor._threads)
        names = [t.name for t in threading.enumerate()]
    finally:
        if streaming_pipeline._executor:
            streaming_pipeline._executor.shutdown(wait=False)
            streaming_pipeline._executor = None
    assert all(_events(p)[-1]["event"] == "analysis_complete" for p in pipelines)
    assert 1 <= pool_threads <= 2
    assert not any(n.startswith("pipeline-") for n in names)   # no pool per analysis any more


# --------------------------------------------------------------------------- shared AI quota
class _GroqRateLimit(Exception):
    status_code = 429

    def __init__(self, retry_after="30", message="Rate limit reached for model on tokens per minute "
                                                 "(TPM): Limit 8000, Used 8000. Please try again in 30s."):
        super().__init__(message)
        self.response = SimpleNamespace(headers={"retry-after": retry_after} if retry_after else {})


def _answer(content="answer"):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


def test_a_used_up_ai_quota_is_answered_at_once_without_spending_anyones_quota(monkeypatch):
    calls = []

    class Completions:
        def create(self, **kw):
            calls.append(kw)
            if len(calls) == 1:
                raise _GroqRateLimit()
            return _answer()

    fake = SimpleNamespace(chat=SimpleNamespace(completions=Completions()))
    monkeypatch.setattr(chat_service, "get_groq_client", lambda: fake)
    monkeypatch.setattr(chat_service, "build_chat_context", lambda *a: ("CTX", [], "files"))
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setitem(rate_limit.RULES, "chat", parse_limits("2/minute"))
    client = TestClient(app)
    ask = {"question": "What does it do?", "analysis_data": {"repoMeta": {}}}

    first = client.post("/api/chat", json=ask)
    assert first.status_code == 429 and first.headers["retry-after"] == "30"
    assert "all users of this server share" in first.json()["detail"]
    assert "try again in 30s" in first.json()["detail"]
    for _ in range(3):   # everyone else: told at once, Groq is not asked again
        again = client.post("/api/chat", json=ask)
        assert again.status_code == 429 and 0 < int(again.headers["retry-after"]) <= 30
    assert len(calls) == 1

    llm_cooldown.reset()   # Groq's retry time has passed
    # The refused questions did not use up the person's own chat quota (2/minute): one more is allowed.
    assert client.post("/api/chat", json=ask).status_code == 200
    limited = client.post("/api/chat", json=ask)
    assert limited.status_code == 429 and "Too many chat requests" in limited.json()["detail"]


def test_the_ai_report_does_not_wait_for_its_own_rate_limit_during_the_cooldown(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    llm_cooldown.trip(120)
    analyzer = ai_analyzer.AIAnalyzer({"repoMeta": {}})

    async def must_not_be_called(**_kw):
        raise AssertionError("Groq was called during the cooldown")

    analyzer.client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=must_not_be_called)))
    report = asyncio.run(analyzer.generate_report())
    assert "error" in report and "all users of this server share" in report["error"]


def test_rate_limit_wait_comes_from_the_header_or_the_message():
    err = map_llm_error(_GroqRateLimit(retry_after=None,
                                       message="Rate limit reached on requests per day (RPD): Limit 1000, Used 1000. "
                                               "Please try again in 1h2m3.5s."))
    assert err.status_code == 429 and err.headers["Retry-After"] == str(3600 + 120 + 4)
    assert "daily AI quota" in err.detail and "about 62 min" in err.detail
    assert llm_cooldown.daily and llm_cooldown.remaining() > 3000

    llm_cooldown.reset()
    err = map_llm_error(_GroqRateLimit(retry_after=None, message="rate_limit_exceeded"))
    assert err.headers["Retry-After"] == "10"   # no retry time given: a short pause


def test_groq_clients_do_not_retry_rate_limits_by_default(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    assert client_kwargs() == {"api_key": "test-key", "max_retries": 0}
    assert chat_service.get_groq_client().max_retries == 0
    assert ai_analyzer.get_groq_client().max_retries == 0
    monkeypatch.setattr(config, "GROQ_MAX_RETRIES", 2)
    assert chat_service.get_groq_client().max_retries == 2


# --------------------------------------------------------------------------- shared state
def test_session_store_is_safe_to_use_from_several_threads():
    # Switch threads very often, as a loaded server does, so an unguarded dict access shows up.
    interval = sys.getswitchinterval()
    store = SessionStore(ttl_seconds=0, max_sessions=50)
    errors = []

    def finished():
        return SimpleNamespace(is_done=True, clients=set(), cancelled=False, last_access=0.0,
                               running=False, client_key=None, touch=lambda: None)

    def worker():
        try:
            for _ in range(2000):
                store.add(str(uuid.uuid4()), finished())   # expired at once: every call sweeps
                store.get("missing")
                store.running_for_client("203.0.113.1")
        except Exception as e:  # "dictionary changed size during iteration" without the lock
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    sys.setswitchinterval(1e-6)
    try:
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    finally:
        sys.setswitchinterval(interval)
    assert errors == []


# --------------------------------------------------------------------------- search cost
def _reference_split_identifier(name):
    name = name.replace("-", "_")
    parts = name.split("_")
    words = []
    for part in parts:
        split = re.sub(r"([a-z])([A-Z])", r"\1 \2", part)
        split = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", split)
        words.extend(split.lower().split())
    return [word for word in words if len(word) > 1]


def _reference_fuzzy_match(needle, haystack):
    needle = needle.lower()
    haystack = haystack.lower()
    if needle == haystack:
        return 1.0
    if needle in haystack:
        return 0.8 * (len(needle) / len(haystack))
    pattern = r"\b" + re.escape(needle)
    if re.search(pattern, haystack):
        return 0.7
    if haystack.startswith(needle):
        return 0.6
    if haystack.endswith(needle):
        return 0.5
    return 0.0


# This is the pre-branch scorer kept as the oracle for "ranking unchanged".
def _reference_relevance_score(item, query_terms, expanded_terms):
    score = 0.0
    name = item.get("name", "")
    name_lower = name.lower()
    file_path = item.get("file_path", "").lower()
    item_type = item.get("type", "")
    name_words = set(_reference_split_identifier(name))
    name_words.add(name_lower)
    path_parts = set()
    for part in file_path.replace("\\", "/").split("/"):
        path_parts.add(part.lower())
        path_parts.update(_reference_split_identifier(part))

    for term in query_terms:
        if term == name_lower:
            score += 25.0
        elif term in name_lower:
            score += 15.0
        elif term in name_words:
            score += 12.0
        else:
            fuzzy = _reference_fuzzy_match(term, name_lower)
            if fuzzy > 0:
                score += fuzzy * 10.0

        if term in file_path:
            score += 5.0
        elif term in path_parts:
            score += 3.0

    for term in expanded_terms - query_terms:
        if term in name_lower or term in name_words:
            score += 4.0
        elif term in file_path or term in path_parts:
            score += 2.0
        else:
            fuzzy = _reference_fuzzy_match(term, name_lower)
            if fuzzy > 0.5:
                score += fuzzy * 3.0

    score *= {"function": 1.5, "class": 1.4, "file": 1.2, "import": 0.6}.get(item_type, 1.0)
    matching_terms = sum(
        1 for term in query_terms
        if term in name_lower or term in name_words or term in file_path
    )
    if matching_terms > 1:
        score *= 1 + 0.2 * matching_terms
    return score


def _reference_keyword_items(files):
    items = []
    for file_path, info in files.items():
        path = file_path.replace("\\", "/")
        file_name = path.split("/")[-1]
        directory = "/".join(path.split("/")[:-1])
        items.append({"type": "file", "name": file_name, "file_path": path,
                      "context": directory or "root"})
        for function in info.get("functions", []):
            items.append({"type": "function", "name": function, "file_path": path,
                          "context": f"function in {file_name}"})
        for cls in info.get("classes", []):
            items.append({"type": "class", "name": cls, "file_path": path,
                          "context": f"class in {file_name}"})
        for imported in info.get("imports", []):
            items.append({"type": "import", "name": imported, "file_path": path,
                          "context": f"imported in {file_name}"})
    return items


def _reference_keyword_search(query, files, limit):
    query_terms = set(re.findall(r"\w+", query.lower()))
    for term in list(query_terms):
        query_terms.update(_reference_split_identifier(term))
    expanded_terms = expand_query(query)
    scored = []
    for item in _reference_keyword_items(files):
        score = _reference_relevance_score(item, query_terms, expanded_terms)
        if score > 0:
            scored.append({**item, "score": round(score, 1)})
    scored.sort(key=lambda item: item["score"], reverse=True)
    return scored[:limit]


def test_keyword_ranking_matches_the_pre_branch_scorer():
    files = {
        "src/auth/login_handler.py": {
            "functions": ["loginUser", "authenticate_request", "logn"],
            "classes": ["LoginController"],
            "imports": ["authlib"],
        },
        "src/data/user_profile.py": {
            "functions": ["loadUserProfile", "user_profile_loader"],
            "classes": ["ProfileStore"],
            "imports": ["database"],
        },
        "docs/authentication-guide.md": {
            "functions": ["loginGuide"],
            "classes": ["AuthExamples"],
            "imports": ["auth_docs"],
        },
        "src/misc.py": {
            "functions": ["unrelated", "request_handler"],
            "classes": ["RequestCache"],
            "imports": ["http_client"],
        },
    }
    for query, limit in (("login", 30), ("user profile", 5), ("auth handler", 7),
                         ("loadUserProfile", 4), ("profile_loader", 6), ("database", 3)):
        assert keyword_search(query, files, limit) == _reference_keyword_search(query, files, limit)
