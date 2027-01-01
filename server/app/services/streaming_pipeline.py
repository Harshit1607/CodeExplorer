"""
Streaming analysis pipeline.

Stages (progress is monotonic):
   0-15  Clone          clone_progress, repo_meta
  15-50  Scan           scan_started, file_complexity_batch, file_tree
  50-85  Deep analysis  language_dist, key_files, framework_detected, file_dependencies,
                        call_graph, architecture_ready, quickstart_ready
  86-92  AI report      ai_report_started, ai_report_ready   (waits for the search index, bounded,
                        so the report is written from retrieved code; see report_grounding.py)
   ||    Search index   search_index_progress, search_index_ready   (runs concurrently)
  100    Done           analysis_complete

Non-fatal problems are sent as `warning` events; only a fatal failure sends `error`.

Before cloning, the repository's current commit is looked up (`git ls-remote`). When that
`owner/repo@sha` is in the analysis cache, the stored events are replayed and the search index
is rebuilt from cached embeddings: no clone, no parsing, no embedding.

A private repository is analyzed with the requester's own GitHub token (`github_token`). Such an
analysis never reads or writes the analysis cache (nor the embedding cache) and is never shared
with other sessions; the token is used for the metadata request and the clone only, then
dropped. git gets it as an HTTP header through GIT_CONFIG_* environment variables, never in the
clone URL, on the command line or in the clone's .git/config. Every git command runs without
the server's own credentials (credential helpers, askpass), so without a token only public
repositories are reachable, and only those reach the cache.

Several people at once:
- When another session is analyzing the same `owner/repo@sha` right now, this session shows
  that run (its events are relayed, its results shared) instead of repeating it.
- A fresh run waits for one of MAX_CONCURRENT_ANALYSES slots before cloning (analysis_queue.py),
  streaming `queued` events with its position meanwhile.
- Blocking CPU work of every analysis shares one pool of ANALYSIS_WORKERS threads.

The call graph is not streamed (tens of MB on big repos): `call_graph` carries a summary and
the client queries /api/callgraph/... for the parts it shows.
"""
import asyncio
import base64
import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import httpx
from git import Repo, RemoteProgress

from app.core import config
from app.core.rate_limit import refund as refund_rate_limit
from app.services.ai_analyzer import AIAnalyzer
from app.services.analysis_cache import analysis_key, get_cache
from app.services.analysis_queue import BUSY_RETRY_SECONDS, QueueFull, analysis_queue, busy_message
from app.services.call_graph_query import CallGraphQuery
from app.services.code_analyzer import CodeAnalyzer
from app.services.code_chunker import CodeChunk, CodeChunker
from app.services.doc_files import collect_doc_chunks
from app.services.fs_utils import remove_tree
from app.services.llm import groq_api_key, llm_cooldown
from app.services.path_filters import non_primary_reason
from app.services.report_grounding import build_report_grounding
from app.services.vector_index import VectorIndex

# Progress events where only the latest one matters: a reconnect replays just that one.
_COALESCED_EVENTS = {"clone_progress", "search_index_progress", "queued"}
# Events that describe this run rather than the repository: never stored in the cache.
_RUN_ONLY_EVENTS = {"clone_progress", "search_index_progress", "search_index_ready",
                    "analysis_complete", "error", "queued", "shared_run"}
_RUN_ONLY_WARNING_STAGES = {"Cloning", "Indexing"}
CACHE_FORMAT = 1


class _LiveAnalysis:
    """A finished analysis of one commit, shared read-only by every session showing it."""

    def __init__(self, payload: Dict[str, Any], index: VectorIndex):
        self.payload = payload
        self.index = index


# analysis key -> live analysis; an entry disappears with the last session holding it.
_live_analyses: "weakref.WeakValueDictionary[str, _LiveAnalysis]" = weakref.WeakValueDictionary()

# analysis key -> the session analyzing (or replaying) that commit right now, until its run ends.
_in_flight: Dict[str, "StreamingPipeline"] = {}
# What _load_cached returns after showing another session's run of the same commit.
_SHARED_RUN = object()

_executor: Optional[ThreadPoolExecutor] = None
_executor_lock = threading.Lock()


def analysis_executor() -> ThreadPoolExecutor:
    """The thread pool every analysis runs its CPU-bound steps on (ANALYSIS_WORKERS threads)."""
    global _executor
    with _executor_lock:
        if _executor is None:
            _executor = ThreadPoolExecutor(max_workers=max(1, config.ANALYSIS_WORKERS),
                                           thread_name_prefix="analysis")
        return _executor

HEARTBEAT = ": heartbeat\n\n"
# How long an analysis started by POST /api/analyze/start waits for its first viewer (at least).
_FIRST_VIEWER_GRACE_SECONDS = 30


class PipelineError(Exception):
    """Fatal error: the analysis cannot continue. Its message is shown to the user."""


class PipelineCancelled(Exception):
    """Raised inside worker threads to stop work for a cancelled pipeline."""


INTERNAL_ERROR_MESSAGE = "The analysis failed because of an internal error. Please try again."

# User-facing errors about access to the repository (shown in the analysis form).
PRIVATE_OR_MISSING_MESSAGE = ("Repository not found, or it is private. To analyze a private repository, "
                              "add a GitHub access token that can read it.")
TOKEN_REJECTED_MESSAGE = ("GitHub rejected the access token: it is invalid, expired or revoked. "
                          "Create a new token and try again.")
TOKEN_NO_ACCESS_MESSAGE = ("Repository not found, or the access token cannot read it. A fine-grained "
                           "token needs this repository selected, with read-only Contents and "
                           "Metadata permissions.")
TOKEN_FORBIDDEN_MESSAGE = ("GitHub refused the access token for this repository. If the repository "
                           "belongs to an organization, the token may need SSO authorization or the "
                           "organization's approval.")
# e.g. a fine-grained token with Metadata but without Contents permission.
TOKEN_NO_CONTENTS_MESSAGE = ("The access token can see this repository but cannot read its code. "
                             "Give the token read-only Contents permission.")
# What git prints when GitHub refuses a clone.
_GIT_AUTH_FAILED_RE = re.compile(r"Authentication failed|Invalid username or (?:token|password)"
                                 r"|could not read Username", re.I)
_GIT_NOT_FOUND_RE = re.compile(r"Repository not found|repository '[^']*' not found", re.I)
_GIT_FORBIDDEN_RE = re.compile(r"returned error: 403|Permission to \S+ denied|access to repository not granted", re.I)

# Clone folders are named `<session uuid>-<8 hex>`; only names like that are ever deleted
# from CLONE_DIR, so pointing it at a shared directory can't wipe unrelated files.
_CLONE_NAME_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(-[0-9a-f]{8})?$")


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill git and its helpers (git-remote-https, index-pack), which hold its stderr pipe open."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        else:
            os.killpg(proc.pid, signal.SIGKILL)   # git leads its own process group (start_new_session)
    except (OSError, subprocess.SubprocessError):
        pass
    if proc.poll() is None:
        proc.kill()


def _basic_auth(token: str) -> str:
    """The HTTP Basic credentials GitHub accepts for git over HTTPS with any kind of token."""
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


def git_env(token: Optional[str] = None) -> Dict[str, str]:
    """
    Environment for every git command. git never prompts and never uses credentials stored on
    the server (credential helpers, askpass programs), so a private repository is only
    reachable with the requester's token. That token is passed as an HTTP header for
    https://github.com/ only, through GIT_CONFIG_* variables: they apply to this process alone
    and are never written to the clone's .git/config, unlike `git clone -c`.
    """
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": ""}
    count = env.get("GIT_CONFIG_COUNT", "")
    n = int(count) if count.isdigit() else 0   # keep entries the host itself passes this way
    entries = [("credential.helper", "")]       # an empty helper resets the helper list
    if token:
        entries.append(("http.https://github.com/.extraHeader", f"Authorization: Basic {_basic_auth(token)}"))
    for key, value in entries:
        env[f"GIT_CONFIG_KEY_{n}"] = key
        env[f"GIT_CONFIG_VALUE_{n}"] = value
        n += 1
    env["GIT_CONFIG_COUNT"] = str(n)
    return env


def clean_clone_dir(base_dir: Optional[str] = None) -> int:
    """Delete clone folders left behind by a previous server run. Returns how many were removed."""
    base_dir = base_dir or config.CLONE_DIR
    try:
        names = os.listdir(base_dir)
    except OSError:
        return 0
    removed = 0
    for name in names:
        path = os.path.join(base_dir, name)
        if _CLONE_NAME_RE.match(name) and os.path.isdir(path) and not os.path.islink(path):
            remove_tree(path)
            removed += 1
    if removed:
        print(f"Removed {removed} orphaned clone folder(s) from {base_dir}")
    return removed


def format_sse(event: str, stage: str, progress: int, data: Any) -> str:
    msg = {
        "event": event,
        "stage": stage,
        "progress": progress,
        "data": data,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    return f"data: {json.dumps(msg, default=str)}\n\n"


class _CloneProgress(RemoteProgress):
    """Forward git clone progress to the pipeline (throttled)."""

    def __init__(self, pipeline: "StreamingPipeline"):
        super().__init__()
        self.pipeline = pipeline
        self._last = 0.0

    def update(self, op_code, cur_count, max_count=None, message=""):
        now = time.time()
        if now - self._last < 0.5 or not max_count:
            return
        self._last = now
        op = op_code & RemoteProgress.OP_MASK
        label = {
            RemoteProgress.COUNTING: "Counting objects",
            RemoteProgress.COMPRESSING: "Compressing objects",
            RemoteProgress.RECEIVING: "Receiving objects",
            RemoteProgress.RESOLVING: "Resolving deltas",
            RemoteProgress.CHECKING_OUT: "Checking out files",
        }.get(op, "Cloning")
        pct = cur_count / max_count
        self.pipeline.emit_threadsafe("clone_progress", "Cloning", 2 + int(pct * 12), {
            "phase": label,
            "current": int(cur_count),
            "total": int(max_count),
            "message": self.pipeline._redact((message or "").strip()),
        })


class StreamingPipeline:
    def __init__(self, repo_url: str, session_id: Optional[str] = None,
                 github_token: Optional[str] = None):
        self.repo_url = repo_url.strip().rstrip("/")
        self.repo_id = str(uuid.UUID(session_id)) if session_id else str(uuid.uuid4())
        # The requester's token: held until the clone is done, then dropped (see _drop_token).
        # `authenticated` outlives it: such an analysis never touches the cache.
        self._github_token: Optional[str] = github_token or None
        self._secrets: List[str] = [github_token, _basic_auth(github_token)] if github_token else []
        self.authenticated = bool(github_token)

        self.base_dir = config.CLONE_DIR
        # Unique per pipeline, so a restarted session never shares a folder with the old one.
        self.repo_path = os.path.join(self.base_dir, f"{self.repo_id}-{uuid.uuid4().hex[:8]}")
        os.makedirs(self.base_dir, exist_ok=True)

        self.analyzer = CodeAnalyzer(self.repo_path)
        self.vector_index = VectorIndex()

        self.history: List[str] = []
        self._coalesced_at: Dict[str, int] = {}   # event -> its slot in history
        # Repository-level events, kept (by reference) for the analysis cache.
        self._replayable: List[Tuple[str, str, int, Any]] = []
        self.clients: Set[asyncio.Queue] = set()
        # Sessions of the same commit showing this run (see _follow); they keep it alive too.
        self.followers: Set[asyncio.Queue] = set()
        self._in_flight_key: Optional[str] = None
        self._leader: Optional["StreamingPipeline"] = None   # the run this session shows, if any
        self._queue_position: Optional[int] = None
        self.progress = 0
        self.is_done = False
        self.repo_meta: Dict[str, Any] = {"url": self.repo_url, "name": self.repo_url.split("/")[-1]}
        self.warnings: List[str] = []
        # Deep-analysis results kept server-side for chat / search (filled as stages finish).
        self.results: Dict[str, Any] = {}
        # Every chunk (code + docs/config), kept until the AI report has picked its excerpts.
        self.chunks: List[CodeChunk] = []
        self._chunks_ready = asyncio.Event()
        self.commit_sha: Optional[str] = None
        self.from_cache = False
        self._cache_chunks: List[CodeChunk] = []   # what the analysis cache stores for replay
        self._cg_query: Optional[CallGraphQuery] = None
        self._live: Optional[_LiveAnalysis] = None
        self.started_at = time.time()
        self.last_access = time.time()
        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.client_key: Optional[str] = None   # who started it (per-client limit)
        self.rate_stamp: Optional[float] = None  # analyze hit reserved for this pipeline
        self.cancelled = False
        self._task: Optional[asyncio.Task] = None
        self._cache_persisted = asyncio.Event()
        self._abandon_timer: Optional[asyncio.TimerHandle] = None
        self._clone_proc: Optional[subprocess.Popen] = None
        self._clone_timed_out = False

    # ------------------------------------------------------------------ events
    def touch(self) -> None:
        self.last_access = time.time()

    def subscribe(self) -> Tuple[List[str], asyncio.Queue]:
        """Atomically snapshot history and register a queue (no events lost or duplicated)."""
        q: asyncio.Queue = asyncio.Queue()
        self.clients.add(q)
        self.touch()
        if self._abandon_timer:
            self._abandon_timer.cancel()
            self._abandon_timer = None
        return list(self.history), q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self.clients.discard(q)
        self.touch()
        self._maybe_abandoned()

    @property
    def watched(self) -> bool:
        """Someone still wants this run: a viewer, or another session showing it."""
        return bool(self.clients or self.followers)

    def _maybe_abandoned(self) -> None:
        if not self.watched and self.running and self._abandon_timer is None:
            # Nobody is watching: cancel after a grace period unless a viewer (re)connects.
            loop = self.loop
            if loop is None or loop.is_closed():
                return
            grace = max(0, config.ANALYSIS_ABANDON_GRACE_SECONDS)
            loop.call_soon_threadsafe(self._arm_abandon_timer, grace)

    def _arm_abandon_timer(self, grace: float) -> None:
        if self._abandon_timer is None and not self.watched and self.running:
            self._abandon_timer = self.loop.call_later(grace, self._cancel_if_abandoned)

    def _cancel_if_abandoned(self) -> None:
        self._abandon_timer = None
        if not self.watched and self.running:
            print(f"[{self.repo_id}] no viewers left; cancelling analysis")
            self.cancel()

    def leave(self) -> None:
        """The client that started this run moved on to another analysis: cancel it, unless other
        sessions show it; then it goes on for them and stops counting against that client."""
        if self.followers:
            self.client_key = None
        else:
            self.cancel()

    def follow(self) -> Tuple[List[Tuple[Optional[str], str]], asyncio.Queue]:
        """Like subscribe(), for another session relaying this run: a snapshot of (event, message)
        (event is None where it doesn't matter) and a queue of (event, message, terminal)."""
        q: asyncio.Queue = asyncio.Queue()
        self.followers.add(q)
        if self._abandon_timer:
            self._abandon_timer.cancel()
            self._abandon_timer = None
        slots = {i: event for event, i in self._coalesced_at.items()}
        return [(slots.get(i), msg) for i, msg in enumerate(self.history)], q

    def unfollow(self, q: asyncio.Queue) -> None:
        self.followers.discard(q)
        self._maybe_abandoned()

    # ------------------------------------------------------------- lifecycle
    @property
    def running(self) -> bool:
        """Still working and not cancelled (counts against the concurrency limits)."""
        return not self.is_done and not self.cancelled

    def start(self) -> asyncio.Task:
        self.loop = asyncio.get_running_loop()
        self._task = asyncio.create_task(self.run())
        return self._task

    def cancel(self) -> None:
        """Stop the analysis: kill a running clone and cancel the pipeline task."""
        if self.is_done or self.cancelled:
            return
        self.cancelled = True
        proc = self._clone_proc
        if proc and proc.poll() is None:
            _kill_tree(proc)
        if self._task and not self._task.done():
            self._task.cancel()

    def emit(self, event: str, stage: str, progress: Optional[int] = None,
             data: Any = None, terminal: bool = False) -> None:
        """Must be called on the event loop thread."""
        if progress is not None:
            self.progress = max(self.progress, min(progress, 100))
        data = data if data is not None else {}
        msg = format_sse(event, stage, self.progress, data)
        if event not in _RUN_ONLY_EVENTS and not (event == "warning" and stage in _RUN_ONLY_WARNING_STAGES):
            self._replayable.append((event, stage, self.progress, data))
        self._publish(event, msg, terminal)

    def _remove_coalesced(self, event: str) -> None:
        index = self._coalesced_at.pop(event, None)
        if index is None:
            return
        self.history.pop(index)
        for name, slot in self._coalesced_at.items():
            if slot > index:
                self._coalesced_at[name] = slot - 1

    def _publish(self, event: Optional[str], msg: str, terminal: bool = False) -> None:
        """Add a formatted event to the history and send it to viewers and followers."""
        if event in _COALESCED_EVENTS and event in self._coalesced_at:
            self.history[self._coalesced_at[event]] = msg
        else:
            if event in _COALESCED_EVENTS:
                self._coalesced_at[event] = len(self.history)
            self.history.append(msg)
        for q in list(self.clients):
            q.put_nowait((msg, terminal))
        for q in list(self.followers):
            q.put_nowait((event, msg, terminal))

    def emit_threadsafe(self, *args, **kwargs) -> None:
        if self.loop:
            self.loop.call_soon_threadsafe(lambda: self.emit(*args, **kwargs))

    def warn(self, stage: str, message: str) -> None:
        self.warnings.append(message)
        self.emit("warning", stage, None, {"message": message})

    def _redact(self, text: str) -> str:
        """`text` with the requester's token (in any form git or httpx might print) masked."""
        for secret in self._secrets:
            text = text.replace(secret, "***")
        return text

    def _drop_token(self) -> None:
        """Forget the requester's token: it is only needed for the metadata request and the clone."""
        self._github_token = None
        self._secrets = []

    def _cache(self):
        """The analysis cache, or None for an analysis made with a token (private code is never
        cached, and nothing cached is served to it)."""
        return None if self.authenticated else get_cache()

    def expect_viewer(self) -> None:
        """Started without a viewer (POST /api/analyze/start): cancelled like an abandoned analysis
        unless one subscribes in time."""
        if not self.clients:
            self._arm_abandon_timer(max(config.ANALYSIS_ABANDON_GRACE_SECONDS, _FIRST_VIEWER_GRACE_SECONDS))

    async def _in_thread(self, fn, *args):
        """Run CPU-bound work on the shared analysis pool (waits on git or the network go to
        asyncio.to_thread, so they never hold a worker the CPU work needs)."""
        return await self.loop.run_in_executor(analysis_executor(), fn, *args)

    def call_graph_query(self) -> Optional[CallGraphQuery]:
        """Query view of the finished call graph (None until the call graph stage is done)."""
        graph = self.results.get("call_graph")
        if graph is None:
            return None
        if self._cg_query is None or self._cg_query.graph is not graph:
            self._cg_query = CallGraphQuery(graph)
        return self._cg_query

    # -------------------------------------------------------------------- run
    async def run(self) -> None:
        self.loop = asyncio.get_running_loop()
        index_task: Optional[asyncio.Task] = None
        save = None
        try:
            if self.authenticated:
                self.emit("clone_progress", "Cloning", 1, {"phase": "Checking access to the repository"})
                cached = None
            else:
                self.emit("clone_progress", "Cloning", 1, {"phase": "Checking for a cached analysis"})
                cached = await self._load_cached()
            if cached is _SHARED_RUN:
                store = None   # another session's run of this commit was shown; it caches the result
            elif cached:
                store = await self._replay_cached(cached)
            else:
                store = None if self.authenticated else self._store_in_cache
                # Metadata first: its size decides whether the repository may be cloned at all.
                await self._fetch_repo_meta()
                self._check_repo_size()
                await self._wait_for_slot()
                await self._clone_repo()
                self._drop_token()
                await self._scan_files()

                index_task = asyncio.create_task(self._build_search_index())
                await self._run_deep_analysis()
                await self._generate_ai_report(self._report_input(), index_task)
                await index_task
                # Later sessions of this commit start from memory now, not after the cache write.
                self._share(self._cache_payload())

            self.emit("analysis_complete", "Complete", 100, {
                "message": "All done",
                "files": len(self.analyzer.files),
                "duration_seconds": round(time.time() - self.started_at, 1),
                "warnings": self.warnings,
                "search_index": self.vector_index.info(),
                "commit": self.commit_sha,
                "cached": self.from_cache,
            }, terminal=True)
            save = store
        except (asyncio.CancelledError, PipelineCancelled):
            self.cancelled = True
            if index_task and not index_task.done():
                index_task.cancel()
            self.emit("error", "Pipeline", None,
                      {"message": "The analysis was cancelled.", "fatal": True}, terminal=True)
        except QueueFull:
            if index_task and not index_task.done():
                index_task.cancel()
            refund_rate_limit("analyze", self.client_key, self.rate_stamp)
            self.rate_stamp = None
            self.emit("error", "Pipeline", None,
                      {"message": busy_message(), "fatal": True,
                       "rate_limited": True, "retry_after": BUSY_RETRY_SECONDS}, terminal=True)
        except Exception as e:
            if index_task and not index_task.done():
                index_task.cancel()
            print(f"[{self.repo_id}] pipeline failed: {self._redact(repr(e))}")
            message = self._redact(str(e)) if isinstance(e, PipelineError) else INTERNAL_ERROR_MESSAGE
            self.emit("error", "Pipeline", None, {"message": message, "fatal": True}, terminal=True)
        finally:
            self._drop_token()
            self.is_done = True
            analysis_queue.release(self)   # the next analysis in line may start
            self.touch()
            if self._abandon_timer:
                self._abandon_timer.cancel()
                self._abandon_timer = None
            self.chunks = []
            if self._leader is None:   # the analyzer of a run it showed is not its to clear
                self.analyzer._file_contents.clear()
            await asyncio.to_thread(remove_tree, self.repo_path)
            try:
                if save:
                    try:
                        await asyncio.to_thread(save)
                    except Exception as e:
                        print(f"[{self.repo_id}] caching failed: {e!r}")
            finally:
                self._cache_persisted.set()
                if self._in_flight_key and _in_flight.get(self._in_flight_key) is self:
                    del _in_flight[self._in_flight_key]
            self._replayable = []  # only needed to fill the cache
            self._cache_chunks = []

    # ---------------------------------------------------------- stage 1: clone
    def _owner_and_name(self) -> Optional[Tuple[str, str]]:
        parts = self.repo_url.split("/")
        if len(parts) < 2:
            return None
        name = parts[-1][:-4] if parts[-1].endswith(".git") else parts[-1]
        return parts[-2], name

    async def _fetch_repo_meta(self) -> None:
        ids = self._owner_and_name()
        if not ids:
            return
        headers = {"Accept": "application/vnd.github+json"}
        # The requester's own token, never the server's, for an analysis made with a token.
        token = self._github_token if self.authenticated else config.GITHUB_TOKEN
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            # Renamed / transferred repositories answer with a redirect to the new location.
            async with httpx.AsyncClient(timeout=10.0, headers=headers, follow_redirects=True) as client:
                resp = await client.get(f"https://api.github.com/repos/{ids[0]}/{ids[1]}")
            status = resp.status_code
            meta = resp.json() if status == 200 else None
            if status == 200 and not isinstance(meta, dict):
                raise ValueError("unexpected repository metadata")
            rate_limited = status == 429 or (status == 403 and (
                resp.headers.get("x-ratelimit-remaining") == "0" or "rate limit" in resp.text.lower()))
        except Exception as e:
            print(f"[{self.repo_id}] repository metadata request failed: {self._redact(repr(e))}")
            self.warn("Cloning", "Could not fetch repository metadata from GitHub.")
            return

        if self.authenticated and not rate_limited and status in (401, 403, 404):
            # The token's answer decides at once, instead of a confusing clone failure later.
            raise PipelineError({401: TOKEN_REJECTED_MESSAGE, 403: TOKEN_FORBIDDEN_MESSAGE,
                                 404: TOKEN_NO_ACCESS_MESSAGE}[status])
        if status == 200:
            if meta.get("private") and not self.authenticated:
                # Visible only through the server's GITHUB_TOKEN: never to an anonymous requester.
                raise PipelineError(PRIVATE_OR_MISSING_MESSAGE)
            self.repo_meta.update({
                "name": meta.get("name"),
                "description": meta.get("description"),
                "stars": meta.get("stargazers_count"),
                "language": meta.get("language"),
                "size": meta.get("size"),
                "default_branch": meta.get("default_branch"),
            })
            self.emit("repo_meta", "Cloning", 2, self.repo_meta)
        elif status in (403, 429):
            if self.authenticated:
                self.warn("Cloning", "GitHub API rate limit reached for this token; repository metadata is limited.")
            else:
                self.warn("Cloning", "GitHub API rate limit reached; repository metadata is limited. Set GITHUB_TOKEN to raise the limit.")
        else:
            self.warn("Cloning", f"GitHub API returned {status} for repository metadata.")

    def _check_repo_size(self) -> None:
        """Refuse repositories above MAX_REPO_SIZE_MB (GitHub reports `size` in KB)."""
        limit_mb = config.MAX_REPO_SIZE_MB
        size_kb = self.repo_meta.get("size")
        if limit_mb <= 0 or not isinstance(size_kb, (int, float)):
            return
        if size_kb > limit_mb * 1024:
            raise PipelineError(f"Repository is too large to analyze ({size_kb / 1024:,.0f} MB; "
                                f"this server's limit is {limit_mb:,} MB).")

    async def _wait_for_slot(self) -> None:
        """Wait for one of the MAX_CONCURRENT_ANALYSES slots, streaming the place in line."""
        def on_position(position: int, waiting: int, running: int) -> None:
            if position != self._queue_position:
                self._queue_position = position
                self.emit("queued", "Queued", None, {"position": position, "waiting": waiting,
                                                      "running": running, "slots": analysis_queue.limit()})

        await analysis_queue.acquire(self, on_position)
        if self._queue_position is not None:
            self._remove_coalesced("queued")
            self._queue_position = None
            self.emit("clone_progress", "Cloning", None, {"phase": "Your turn: starting the analysis"})

    async def _clone_repo(self) -> None:
        self.emit("clone_progress", "Cloning", 3, {"phase": "Starting clone"})

        progress = _CloneProgress(self)
        try:
            branch = await asyncio.to_thread(self._run_clone, progress)
        except (PipelineError, PipelineCancelled):
            raise
        except Exception as e:
            print(f"[{self.repo_id}] clone failed: {self._redact(repr(e))}")
            raise PipelineError("Clone failed: could not run git.")

        # Fallback metadata when the GitHub API was unavailable.
        if not self.repo_meta.get("default_branch") and branch:
            self.repo_meta["default_branch"] = branch
            self.emit("repo_meta", "Cloning", 14, self.repo_meta)
        self.emit("clone_progress", "Cloning", 15, {"phase": "Clone complete"})

    def _run_clone(self, progress: RemoteProgress) -> Optional[str]:
        """Shallow-clone into repo_path (blocking). Killed on timeout or cancellation."""
        remove_tree(self.repo_path)
        if self.cancelled:
            raise PipelineCancelled()
        cmd = ["git", "clone", "--depth", "1", "--single-branch", "--progress",
               "--", self.repo_url, self.repo_path]
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, env=git_env(self._github_token),
                                start_new_session=True)
        self._clone_proc = proc
        if self.cancelled:   # cancel() ran before the process handle was published
            _kill_tree(proc)

        def _on_timeout():
            if proc.poll() is None:
                self._clone_timed_out = True
                _kill_tree(proc)

        timer = None
        if config.CLONE_TIMEOUT_SECONDS > 0:
            timer = threading.Timer(config.CLONE_TIMEOUT_SECONDS, _on_timeout)
            timer.daemon = True
            timer.start()
        tail: List[str] = []
        try:
            # git separates progress updates with \r and messages with \n.
            buf = b""
            while True:
                chunk = proc.stderr.read1(4096) if hasattr(proc.stderr, "read1") else proc.stderr.read(4096)
                if not chunk:
                    break
                buf += chunk
                *lines, buf = re.split(rb"[\r\n]", buf)
                for raw in lines:
                    line = raw.decode("utf-8", "replace").rstrip()
                    if line:
                        progress._parse_progress_line(line)
                        tail = (tail + [line])[-20:]
            if buf.strip():
                tail.append(buf.decode("utf-8", "replace").strip())
            code = proc.wait()
        finally:
            if timer:
                timer.cancel()
            if proc.stderr:
                proc.stderr.close()
            self._clone_proc = None

        if self.cancelled:
            raise PipelineCancelled()
        if self._clone_timed_out:
            raise PipelineError(f"Clone failed: timed out after {config.CLONE_TIMEOUT_SECONDS}s.")
        if code != 0:
            raise PipelineError(self._clone_failure(self._redact("\n".join(progress.error_lines + tail))))
        repo = Repo(self.repo_path)
        try:
            self.commit_sha = repo.head.commit.hexsha   # the cache key of this analysis
        except Exception:
            pass
        try:
            return repo.active_branch.name
        except Exception:
            return None

    def _clone_failure(self, detail: str) -> str:
        """The user-facing message for a failed clone, from git's output."""
        # For a private repository GitHub asks for credentials, or answers "not found".
        not_found = _GIT_NOT_FOUND_RE.search(detail)
        auth_failed = _GIT_AUTH_FAILED_RE.search(detail)
        if not self.authenticated:
            if not_found or auth_failed:
                return PRIVATE_OR_MISSING_MESSAGE
        elif not_found:
            return TOKEN_NO_ACCESS_MESSAGE
        elif auth_failed:
            return TOKEN_REJECTED_MESSAGE
        elif _GIT_FORBIDDEN_RE.search(detail):
            return TOKEN_NO_CONTENTS_MESSAGE
        m = re.search(r"(?:fatal|error): [^\n]+", detail)
        reason = m.group(0).strip().rstrip("'") if m else "repository not found, private, or unreachable"
        return f"Clone failed: {reason}"

    # ----------------------------------------------------------- stage 2: scan
    async def _scan_files(self) -> None:
        paths = await self._in_thread(self.analyzer._get_source_files)
        paths.sort()  # deterministic ordering regardless of thread scheduling
        total = len(paths)
        self.emit("scan_started", "Scanning", 16, {"total_files": total})
        if total == 0:
            self.warn("Scanning", "No supported source files were found in this repository.")

        def _analyze(path: Path):
            if self.cancelled:
                return path, None
            return path, self.analyzer._analyze_file(path)

        done = 0
        size = max(1, config.SCAN_BATCH_SIZE)
        for i in range(0, total, size):
            batch = paths[i:i + size]
            results = await asyncio.gather(*(self._in_thread(_analyze, p) for p in batch))
            payload = []
            for path, meta in results:
                if not meta:
                    continue
                rel = str(path.relative_to(self.repo_path)).replace("\\", "/")
                self.analyzer.files[rel] = meta
                self.analyzer.all_imports.extend(meta.get("imports", []))
                payload.append({
                    "file": rel,
                    "language": meta.get("language"),
                    "lines": meta.get("lines", 0),
                    "functions": meta.get("functions", []),
                    "classes": meta.get("classes", []),
                    "imports": meta.get("imports", []),
                })
            done += len(batch)
            self.emit("file_complexity_batch", "Scanning", 16 + int(34 * done / max(total, 1)), {
                "files": payload, "processed": done, "total": total,
            })

        tree = await self._in_thread(self.analyzer._build_file_tree)
        self.emit("file_tree", "Scanning", 50, tree)

    # -------------------------------------------------- stage 3: deep analysis
    async def _run_deep_analysis(self) -> None:
        """Runs the static analysis stages (results land in `self.results`)."""
        a = self.analyzer
        stage = "Analyzing"

        languages = await self._in_thread(a._language_stats)
        self.results["languages"] = languages
        self.emit("language_dist", stage, 52, languages)

        entry_points = await self._in_thread(a._entry_points)
        key_files = await self._in_thread(a._key_files)
        self.results.update(entry_points=entry_points, key_files=key_files)
        self.emit("key_files", stage, 55, {"key_files": key_files, "entry_points": entry_points})

        def _deps():
            deps = a._extract_dependencies()
            a._collect_dependency_sets(deps)
            return deps, a._detect_frameworks(), a._detect_databases()

        deps, frameworks, databases = await self._in_thread(_deps)
        self.results.update(dependencies=deps, frameworks=frameworks, databases=databases)
        self.emit("framework_detected", stage, 60, {
            "frameworks": frameworks, "databases": databases, "dependencies": deps,
        })

        file_deps = await self._in_thread(a._build_file_dependencies)
        self.results["file_dependencies"] = file_deps
        self.emit("file_dependencies", stage, 66, file_deps)

        call_graph = await self._in_thread(a._build_call_graph, file_deps, frameworks, databases)
        self.results["call_graph"] = call_graph
        # Only the summary is streamed; the graph itself is served by /api/callgraph/...
        self.emit("call_graph", stage, 74, await self._in_thread(lambda: self.call_graph_query().summary()))

        def _arch():
            return a._architecture(frameworks, databases, file_deps, entry_points)

        self.emit("architecture_ready", stage, 80, await self._in_thread(_arch))

        def _qs():
            return {
                "readme": a._extract_readme(),
                "package_manager": a._detect_package_manager(),
                "run_scripts": a._extract_run_scripts(),
                "build_systems": a._build_systems(),
            }

        quickstart = await self._in_thread(_qs)
        self.results["quickstart"] = quickstart
        self.emit("quickstart_ready", stage, 84, quickstart)

    def _report_input(self) -> Dict[str, Any]:
        """The metadata the AI report is written from (also rebuilt for cached analyses)."""
        r = self.results
        return {
            "repoMeta": self.repo_meta,
            "languages": r.get("languages"),
            "frameworks": r.get("frameworks"),
            "databases": r.get("databases"),
            "entryPoints": r.get("entry_points"),
            "keyFiles": r.get("key_files"),
            "complexity": {"fileList": [
                {"file": rel, "lines": m.get("lines", 0),
                 "functions": m.get("functions", []), "classes": m.get("classes", [])}
                for rel, m in self.analyzer.files.items()
            ]},
            "quickstart": r.get("quickstart"),
            "file_dependencies": r.get("file_dependencies"),
        }

    # ------------------------------------------------------ stage 4: AI report
    async def _generate_ai_report(self, report_input: Dict[str, Any],
                                  index_task: Optional[asyncio.Task]) -> None:
        """
        Write the report from retrieved code. The index finishes long after the static analysis
        (seconds vs minutes on big repos), so wait for it, but at most AI_REPORT_INDEX_WAIT_SECONDS;
        then use the part that is already searchable (product code is embedded first).
        `index_task` is None when the index is already built (a shared cached analysis).
        """
        stage = "AI Report"
        try:
            grounding = None
            if groq_api_key():  # without a key the report is an error message; don't wait for it
                cooldown_active = bool(llm_cooldown.remaining())
                if cooldown_active:
                    self.emit("ai_report_started", stage, 86, {
                        "waiting_for_index": False,
                        "max_wait_seconds": config.AI_REPORT_INDEX_WAIT_SECONDS,
                    })
                else:
                    await self._chunks_ready.wait()  # chunking is quick; embedding is what takes time
                    waiting = index_task is not None and not index_task.done()
                    self.emit("ai_report_started", stage, 86, {
                        "waiting_for_index": waiting,
                        "max_wait_seconds": config.AI_REPORT_INDEX_WAIT_SECONDS,
                    })
                    if waiting:
                        try:
                            await asyncio.wait_for(asyncio.shield(index_task),
                                                   timeout=max(0, config.AI_REPORT_INDEX_WAIT_SECONDS))
                        except asyncio.TimeoutError:
                            pass  # use the partial index
                        except Exception:
                            pass  # the index task reports its own failure; ground on chunks alone
                    a = self.analyzer
                    grounding = await self._in_thread(lambda: build_report_grounding(
                        self.chunks, self.vector_index, self.results.get("entry_points"),
                        self.results.get("key_files"), a.found_routes, self.results.get("call_graph"),
                        a.files, config.AI_REPORT_CODE_CHARS, self.results.get("frameworks"),
                        self.results.get("databases")))
            report = await AIAnalyzer(report_input, grounding).generate_report()
        except Exception as e:
            print(f"[{self.repo_id}] AI report failed: {e!r}")
            self.warn(stage, "AI report failed.")
            report = {"error": "Failed to generate AI report."}
        finally:
            self.chunks = []  # the index keeps what it embedded; drop the rest
        # A failed report is not cached: a later run of the same commit tries again.
        if not (isinstance(report, dict) and report.get("error")):
            self.results["ai_report"] = report
        self.emit("ai_report_ready", stage, 92, report)

    # ----------------------------------------------- concurrent: vector index
    def _chunk_files(self) -> List[CodeChunk]:
        """Chunks of primary code plus docs/config files. Test, generated and vendored source
        files are skipped (they slow indexing down and crowd out the product's own code) unless
        no other code is left."""
        chunker = CodeChunker()
        chunks: List[CodeChunk] = []
        other: List[Tuple[str, dict]] = []
        for rel, meta in self.analyzer.files.items():
            if meta.get("skipped"):
                continue
            if config.INDEX_SKIP_NON_PRIMARY and non_primary_reason(rel):
                other.append((rel, meta))
                continue
            content = self.analyzer._file_contents.get(rel) or meta.get("content", "")
            chunks.extend(chunker.chunk_file(rel, content, meta.get("language", ""), meta.get("symbols")))
        self.vector_index.skipped_files = len(other) if chunks else 0
        if not chunks:
            for rel, meta in other:
                content = self.analyzer._file_contents.get(rel) or meta.get("content", "")
                chunks.extend(chunker.chunk_file(rel, content, meta.get("language", ""), meta.get("symbols")))
        # README, docs/, Dockerfile, compose, CI, .env.example, Makefile (tagged docs/config)
        chunks.extend(collect_doc_chunks(str(self.repo_path), self.analyzer._keep_dir))
        return chunks

    async def _build_search_index(self, chunks: Optional[List[CodeChunk]] = None) -> None:
        stage = "Indexing"
        index = self.vector_index
        try:
            if chunks is None:
                chunks = await self._in_thread(self._chunk_files)
            # Chunked even without vector search: the AI report quotes entry points and key files.
            self.chunks = chunks
            if self._cache() is not None:
                self._cache_chunks = chunks
        finally:
            self._chunks_ready.set()

        if not config.VECTOR_SEARCH_ENABLED:
            index.status = "unavailable"
            self.emit("search_index_ready", stage, None, index.info())
            return

        index.total_chunks = len(chunks)
        self.emit("search_index_progress", stage, None, {"status": "building", "indexed": 0, "total": len(chunks)})

        last = [0.0]

        def _progress(done: int, total: int):
            if self.cancelled:
                raise PipelineCancelled()   # stops the embedding loop after this batch
            now = time.time()
            if now - last[0] >= 0.5 or done >= total:
                last[0] = now
                self.emit_threadsafe("search_index_progress", stage, None,
                                     {"status": "building", "indexed": done, "total": total,
                                      "searchable": done > 0})

        # Dedicated thread so a long embedding job never starves the analysis pool.
        await asyncio.to_thread(index.build, chunks, _progress, self._cache())
        if index.status != "ready":
            self.warn(stage, index.error or "Semantic index unavailable; search falls back to keywords.")
        self.emit("search_index_ready", stage, None, index.info())

    # ------------------------------------------------------------- analysis cache
    def _ls_remote_head(self) -> Optional[str]:
        """Current commit of the default branch, without cloning (None when unknown).
        Killed like a clone when the pipeline is cancelled."""
        if self.cancelled:
            raise PipelineCancelled()
        try:
            proc = subprocess.Popen(
                ["git", "ls-remote", "--", self.repo_url, "HEAD"], stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                env=git_env(self._github_token), start_new_session=True,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        self._clone_proc = proc
        if self.cancelled:   # cancel() ran before the process handle was published
            _kill_tree(proc)
        try:
            stdout, _ = proc.communicate(timeout=max(1, config.LS_REMOTE_TIMEOUT_SECONDS))
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            proc.communicate()
            return None
        finally:
            self._clone_proc = None
        if self.cancelled:
            raise PipelineCancelled()
        m = re.match(r"([0-9a-f]{40})\s+HEAD$", (stdout or "").strip(), re.M) if proc.returncode == 0 else None
        return m.group(1) if m else None

    async def _load_cached(self) -> Optional[Dict[str, Any]]:
        cache = self._cache()
        if cache is None:
            return None
        sha = await asyncio.to_thread(self._ls_remote_head)
        if not sha:
            return None  # unreachable or private: the clone reports the real error
        key = analysis_key(self.repo_url, sha)
        leader = _in_flight.get(key)
        while leader is not None and leader is not self:
            if leader.running:
                # Someone else is analyzing this commit right now: show their run.
                self.commit_sha = sha
                await self._follow(leader)
                return _SHARED_RUN
            # The terminal event may already have been sent while its deferred cache write is
            # still running; wait for that write, then perform the normal live/cache lookup.
            await leader._cache_persisted.wait()
            leader = _in_flight.get(key)
        # Until it ends, later sessions of this commit show this session's run (or replay); after
        # that they find its result in memory (_live_analyses) or in the cache.
        _in_flight[key] = self
        self._in_flight_key = key
        live = _live_analyses.get(key)
        if live is not None:
            # Another session shows this commit right now: share its data instead of a copy.
            self._live = live
            payload = live.payload
        else:
            payload = await self._in_thread(cache.get_analysis, key)
        if not payload or payload.get("format") != CACHE_FORMAT:
            return None
        self.commit_sha = sha
        return payload

    async def _follow(self, leader: "StreamingPipeline") -> None:
        """Show `leader`'s run of the same commit instead of repeating it: relay its events as
        they happen and share its results (chat, search and the call graph work on them). Ends
        when the leader's run does; its failure fails this session with the same message."""
        self._leader = leader
        snapshot, q = leader.follow()
        try:
            self._adopt(leader)
            self.emit("shared_run", "Cloning", None, {
                "message": "Someone else started analyzing this commit moments ago: showing that "
                           "analysis instead of running it twice."})
            for event, msg in snapshot:
                self._publish(event, msg)
            while True:
                event, msg, terminal = await q.get()
                self.progress = max(self.progress, leader.progress)
                if terminal:
                    break
                if event != "queued" and leader._queue_position is None:
                    self._remove_coalesced("queued")
                self._publish(event, msg)
        finally:
            leader.unfollow(q)
        self._adopt(leader)   # a replay replaces the leader's results: take the final ones
        if event != "analysis_complete":
            data = json.loads(msg[len("data: "):]).get("data") or {}
            raise PipelineError(data.get("message") or INTERNAL_ERROR_MESSAGE)

    def _adopt(self, leader: "StreamingPipeline") -> None:
        """Share the leader's results (live objects: they fill in as its run goes on)."""
        self.analyzer = leader.analyzer
        self.results = leader.results
        self.vector_index = leader.vector_index
        self.repo_meta = leader.repo_meta
        self.warnings = leader.warnings
        self.from_cache = leader.from_cache
        self.progress = max(self.progress, leader.progress)

    async def _replay_cached(self, payload: Dict[str, Any]):
        """Serve a cached analysis of the same commit: replay events, rebuild the index.
        Returns the cache write to run once the session is done, if any."""
        self.from_cache = True
        self.repo_meta.update(payload.get("repo_meta") or {})
        self.analyzer.files = payload.get("files") or {}
        self.analyzer.found_routes = payload.get("found_routes") or []
        self.results = payload.get("results") or {}
        for event, stage, progress, data in payload.get("events") or []:
            if event == "warning":
                self.warnings.append(data.get("message", ""))
            self.emit(event, stage, progress, data)

        index_task: Optional[asyncio.Task] = None
        if self._live is not None and self._live.index.status == "ready":
            self.vector_index = self._live.index
            # Only needed when the report is rewritten; the shared index holds the chunks.
            self.chunks = list(self.vector_index._data[0])
            self._chunks_ready.set()
            self.emit("search_index_ready", "Indexing", None, self.vector_index.info())
        else:
            stored = payload.get("chunks") or []
            # Tens of thousands of objects on a big repository: off the event loop.
            chunks = await self._in_thread(lambda: [CodeChunk(**c) for c in stored])
            self.vector_index.skipped_files = payload.get("index_skipped_files", 0)
            index_task = asyncio.create_task(self._build_search_index(chunks))

        store = None
        try:
            if "ai_report" in self.results:
                self.emit("ai_report_ready", "AI Report", 92, self.results["ai_report"])
            else:  # the stored run's report failed: try again
                await self._generate_ai_report(self._report_input(), index_task)
                if "ai_report" in self.results:
                    store = self._store_ai_report
            if index_task:
                await index_task
        except BaseException:
            if index_task and not index_task.done():
                index_task.cancel()
            raise
        self.chunks = []
        if index_task:
            self._share(payload)
        return store

    def _share(self, payload: Dict[str, Any]) -> None:
        """Offer this session's finished data to later sessions of the same commit."""
        if self.authenticated or self.vector_index.status != "ready" or not self.commit_sha:
            return
        # The shared index already holds the chunks.
        self._live = _LiveAnalysis({**payload, "chunks": []}, self.vector_index)
        _live_analyses[analysis_key(self.repo_url, self.commit_sha)] = self._live

    def _cache_payload(self) -> Dict[str, Any]:
        """The finished analysis as the cache stores it, without its chunks (the index holds them)."""
        return {
            "format": CACHE_FORMAT,
            "repo_url": self.repo_url,
            "commit": self.commit_sha,
            "repo_meta": self.repo_meta,
            # The report is replayed from results["ai_report"], or regenerated when missing.
            "events": [e for e in self._replayable if e[1] != "AI Report"],
            "results": self.results,
            "files": self.analyzer.files,
            "found_routes": self.analyzer.found_routes,   # the AI report's grounding needs them
            "index_skipped_files": self.vector_index.skipped_files,
        }

    def _store_in_cache(self) -> None:
        """Save a finished analysis for the next request of this commit (blocking)."""
        cache = self._cache()
        if cache is None or not self.commit_sha:
            return
        t = time.time()
        payload = {**self._cache_payload(), "chunks": [c.to_dict() for c in self._cache_chunks]}
        cache.put_analysis(analysis_key(self.repo_url, self.commit_sha), self.repo_url, self.commit_sha, payload)
        print(f"[{self.repo_id}] cached {self.repo_url}@{self.commit_sha[:12]} in {time.time() - t:.1f}s", flush=True)

    def _store_ai_report(self) -> None:
        """Add an AI report regenerated on replay to the stored analysis (blocking)."""
        cache = self._cache()
        key = analysis_key(self.repo_url, self.commit_sha)
        stored = cache.get_analysis(key) if cache else None
        if stored:
            stored["results"]["ai_report"] = self.results["ai_report"]
            cache.put_analysis(key, self.repo_url, self.commit_sha, stored)
