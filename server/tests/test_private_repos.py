"""
Private repositories, analyzed with the requester's own GitHub token.

- The token never reaches a URL, the git command line, the clone's git config, a log line,
  an SSE event or a response, and the server forgets it once the clone is done.
- An analysis made with a token never reads or writes the analysis cache, and the public
  cache path cannot hand a private analysis to anyone (git never uses server credentials).
- The tokenless public flow is unchanged.
"""
import asyncio
import base64
import json
import os
import sqlite3
import subprocess
import sys
import uuid

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.api import analyze as analyze_api
from app.core import config, rate_limit
from app.core.rate_limit import limiter, parse_limits
from app.main import app
from app.services.analysis_queue import analysis_queue
from app.services import streaming_pipeline
from app.services.analysis_cache import get_cache
from app.services.session_store import sessions
from app.services.streaming_pipeline import (
    PRIVATE_OR_MISSING_MESSAGE, TOKEN_FORBIDDEN_MESSAGE, TOKEN_NO_ACCESS_MESSAGE,
    TOKEN_REJECTED_MESSAGE, StreamingPipeline, git_env,
)
from app.services.vector_index import Embedder

TOKEN = "github_pat_11TESTONLY0notarealtoken_0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRS"
BASIC = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()
REPO = "https://github.com/acme/secret-repo"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CLONE_DIR", str(tmp_path / "clones"))
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLED", False)
    monkeypatch.setattr(config, "VECTOR_SEARCH_ENABLED", False)
    monkeypatch.setattr(config, "GITHUB_TOKEN", "server-token")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    sessions._sessions.clear()
    limiter.reset()
    yield
    sessions._sessions.clear()


@pytest.fixture
def local_repo(tmp_path):
    """A git repository standing in for github.com/acme/secret-repo (its path ends in acme/secret-repo)."""
    repo = tmp_path / "remote" / "acme" / "secret-repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "core.py").write_text("from src.util import helper\n\n\ndef run():\n    return helper()\n")
    (repo / "src" / "util.py").write_text("def helper():\n    return 2\n")
    git = ["git", "-C", str(repo), "-c", "user.email=t@t", "-c", "user.name=t"]
    subprocess.run(git[:3] + ["init", "-q", "-b", "main"], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "init"], check=True)
    return repo


@pytest.fixture
def github_api(monkeypatch):
    """Fake api.github.com: set `answer` (status, json, headers); requests are recorded."""
    state = {"answer": (200, {"name": "secret-repo", "private": True, "size": 1, "default_branch": "main"}, {}),
             "requests": []}

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        status, body, headers = state["answer"]
        return httpx.Response(status, json=body, headers=headers)

    real_client = httpx.AsyncClient
    monkeypatch.setattr(streaming_pipeline.httpx, "AsyncClient",
                        lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    return state


@pytest.fixture
def fake_embedder(monkeypatch):
    monkeypatch.setattr(config, "VECTOR_SEARCH_ENABLED", True)
    monkeypatch.setattr(Embedder, "is_enabled", classmethod(lambda cls: True))
    monkeypatch.setattr(Embedder, "get_model", classmethod(lambda cls: object()))
    monkeypatch.setattr(Embedder, "embed_documents",
                        classmethod(lambda cls, texts: np.ones((len(texts), 8), dtype=np.float32)))


def _events(pipeline):
    return [json.loads(m[len("data: "):]) for m in pipeline.history]


def _run(pipeline):
    asyncio.run(pipeline.run())
    return _events(pipeline)


def _git(env, *args):
    return subprocess.run(["git", *args], env=env, capture_output=True, text=True)


def _assert_no_token(text: str):
    assert TOKEN not in text and BASIC not in text


def _cached_rows():
    cache = get_cache()
    with sqlite3.connect(cache.path) as conn:
        return (conn.execute("SELECT COUNT(*) FROM analyses").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0])


def _fake_git(monkeypatch, stderr: str = "", code: int = 128):
    """Replace `git clone` with a process that prints `stderr` and exits; returns the recorded calls."""
    calls = []
    real_popen = subprocess.Popen
    script = f"import sys; sys.stderr.write({stderr!r}); sys.exit({code})"

    def popen(cmd, **kw):
        if cmd[:2] != ["git", "clone"]:
            return real_popen(cmd, **kw)
        calls.append((cmd, kw["env"]))
        return real_popen([sys.executable, "-c", script], **kw)

    monkeypatch.setattr(streaming_pipeline.subprocess, "Popen", popen)
    return calls


# ============================================================ the token never leaks
def test_git_gets_the_token_as_a_github_only_header_never_in_the_url_or_argv(monkeypatch):
    calls = _fake_git(monkeypatch)
    p = StreamingPipeline(REPO, str(uuid.uuid4()), github_token=TOKEN)
    with pytest.raises(streaming_pipeline.PipelineError):
        p._run_clone(streaming_pipeline._CloneProgress(p))

    (cmd, env), = calls
    _assert_no_token(" ".join(cmd))
    assert cmd[-2] == REPO   # the plain URL, no credentials in it
    # git itself reads the header from the environment, for github.com only.
    header = _git(env, "config", "--get-urlmatch", "http.extraheader", REPO + ".git").stdout.strip()
    assert header == f"Authorization: Basic {BASIC}"
    assert _git(env, "config", "--get-urlmatch", "http.extraheader", "https://evil.example/acme/x").stdout == ""


def test_clone_with_a_token_leaves_no_trace_in_the_clone(local_repo):
    p = StreamingPipeline(str(local_repo), str(uuid.uuid4()), github_token=TOKEN)
    p._run_clone(streaming_pipeline._CloneProgress(p))

    git_dir = os.path.join(p.repo_path, ".git")
    for root, _dirs, files in os.walk(git_dir):
        for name in files:
            with open(os.path.join(root, name), "rb") as f:
                data = f.read()
            assert TOKEN.encode() not in data and BASIC.encode() not in data, name
    local = _git(None, "-C", p.repo_path, "config", "--local", "--list").stdout.lower()
    assert "extraheader" not in local
    assert _git(None, "-C", p.repo_path, "remote", "get-url", "origin").stdout.strip() == str(local_repo)


def test_token_reaches_no_event_log_or_leftover_state(local_repo, github_api, capsys, monkeypatch):
    held_while_scanning = []
    real_scan = StreamingPipeline._scan_files

    async def scan(self):
        held_while_scanning.append(self._github_token)
        await real_scan(self)

    monkeypatch.setattr(StreamingPipeline, "_scan_files", scan)
    p = StreamingPipeline(str(local_repo), str(uuid.uuid4()), github_token=TOKEN)
    events = _run(p)

    assert events[-1]["event"] == "analysis_complete", events[-1]
    # GitHub metadata is read with the requester's token, not the server's GITHUB_TOKEN.
    (request,) = github_api["requests"]
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.url.path == "/repos/acme/secret-repo" and not request.url.query
    _assert_no_token(json.dumps(events))
    out = capsys.readouterr()
    _assert_no_token(out.out + out.err)
    # Dropped as soon as the clone was done: nothing on the pipeline holds it any more.
    assert held_while_scanning == [None]
    assert p._github_token is None
    _assert_no_token(repr(vars(p)))
    assert not os.path.exists(p.repo_path)


@pytest.mark.parametrize("status,message", [
    (401, TOKEN_REJECTED_MESSAGE),     # bad, expired or revoked token
    (404, TOKEN_NO_ACCESS_MESSAGE),    # GitHub hides private repositories the token can't read
    (403, TOKEN_FORBIDDEN_MESSAGE),    # e.g. organization SSO not authorized
])
def test_token_problems_are_explained_before_cloning(status, message, github_api, capsys, monkeypatch):
    github_api["answer"] = (status, {"message": f"Bad credentials {TOKEN}"}, {})
    cloned = []
    monkeypatch.setattr(StreamingPipeline, "_run_clone", lambda self, *a: cloned.append(a))
    p = StreamingPipeline(REPO, str(uuid.uuid4()), github_token=TOKEN)
    events = _run(p)

    assert cloned == []
    assert events[-1]["event"] == "error" and events[-1]["data"]["message"] == message
    _assert_no_token(json.dumps(events))
    out = capsys.readouterr()
    _assert_no_token(out.out + out.err)
    assert p._github_token is None


def test_rate_limited_token_is_not_mistaken_for_a_refusal(github_api, monkeypatch):
    github_api["answer"] = (403, {"message": "API rate limit exceeded"}, {"x-ratelimit-remaining": "0"})
    monkeypatch.setattr(StreamingPipeline, "_run_clone",
                        lambda self, *a: (_ for _ in ()).throw(streaming_pipeline.PipelineError("stop")))
    events = _run(StreamingPipeline(REPO, str(uuid.uuid4()), github_token=TOKEN))
    assert any(e["event"] == "warning" and "rate limit" in e["data"]["message"] for e in events)
    assert events[-1]["data"]["message"] == "stop"   # went on to clone


@pytest.mark.parametrize("token,stderr,expected", [
    (TOKEN, "fatal: could not read Username for 'https://github.com': terminal prompts disabled\n",
     TOKEN_REJECTED_MESSAGE),
    (TOKEN, "remote: Repository not found.\nfatal: repository 'https://github.com/acme/secret-repo/' not found\n",
     TOKEN_NO_ACCESS_MESSAGE),
    (None, "fatal: could not read Username for 'https://github.com': terminal prompts disabled\n",
     PRIVATE_OR_MISSING_MESSAGE),
])
def test_clone_failures_are_explained(token, stderr, expected, monkeypatch):
    _fake_git(monkeypatch, stderr)
    p = StreamingPipeline(REPO, str(uuid.uuid4()), github_token=token)
    with pytest.raises(streaming_pipeline.PipelineError) as err:
        p._run_clone(streaming_pipeline._CloneProgress(p))
    assert str(err.value) == expected


def test_git_output_is_redacted(monkeypatch, capsys):
    _fake_git(monkeypatch, f"fatal: unable to access 'x': header {TOKEN} / {BASIC}\n")
    p = StreamingPipeline(REPO, str(uuid.uuid4()), github_token=TOKEN)

    async def no_meta():
        return None

    p._fetch_repo_meta = no_meta
    events = _run(p)
    assert events[-1]["event"] == "error" and "***" in events[-1]["data"]["message"]
    _assert_no_token(json.dumps(events))
    out = capsys.readouterr()
    _assert_no_token(out.out + out.err)


# ============================================================ API: the token travels in a POST body
class _FakePipeline:
    instances = []

    def __init__(self, repo_url, session_id, github_token=None):
        self.repo_url, self.repo_id, self.github_token = repo_url, session_id, github_token
        self.is_done = self.cancelled = self.awaiting_viewer = False
        self.clients = set()
        self.client_key = None
        _FakePipeline.instances.append(self)

    @property
    def running(self):
        return not self.is_done and not self.cancelled

    def start(self):
        pass

    def expect_viewer(self):
        self.awaiting_viewer = True

    def cancel(self):
        self.cancelled = True

    def leave(self):
        self.cancel()

    def touch(self):
        pass

    def subscribe(self):
        q = asyncio.Queue()
        q.put_nowait(("data: {}\n\n", True))
        return [], q

    def unsubscribe(self, _q):
        pass


@pytest.fixture
def fake_pipelines(monkeypatch):
    _FakePipeline.instances = []
    monkeypatch.setattr(analyze_api, "StreamingPipeline", _FakePipeline)
    monkeypatch.setattr(analyze_api, "_HANDOVER_WAIT_SECONDS", 0.2)
    monkeypatch.setattr(config, "MAX_ANALYSES_PER_CLIENT", 1)
    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 3)
    return _FakePipeline.instances


def test_start_takes_the_token_from_the_body_and_the_stream_follows_it(fake_pipelines, capsys):
    client = TestClient(app)
    resp = client.post("/api/analyze/start", json={"repo": REPO + ".git", "github_token": f" {TOKEN}\n"})
    assert resp.status_code == 200
    _assert_no_token(resp.text)
    session_id = resp.json()["session_id"]
    assert str(uuid.UUID(session_id)) == session_id   # chosen by the server
    assert resp.headers["cache-control"] == "no-store"
    (p,) = fake_pipelines
    assert (p.repo_url, p.github_token, p.awaiting_viewer) == (REPO, TOKEN, True)

    # The client then follows that session over SSE: a reconnect, not a second analysis.
    client.get("/api/analyze/stream", params={"repo": REPO, "session_id": session_id})
    assert len(fake_pipelines) == 1
    out = capsys.readouterr()
    _assert_no_token(out.out + out.err)


def test_stream_never_takes_a_token_from_the_url(fake_pipelines):
    TestClient(app).get("/api/analyze/stream", params={"repo": REPO, "github_token": TOKEN, "token": TOKEN})
    (p,) = fake_pipelines
    assert p.github_token is None


def _sse_messages(resp):
    return [json.loads(line[len("data: "):]) for line in resp.text.splitlines() if line.startswith("data: ")]


def _assert_expired(resp):
    (msg,) = _sse_messages(resp)
    assert msg["event"] == "error"
    assert msg["data"] == {"message": analyze_api.EXPIRED_MESSAGE, "fatal": True}


def test_reconnect_only_to_an_unknown_session_is_expired_and_starts_nothing(fake_pipelines, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setitem(rate_limit.RULES, "analyze", parse_limits("1/minute"))
    client = TestClient(app)
    for _ in range(3):
        _assert_expired(client.get("/api/analyze/stream",
                                   params={"repo": REPO, "session_id": str(uuid.uuid4()), "reconnect": 1}))
    assert fake_pipelines == []
    assert sessions._sessions == {}
    # Not counted against the analysis quota: a real start still goes through.
    assert client.post("/api/analyze/start", json={"repo": REPO, "github_token": TOKEN}).status_code == 200


@pytest.mark.parametrize("cancelled, repo", [(True, REPO), (False, "https://github.com/acme/other-repo")])
def test_reconnect_only_to_a_cancelled_or_other_repo_session_is_expired(cancelled, repo, fake_pipelines):
    client = TestClient(app)
    session_id = client.post("/api/analyze/start", json={"repo": REPO, "github_token": TOKEN}).json()["session_id"]
    (p,) = fake_pipelines
    p.cancelled = cancelled
    _assert_expired(client.get("/api/analyze/stream", params={"repo": repo, "session_id": session_id, "reconnect": 1}))
    assert len(fake_pipelines) == 1


def test_reconnect_only_to_a_live_session_reconnects(fake_pipelines):
    client = TestClient(app)
    session_id = client.post("/api/analyze/start", json={"repo": REPO, "github_token": TOKEN}).json()["session_id"]
    resp = client.get("/api/analyze/stream", params={"repo": REPO, "session_id": session_id, "reconnect": 1})
    assert _sse_messages(resp) == [{}]   # the fake pipeline's own event, not an error
    assert len(fake_pipelines) == 1


def test_stream_without_the_reconnect_flag_still_starts_a_new_analysis(fake_pipelines):
    session_id = str(uuid.uuid4())
    TestClient(app).get("/api/analyze/stream", params={"repo": REPO, "session_id": session_id})
    (p,) = fake_pipelines
    assert (p.repo_url, p.repo_id, p.github_token) == (REPO, session_id, None)


@pytest.mark.parametrize("body", [
    {"repo": REPO, "github_token": "ghp_abc\r\nX-Injected: 1"},   # header injection
    {"repo": REPO, "github_token": "not a token"},
    {"repo": REPO, "github_token": ""},
    {"repo": REPO},
    {"repo": "https://gitlab.com/acme/secret-repo", "github_token": TOKEN},
    {"repo": ["x"], "github_token": TOKEN},
    {"github_token": TOKEN},
    [REPO, TOKEN],
])
def test_start_rejects_bad_input_without_echoing_it(body, fake_pipelines):
    resp = TestClient(app).post("/api/analyze/start", json=body)
    assert resp.status_code == 400
    _assert_no_token(resp.text)
    assert "X-Injected" not in resp.text
    assert fake_pipelines == []


def test_start_rejects_a_body_that_is_not_json(fake_pipelines):
    resp = TestClient(app).post("/api/analyze/start", content=f"repo={REPO}&github_token={TOKEN}",
                                headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert resp.status_code == 400
    _assert_no_token(resp.text)
    assert fake_pipelines == []


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}])
def test_start_refuses_foreign_pages(headers, fake_pipelines, monkeypatch):
    monkeypatch.setattr(config, "CORS_ALLOWED_ORIGINS", [])
    resp = TestClient(app).post("/api/analyze/start", json={"repo": REPO, "github_token": TOKEN}, headers=headers)
    assert resp.status_code == 403
    assert fake_pipelines == []


def test_start_applies_the_analysis_limits(fake_pipelines, monkeypatch):
    monkeypatch.setattr(config, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setitem(rate_limit.RULES, "analyze", parse_limits("1/minute"))
    client = TestClient(app)
    body = {"repo": REPO, "github_token": TOKEN}
    assert client.post("/api/analyze/start", json=body).status_code == 200
    resp = client.post("/api/analyze/start", json=body)
    assert resp.status_code == 429 and int(resp.headers["Retry-After"]) > 0
    _assert_no_token(resp.text)

    monkeypatch.setattr(config, "MAX_CONCURRENT_ANALYSES", 0)
    monkeypatch.setattr(config, "MAX_QUEUED_ANALYSES", 0)
    analysis_queue._running = {object()}
    other = TestClient(app, client=("203.0.113.9", 5000))
    assert other.post("/api/analyze/start", json=body).status_code == 429


def test_analysis_started_without_a_viewer_is_cancelled_unless_one_arrives(monkeypatch):
    monkeypatch.setattr(config, "ANALYSIS_ABANDON_GRACE_SECONDS", 0)
    monkeypatch.setattr(streaming_pipeline, "_FIRST_VIEWER_GRACE_SECONDS", 0.1)

    async def wait_forever():
        await asyncio.Event().wait()

    async def scenario():
        alone = StreamingPipeline(REPO, str(uuid.uuid4()), github_token=TOKEN)
        watched = StreamingPipeline(REPO, str(uuid.uuid4()), github_token=TOKEN)
        for p in (alone, watched):
            p._fetch_repo_meta = wait_forever
            p.start()
            p.expect_viewer()
        watched.subscribe()
        await asyncio.sleep(0.4)
        state = (alone.cancelled, watched.cancelled)
        watched.cancel()
        await asyncio.sleep(0.05)
        return state

    assert asyncio.run(scenario()) == (True, False)


# ============================================================ cache isolation
def test_token_analysis_is_never_cached_or_shared(local_repo, github_api, fake_embedder):
    p = StreamingPipeline(str(local_repo), str(uuid.uuid4()), github_token=TOKEN)
    events = _run(p)
    assert events[-1]["event"] == "analysis_complete"
    assert p.vector_index.status == "ready"
    assert _cached_rows() == (0, 0)            # neither the analysis nor its embeddings
    assert not streaming_pipeline._live_analyses   # nor shared with other sessions

    # Without a token the same code (were it public) is analyzed from scratch.
    anonymous = StreamingPipeline(str(local_repo), str(uuid.uuid4()))
    github_api["answer"] = (200, {"name": "secret-repo", "private": False}, {})
    assert _run(anonymous)[-1]["data"]["cached"] is False


def test_token_analysis_never_replays_the_cache(local_repo, github_api, monkeypatch):
    github_api["answer"] = (200, {"name": "secret-repo", "private": False}, {})
    first = StreamingPipeline(str(local_repo), str(uuid.uuid4()))
    _run(first)
    assert _cached_rows()[0] == 1   # the public flow still caches

    lookups = []
    monkeypatch.setattr(StreamingPipeline, "_load_cached", lambda self: lookups.append(1))
    with_token = StreamingPipeline(str(local_repo), str(uuid.uuid4()), github_token=TOKEN)
    events = _run(with_token)
    assert events[-1]["event"] == "analysis_complete"
    assert lookups == []
    assert with_token.from_cache is False and events[-1]["data"]["cached"] is False
    assert with_token.analyzer.files is not first.analyzer.files


def test_repository_gone_private_is_not_replayed_to_anonymous_requesters(local_repo, github_api, tmp_path):
    github_api["answer"] = (200, {"name": "secret-repo", "private": False}, {})
    first = StreamingPipeline(str(local_repo), str(uuid.uuid4()))
    _run(first)
    assert _cached_rows()[0] == 1

    # Anonymous git can no longer read it (as for a repository that is private now). `first` stays
    # alive, so its in-memory copy is offered too: neither may be served.
    local_repo.rename(tmp_path / "moved")
    github_api["answer"] = (404, {"message": "Not Found"}, {})
    later = StreamingPipeline(str(local_repo), str(uuid.uuid4()))
    events = _run(later)
    assert later.from_cache is False
    assert events[-1]["event"] == "error"
    assert not any(e["event"] in ("file_tree", "file_complexity_batch", "call_graph") for e in events)


def test_private_metadata_seen_through_the_server_token_is_not_shown_anonymously(github_api, monkeypatch):
    github_api["answer"] = (200, {"name": "secret-repo", "private": True, "description": "top secret plans"}, {})
    cloned = []
    monkeypatch.setattr(StreamingPipeline, "_run_clone", lambda self, *a: cloned.append(a))
    events = _run(StreamingPipeline(REPO, str(uuid.uuid4())))
    assert cloned == []
    assert events[-1]["event"] == "error" and events[-1]["data"]["message"] == PRIVATE_OR_MISSING_MESSAGE
    assert "top secret" not in json.dumps(events)


@pytest.mark.skipif(os.name == "nt", reason="uses POSIX shell helpers")
def test_git_never_uses_server_credentials(tmp_path, monkeypatch):
    # A server whose git could log in to GitHub (credential helper, askpass) would let anonymous
    # requests clone private repositories, and put them in the public cache.
    gitconfig = tmp_path / "gitconfig"
    gitconfig.write_text('[credential]\n\thelper = "!f() { echo username=server; echo password=server-secret; }; f"\n')
    askpass = tmp_path / "askpass.sh"
    askpass.write_text("#!/bin/sh\necho server-secret\n")
    askpass.chmod(0o755)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(gitconfig))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_ASKPASS", str(askpass))
    ask = "protocol=https\nhost=github.com\npath=acme/secret-repo.git\n\n"

    def fill(env):
        return subprocess.run(["git", "credential", "fill"], input=ask, env=env, capture_output=True, text=True)

    assert "server-secret" in fill({**os.environ, "GIT_TERMINAL_PROMPT": "0"}).stdout   # the setup works
    for token in (None, TOKEN):
        result = fill(git_env(token))
        assert result.returncode != 0
        assert "server-secret" not in result.stdout + result.stderr


# ============================================================ tokenless public flow unchanged
def test_tokenless_flow_uses_the_server_token_for_metadata_and_no_git_credentials(github_api, monkeypatch):
    github_api["answer"] = (200, {"name": "itsdangerous", "private": False, "size": 1, "default_branch": "main"}, {})
    monkeypatch.setattr(StreamingPipeline, "_run_clone",
                        lambda self, *a: (_ for _ in ()).throw(streaming_pipeline.PipelineError("stop")))
    cache_lookups = []
    monkeypatch.setattr(StreamingPipeline, "_ls_remote_head", lambda self: cache_lookups.append(1))

    p = StreamingPipeline("https://github.com/pallets/itsdangerous", str(uuid.uuid4()))
    events = _run(p)
    assert not p.authenticated
    assert cache_lookups == [1]   # the cache is still consulted first
    assert github_api["requests"][0].headers["authorization"] == "Bearer server-token"
    assert any(e["event"] == "repo_meta" and e["data"]["default_branch"] == "main" for e in events)

    env = git_env(None)
    assert _git(env, "config", "--get-urlmatch", "http.extraheader", "https://github.com/pallets/x").stdout == ""


def test_tokenless_public_analysis_is_still_cached_and_replayed(local_repo, github_api):
    github_api["answer"] = (200, {"name": "secret-repo", "private": False}, {})
    first = StreamingPipeline(str(local_repo), str(uuid.uuid4()))
    assert _run(first)[-1]["data"]["cached"] is False
    second = StreamingPipeline(str(local_repo), str(uuid.uuid4()))
    done = _run(second)[-1]
    assert done["event"] == "analysis_complete" and done["data"]["cached"] is True
