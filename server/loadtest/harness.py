"""
Concurrent-load harness: several simulated people using one CodeExplorer server at once.

    cd server && python -m loadtest.harness [--quick] [--cpus 2] [--json results.json]

Starts the real server in a subprocess (loadtest/serve.py: local fixture repositories instead
of GitHub, a fake embedding model, a mock Groq), then runs these scenarios against it, each
simulated person with their own client address (X-Forwarded-For, RATE_LIMIT_PROXY_HOPS=1):

  burst        more people than MAX_CONCURRENT_ANALYSES start different repositories at once,
               while others use chat / search / status / call graph on a finished analysis
  same_repo    several people start the same repository (same commit) at the same time,
               plus one who arrives a moment later
  llm_quota    the shared Groq quota is used up (mock answers 429) and several people chat
  big_replay   a big repository analyzed earlier is loaded from the on-disk cache while others
               use a finished analysis (a big replay can freeze the server for everyone)

It reports what people would feel and what the server did: who was refused or failed, how long
analyses took, queue positions shown, request latency while analyses run, live SSE delivery
delay, event-loop lag, thread and memory peaks, clones and embeddings done (duplicated work),
upstream LLM calls and analysis-cache (SQLite) errors. No network access or API key is needed.
"""
import argparse
import asyncio
import contextlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ORIGIN = "http://localhost:5173"


# ------------------------------------------------------------------------ fixtures
def _module_source(repo: str, i: int, n: int) -> str:
    """A Python module with imports, functions calling each other across files, and a class."""
    a, b = (i + 1) % n, (i * 7 + 3) % n
    lines = [f'"""{repo} module {i}: synthetic code for the load harness."""',
             f"from pkg.mod{a} import f{a}_0",
             f"from pkg.mod{b} import Handler{b}",
             "", ""]
    for k in range(6):
        lines += [f"def f{i}_{k}(value, scale={k + 1}):",
                  f'    """Step {k} of the {repo} pipeline for module {i}."""',
                  "    total = 0",
                  "    for item in range(value):",
                  f"        total += item * scale + {i}",
                  f"    return f{i}_{k + 1}(total) if total < {1000 * (k + 1)} else total" if k < 5
                  else f"    return f{a}_0(total) if total < 10 else Handler{b}().run(total)",
                  "", ""]
    lines += [f"class Handler{i}:",
              f'    """Handles {repo} requests for module {i}."""',
              "",
              "    def run(self, value):",
              f"        return f{i}_0(value)",
              "",
              "    def describe(self):",
              f'        return "{repo}-{i}"',
              ""]
    return "\n".join(lines)


def make_repo(base: str, owner: str, name: str, files: int) -> str:
    path = os.path.join(base, owner, name)
    os.makedirs(os.path.join(path, "pkg"))
    with open(os.path.join(path, "pkg", "__init__.py"), "w") as f:
        f.write("")
    for i in range(files):
        with open(os.path.join(path, "pkg", f"mod{i}.py"), "w") as f:
            f.write(_module_source(name, i, files))
    with open(os.path.join(path, "main.py"), "w") as f:
        f.write('from pkg.mod0 import f0_0\n\n\nif __name__ == "__main__":\n    print(f0_0(3))\n')
    with open(os.path.join(path, "README.md"), "w") as f:
        f.write(f"# {name}\n\nSynthetic repository for the CodeExplorer load harness.\n")
    git = ["git", "-C", path, "-c", "user.email=load@test", "-c", "user.name=load"]
    subprocess.run(git[:3] + ["init", "-q", "-b", "main"], check=True)
    subprocess.run(git + ["add", "."], check=True)
    subprocess.run(git + ["commit", "-q", "-m", "fixture"], check=True)
    return f"https://github.com/{owner}/{name}"


# ----------------------------------------------------------------------- mock Groq
class MockGroq:
    """OpenAI-compatible chat completions with a latency, and a switch for a used-up quota."""

    def __init__(self, latency: float):
        self.latency = latency
        self.retry_after: Optional[int] = None   # set: answer 429 (quota used up)
        self.calls = 0
        self.rejected = 0
        self.app = FastAPI()
        self.app.post("/openai/v1/chat/completions")(self.completions)

    async def completions(self, request: Request):
        self.calls += 1
        await request.body()
        if self.retry_after is not None:
            self.rejected += 1
            return JSONResponse(
                {"error": {"message": "Rate limit reached for model on tokens per minute (TPM): "
                                      f"Limit 8000, Used 8000. Please try again in {self.retry_after}s.",
                           "type": "tokens", "code": "rate_limit_exceeded"}},
                status_code=429, headers={"retry-after": str(self.retry_after)})
        await asyncio.sleep(self.latency)
        content = json.dumps({"architecture_summary": "mock", "module_breakdown": ["pkg: mock"],
                              "tech_stack_rationale": "mock", "entry_point_deep_dive": "mock",
                              "onboarding_advice": ["mock"]})
        return {"id": "mock", "object": "chat.completion", "created": int(time.time()), "model": "mock",
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": content}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}}


# --------------------------------------------------------------------------- helpers
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _pct(values: List[float], q: float) -> Optional[float]:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[min(len(ordered) - 1, int(q * len(ordered)))], 1)


def _summary_ms(values: List[float]) -> Dict[str, Any]:
    return {"n": len(values), "p50": _pct(values, 0.5), "p95": _pct(values, 0.95),
            "max": round(max(values), 1) if values else None}


class User:
    """One simulated person: their own client address, so per-client limits apply as in real use."""

    def __init__(self, base_url: str, n: int):
        self.n = n
        self.ip = f"10.{n // 65536 % 256}.{n // 256 % 256}.{n % 256}"
        self.client = httpx.AsyncClient(base_url=base_url, timeout=httpx.Timeout(120.0),
                                        headers={"X-Forwarded-For": self.ip, "Origin": ORIGIN})

    async def analyze(self, repo: str) -> Dict[str, Any]:
        """Follow one analysis over SSE to its end, the way the browser's EventSource does."""
        rec: Dict[str, Any] = {"user": self.ip, "repo": repo.rsplit("/", 1)[-1], "outcome": "disconnected",
                               "queue_positions": [], "deliver_ms": [], "message": None}
        session_id = str(uuid.uuid4())
        rec["session_id"] = session_id
        started = time.time()            # wall clock: compared with the server's event timestamps
        started_mono = time.monotonic()  # durations (the wall clock may jump)
        params = {"repo": repo, "session_id": session_id}
        try:
            async with self.client.stream("GET", "/api/analyze/stream", params=params,
                                          timeout=httpx.Timeout(None)) as resp:
                async for line in resp.aiter_lines():
                    if not line.startswith("data: "):
                        continue
                    msg = json.loads(line[len("data: "):])
                    now = time.time()
                    emitted = datetime.fromisoformat(msg["timestamp"]).timestamp()
                    if emitted >= started:   # live, not replayed history
                        rec["deliver_ms"].append((now - emitted) * 1000)
                    event, data = msg["event"], msg.get("data") or {}
                    if event == "queued" and data.get("position"):
                        rec["queue_positions"].append(data["position"])
                    elif event == "analysis_complete":
                        rec["outcome"] = "completed"
                        rec["cached"] = data.get("cached")
                        break
                    elif event == "error" and data.get("fatal"):
                        rec["message"] = data.get("message")
                        # Refused up front (rate_limited), or by a full line when it needed a slot.
                        busy = data.get("rate_limited") or "server is busy" in (rec["message"] or "")
                        rec["outcome"] = "rejected" if busy else "failed"
                        break
        except httpx.HTTPError as e:
            rec["outcome"], rec["message"] = "failed", repr(e)
        rec["seconds"] = round(time.monotonic() - started_mono, 2)
        return rec

    async def timed(self, method: str, url: str, **kw) -> Dict[str, Any]:
        t = time.perf_counter()
        try:
            resp = await self.client.request(method, url, **kw)
            status, body = resp.status_code, resp
        except httpx.HTTPError as e:
            status, body = 0, e
        return {"ms": (time.perf_counter() - t) * 1000, "status": status, "resp": body}

    async def close(self):
        await self.client.aclose()


class Interactive:
    """Someone exploring a finished analysis (health, status, search, call graph, chat) on a pace
    that stays inside the per-client rate limits."""

    PACE = {"health": 0.25, "status": 1.0, "search": 1.5, "callgraph": 2.0, "chat": 12.0}

    def __init__(self, user: User, session_id: str):
        self.user, self.session_id = user, session_id
        self.latency: Dict[str, List[float]] = {k: [] for k in self.PACE}
        self.errors: Dict[str, Dict[str, int]] = {k: {} for k in self.PACE}

    def _request(self, kind: str):
        sid = self.session_id
        if kind == "health":
            return "GET", "/api/health", {}
        if kind == "status":
            return "GET", f"/api/analyze/{sid}/status", {}
        if kind == "search":
            return "POST", "/api/search", {"json": {"query": "handler pipeline step", "session_id": sid}}
        if kind == "callgraph":
            return "GET", f"/api/callgraph/{sid}/functions", {"params": {"q": "f1", "limit": 50}}
        return "POST", "/api/chat", {"json": {"question": "How does module 1 call module 2?", "session_id": sid}}

    async def _loop(self, kind: str, stop: asyncio.Event):
        with contextlib.suppress(asyncio.TimeoutError):   # spread people out
            await asyncio.wait_for(stop.wait(), min(self.PACE[kind], 2.0) * (self.user.n % 10) / 10)
        while not stop.is_set():
            method, url, kw = self._request(kind)
            r = await self.user.timed(method, url, **kw)
            if r["status"] == 200:
                self.latency[kind].append(r["ms"])
            else:
                self.errors[kind][str(r["status"])] = self.errors[kind].get(str(r["status"]), 0) + 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), self.PACE[kind])

    async def run(self, stop: asyncio.Event):
        await asyncio.gather(*(self._loop(k, stop) for k in self.PACE))


# --------------------------------------------------------------------------- harness
class Harness:
    def __init__(self, args):
        self.args = args
        self.tmp = tempfile.mkdtemp(prefix="ce-load-")
        self.fixtures = os.path.join(self.tmp, "fixtures")
        self.port = _free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.mock = MockGroq(args.llm_latency)
        self.mock_port = _free_port()
        self.proc: Optional[subprocess.Popen] = None
        self.mock_task: Optional[asyncio.Task] = None
        self.log = None
        self.users = 0
        self.repos: Dict[str, str] = {}

    def user(self) -> User:
        self.users += 1
        return User(self.base, self.users)

    def _env(self) -> Dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG")}
        env.update({
            "PYTHONPATH": SERVER_DIR,
            "CLONE_DIR": os.path.join(self.tmp, "clones"),
            "ANALYSIS_CACHE_DIR": os.path.join(self.tmp, "cache"),
            "EMBEDDING_PRELOAD": "false",
            "GROQ_API_KEY": "loadtest",
            "GROQ_BASE_URL": f"http://127.0.0.1:{self.mock_port}",
            "RATE_LIMIT_PROXY_HOPS": "1",
            "LOADTEST_EMBED_MS": str(self.args.embed_ms),
            # https://github.com/<owner>/<name> -> the local fixture repository (clone and ls-remote)
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": f"url.file://{self.fixtures}/.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://github.com/",
        })
        if self.args.cpus:
            env["LOADTEST_CPUS"] = str(self.args.cpus)
        for item in self.args.env:
            key, _, value = item.partition("=")
            env[key] = value
        return env

    async def start(self):
        t = time.monotonic()
        names = ["warm", "shared"] + [f"repo{i}" for i in range(self.args.users)]
        for name in names:
            self.repos[name] = make_repo(self.fixtures, "load", name, self.args.files)
        if "big_replay" in self.args.scenarios:
            self.repos["big"] = make_repo(self.fixtures, "load", "big", self.args.big_files)
        print(f"fixtures: {len(names)} repositories x {self.args.files} files in {time.monotonic() - t:.1f}s", flush=True)

        self.mock_server = uvicorn.Server(uvicorn.Config(self.mock.app, host="127.0.0.1", port=self.mock_port,
                                                         log_level="warning"))
        self.mock_task = asyncio.create_task(self.mock_server.serve())
        self.log = open(os.path.join(self.tmp, "server.log"), "w")
        self.proc = subprocess.Popen([sys.executable, "-m", "loadtest.serve", str(self.port)], cwd=SERVER_DIR,
                                     env=self._env(), stdout=self.log, stderr=subprocess.STDOUT)
        async with httpx.AsyncClient(base_url=self.base) as c:
            for _ in range(300):
                with contextlib.suppress(httpx.HTTPError):
                    if (await c.get("/api/health")).status_code == 200:
                        return
                if self.proc.poll() is not None:
                    break
                await asyncio.sleep(0.1)
        raise RuntimeError(f"server did not start; see {self.log.name}")

    async def stop(self):
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.mock_task:
            self.mock_server.should_exit = True
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self.mock_task, 5)
        if self.log:
            self.log.close()
        if self.args.keep:
            print(f"kept {self.tmp}")
        else:
            shutil.rmtree(self.tmp, ignore_errors=True)

    async def server_stats(self, reset: bool = False) -> Dict[str, Any]:
        async with httpx.AsyncClient(base_url=self.base, timeout=60) as c:
            return (await c.get("/__loadtest/stats", params={"reset": reset})).json()

    # ------------------------------------------------------------------ scenarios
    async def warmup(self) -> str:
        user = self.user()
        rec = await user.analyze(self.repos["warm"])
        await user.close()
        if rec["outcome"] != "completed":
            raise RuntimeError(f"warm-up analysis failed: {rec}")
        print(f"warm-up analysis: {rec['seconds']}s", flush=True)
        return rec["session_id"]

    async def burst(self, warm_session: str) -> Dict[str, Any]:
        n = self.args.users
        await self.server_stats(reset=True)
        before = await self.server_stats()
        stop = asyncio.Event()
        explorers = [Interactive(self.user(), warm_session) for _ in range(self.args.explorers)]
        explore = asyncio.gather(*(e.run(stop) for e in explorers))
        await asyncio.sleep(1.0)   # a baseline of idle latency first
        users = [self.user() for _ in range(n)]
        records = await asyncio.gather(*(u.analyze(self.repos[f"repo{i}"]) for i, u in enumerate(users)))
        stop.set()
        await explore
        after = await self.server_stats()
        for u in users + [e.user for e in explorers]:
            await u.close()
        return self._analysis_report(records, before, after, explorers)

    async def same_repo(self) -> Dict[str, Any]:
        n = self.args.same
        await self.server_stats(reset=True)
        before = await self.server_stats()
        users = [self.user() for _ in range(n + 1)]
        repo = self.repos["shared"]

        async def late(u):
            await asyncio.sleep(1.0)
            return await u.analyze(repo)

        records = await asyncio.gather(*(u.analyze(repo) for u in users[:n]), late(users[n]))
        after = await self.server_stats()
        for u in users:
            await u.close()
        return self._analysis_report(records, before, after, [])

    async def llm_quota(self, warm_session: str) -> Dict[str, Any]:
        n = self.args.chatters
        self.mock.retry_after = 20
        calls_before = self.mock.calls
        users = [self.user() for _ in range(n)]
        question = {"question": "What does Handler1 do?", "session_id": warm_session}
        results = await asyncio.gather(*(u.timed("POST", "/api/chat", json=question) for u in users))
        # A second question from the same people while the quota is still used up.
        again = await asyncio.gather(*(u.timed("POST", "/api/chat", json=question) for u in users))
        self.mock.retry_after = None
        for u in users:
            await u.close()

        def detail(r):
            try:
                return r["resp"].json().get("detail")
            except Exception:
                return None

        return {
            "people": n,
            "chat_ms": _summary_ms([r["ms"] for r in results]),
            "statuses": sorted({r["status"] for r in results}),
            "retry_after_header": sorted({r["resp"].headers.get("retry-after") for r in results
                                          if hasattr(r["resp"], "headers")} - {None}),
            "message": detail(results[0]),
            "second_question_ms": _summary_ms([r["ms"] for r in again]),
            "second_question_statuses": sorted({r["status"] for r in again}),
            "upstream_llm_calls": self.mock.calls - calls_before,
        }

    async def big_replay(self, warm_session: str) -> Dict[str, Any]:
        repo = self.repos["big"]
        first_user = self.user()
        first = await first_user.analyze(repo)
        await first_user.close()
        async with httpx.AsyncClient(base_url=self.base, timeout=60) as c:
            await c.post("/__loadtest/forget", params={"repo": repo})
        await self.server_stats(reset=True)
        stop = asyncio.Event()
        explorers = [Interactive(self.user(), warm_session) for _ in range(self.args.explorers)]
        explore = asyncio.gather(*(e.run(stop) for e in explorers))
        await asyncio.sleep(1.0)
        user = self.user()
        replay = await user.analyze(repo)
        await asyncio.sleep(0.5)
        stop.set()
        await explore
        after = await self.server_stats()
        for u in [user] + [e.user for e in explorers]:
            await u.close()
        return {
            "files": self.args.big_files,
            "fresh": {"outcome": first["outcome"], "seconds": first["seconds"]},
            "replay": {"outcome": replay["outcome"], "seconds": replay["seconds"], "cached": replay.get("cached")},
            "loop_lag_ms": after["loop_lag_ms"],
            "explorer_latency_ms": {k: _summary_ms([v for e in explorers for v in e.latency[k]])
                                    for k in ("health", "status", "callgraph")},
        }

    def _analysis_report(self, records, before, after, explorers) -> Dict[str, Any]:
        outcomes: Dict[str, int] = {}
        for r in records:
            outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
        done = [r["seconds"] for r in records if r["outcome"] == "completed"]
        out = {
            "people": len(records),
            "outcomes": outcomes,
            "completed_seconds": {"p50": _pct(done, 0.5), "max": max(done) if done else None},
            "queued_people": sum(1 for r in records if r["queue_positions"]),
            "max_queue_position": max((max(r["queue_positions"]) for r in records if r["queue_positions"]), default=0),
            "messages": sorted({r["message"] for r in records if r["message"]}),
            "sse_delivery_ms": _summary_ms([d for r in records for d in r["deliver_ms"]]),
            "clones": after["clones"] - before["clones"],
            "embedded_chunks": after["embedded_chunks"] - before["embedded_chunks"],
            "cache_errors": after["cache_errors"] - before["cache_errors"],
            "loop_lag_ms": after["loop_lag_ms"],
            "peak_threads": after["peak_threads"],
            "peak_rss_mb": after["peak_rss_mb"],
        }
        if explorers:
            kinds = Interactive.PACE
            out["explorer_latency_ms"] = {k: _summary_ms([v for e in explorers for v in e.latency[k]]) for k in kinds}
            errors: Dict[str, Dict[str, int]] = {}
            for e in explorers:
                for k, errs in e.errors.items():
                    for status, count in errs.items():
                        errors.setdefault(k, {}).setdefault(status, 0)
                        errors[k][status] += count
            out["explorer_errors"] = errors
        return out

    async def run(self) -> Dict[str, Any]:
        try:
            await self.start()
            results: Dict[str, Any] = {"config": {k: v for k, v in vars(self.args).items() if k != "json"}}
            warm = await self.warmup()
            for name in self.args.scenarios:
                t = time.monotonic()
                if name == "burst":
                    results[name] = await self.burst(warm)
                elif name == "same_repo":
                    results[name] = await self.same_repo()
                elif name == "llm_quota":
                    results[name] = await self.llm_quota(warm)
                elif name == "big_replay":
                    results[name] = await self.big_replay(warm)
                print(f"{name}: {time.monotonic() - t:.1f}s", flush=True)
            return results
        finally:
            await self.stop()


# ---------------------------------------------------------------------------- report
def render(results: Dict[str, Any]) -> str:
    lines = []
    for name in ("burst", "same_repo"):
        r = results.get(name)
        if not r:
            continue
        lines.append(f"## {name} ({r['people']} people)")
        lines.append(f"- outcomes: {r['outcomes']}; completed in p50 {r['completed_seconds']['p50']}s / "
                     f"max {r['completed_seconds']['max']}s")
        lines.append(f"- queued: {r['queued_people']} people (max position {r['max_queue_position']})")
        for m in r["messages"]:
            lines.append(f"- message: {m}")
        lines.append(f"- clones: {r['clones']}, chunks embedded: {r['embedded_chunks']}, "
                     f"cache errors: {r['cache_errors']}")
        lag = r["loop_lag_ms"]
        lines.append(f"- event-loop lag: p50 {lag['p50']} ms, p99 {lag['p99']} ms, max {lag['max']} ms, "
                     f">100ms {lag['over_100ms']}x, >500ms {lag['over_500ms']}x")
        s = r["sse_delivery_ms"]
        lines.append(f"- live SSE delivery: p50 {s['p50']} ms, p95 {s['p95']} ms, max {s['max']} ms")
        lines.append(f"- peak threads: {r['peak_threads']}, peak RSS: {r['peak_rss_mb']} MB")
        if "explorer_latency_ms" in r:
            lines.append("- while analyses ran (ms, n / p50 / p95 / max):")
            for k, v in r["explorer_latency_ms"].items():
                errs = r["explorer_errors"].get(k)
                lines.append(f"  - {k}: {v['n']} / {v['p50']} / {v['p95']} / {v['max']}"
                             + (f"  errors {errs}" if errs else ""))
    r = results.get("llm_quota")
    if r:
        lines.append(f"## llm_quota ({r['people']} people chat while the shared Groq quota is used up)")
        c, c2 = r["chat_ms"], r["second_question_ms"]
        lines.append(f"- first question: statuses {r['statuses']}, p50 {c['p50']} ms, max {c['max']} ms")
        lines.append(f"- second question: statuses {r['second_question_statuses']}, p50 {c2['p50']} ms, max {c2['max']} ms")
        lines.append(f"- upstream Groq calls: {r['upstream_llm_calls']}; Retry-After: {r['retry_after_header']}")
        lines.append(f"- message: {r['message']}")
    r = results.get("big_replay")
    if r:
        lines.append(f"## big_replay ({r['files']} files, loaded from the on-disk cache)")
        lines.append(f"- fresh analysis: {r['fresh']['outcome']} in {r['fresh']['seconds']}s; "
                     f"replay: {r['replay']['outcome']} in {r['replay']['seconds']}s (cached: {r['replay']['cached']})")
        lag = r["loop_lag_ms"]
        lines.append(f"- event-loop lag meanwhile: p99 {lag['p99']} ms, max {lag['max']} ms, "
                     f">100ms {lag['over_100ms']}x, >500ms {lag['over_500ms']}x")
        for k, v in r["explorer_latency_ms"].items():
            lines.append(f"  - {k} (ms): n {v['n']}, p50 {v['p50']}, p95 {v['p95']}, max {v['max']}")
    return "\n".join(lines)


def main(argv=None) -> Dict[str, Any]:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--users", type=int, default=8, help="people starting different analyses at once (burst)")
    p.add_argument("--explorers", type=int, default=3, help="people using a finished analysis meanwhile")
    p.add_argument("--same", type=int, default=4, help="people starting the same repository at once")
    p.add_argument("--chatters", type=int, default=4, help="people chatting while the LLM quota is used up")
    p.add_argument("--files", type=int, default=300, help="source files per fixture repository")
    p.add_argument("--big-files", type=int, default=3000, help="source files of the big_replay repository")
    p.add_argument("--embed-ms", type=float, default=2.0, help="fake embedding cost per chunk")
    p.add_argument("--llm-latency", type=float, default=1.0, help="mock Groq answer time (seconds)")
    p.add_argument("--cpus", type=int, default=2, help="pin the server to this many CPUs (0 = all)")
    p.add_argument("--scenarios", nargs="+", default=["burst", "same_repo", "llm_quota", "big_replay"])
    p.add_argument("--env", action="append", default=[], help="extra server setting, e.g. MAX_CONCURRENT_ANALYSES=2")
    p.add_argument("--quick", action="store_true", help="small sizes (a smoke run)")
    p.add_argument("--keep", action="store_true", help="keep the temp dir (fixtures, server.log)")
    p.add_argument("--json", help="also write the results to this file")
    args = p.parse_args(argv)
    if args.quick:
        args.users, args.explorers, args.same, args.chatters = 5, 2, 3, 3
        args.files, args.big_files, args.embed_ms, args.llm_latency = 30, 300, 1.0, 0.2
    results = asyncio.run(Harness(args).run())
    print(render(results))
    if args.json:
        with open(args.json, "w") as f:
            json.dump(results, f, indent=2)
    return results


if __name__ == "__main__":
    main()
