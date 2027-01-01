import asyncio
import re
import uuid
from typing import Optional
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from app.core import config
from app.core.cors import origin_allowed
from app.core.rate_limit import client_key, reserve as reserve_rate, too_many_message
from app.services.analysis_queue import BUSY_RETRY_SECONDS, analysis_queue, busy_message
from app.services.streaming_pipeline import StreamingPipeline, HEARTBEAT, format_sse
from app.services.session_store import sessions
from app.services.github_url import normalize_github_url

router = APIRouter()

HEARTBEAT_SECONDS = 15


def _rejected_stream(message: str, retry_after: Optional[int] = None) -> StreamingResponse:
    """
    EventSource can't read the body/status of a non-200 response (it just reports a
    generic error), so rejections are sent as a single fatal SSE `error` event.
    `retry_after` marks a rate-limit / busy rejection that is worth retrying later.
    """
    data = {"message": message, "fatal": True}
    headers = {"Cache-Control": "no-cache"}
    if retry_after is not None:
        data.update(rate_limited=True, retry_after=retry_after)
        headers["Retry-After"] = str(retry_after)
    event = format_sse("error", "Pipeline", 0, data)

    async def gen():
        yield event

    return StreamingResponse(gen(), media_type="text/event-stream", headers=headers)


PER_CLIENT_RETRY_SECONDS = 10
# How long a new request waits for the same client's previous stream to disconnect
# (the browser closes the old stream right before opening the new one).
_HANDOVER_WAIT_SECONDS = 2.0


async def _make_room_for(client: str) -> bool:
    """
    Enforce MAX_ANALYSES_PER_CLIENT. A client starting a new analysis has abandoned its
    previous ones once nobody watches them, so those make room: cancelled, or, when other
    people's sessions show that run, left running for them. Analyses still being watched
    (e.g. in another tab) are never cancelled, and the request is refused.
    """
    limit = config.MAX_ANALYSES_PER_CLIENT
    if limit <= 0:
        return True
    deadline = asyncio.get_running_loop().time() + _HANDOVER_WAIT_SECONDS
    while True:
        running = sessions.running_for_client(client)
        if len(running) < limit:
            return True
        unwatched = [p for p in running if not p.clients]
        if unwatched:
            for p in unwatched[:len(running) - limit + 1]:
                print(f"[{p.repo_id}] left: client {client} started a new analysis")
                p.leave()
            continue
        if asyncio.get_running_loop().time() >= deadline:
            return False
        await asyncio.sleep(0.1)


def _is_session_id(value: str) -> bool:
    try:
        return str(uuid.UUID(value)) == value
    except ValueError:
        return False


def _foreign(request: Request) -> bool:
    """
    EventSource requests and simple (form) POSTs skip the CORS preflight, so a foreign page
    could start analyses it can't even read; they are refused before any work is done.
    No-cors loads (<img>, <script>, iframes) carry no Origin, so fall back to Sec-Fetch-Site.
    """
    origin = request.headers.get("origin")
    if origin:
        return not origin_allowed(origin)
    return request.headers.get("sec-fetch-site") in ("cross-site", "same-site")


class _Refused(Exception):
    """A new analysis refused by a capacity or rate limit (worth retrying after `retry_after`)."""

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.message, self.retry_after = message, retry_after


async def _start_new(request: Request, repo: str, session_id: str,
                     github_token: Optional[str] = None,
                     reject_when_queue_full: bool = False) -> StreamingPipeline:
    """Start a new analysis, or raise _Refused."""
    # Per-client capacity comes before the rate limit; a late queue refusal refunds its hit.
    client = client_key(request)
    if not await _make_room_for(client):
        raise _Refused("You already have an analysis running. Wait for it to finish, "
                       "or close it, before starting another.", PER_CLIENT_RETRY_SECONDS)
    # Anonymous GETs must reach the pipeline: it can replay a cache hit or follow an in-flight
    # run without taking a slot. Token analyses always need a fresh run, so POST checks here.
    if reject_when_queue_full and analysis_queue.full():
        raise _Refused(busy_message(), BUSY_RETRY_SECONDS)
    retry_after, rate_stamp = reserve_rate("analyze", request)
    if retry_after is not None:
        raise _Refused(too_many_message("analyze", retry_after), retry_after)

    if github_token:
        pipeline = StreamingPipeline(repo, session_id, github_token=github_token)
    else:
        pipeline = StreamingPipeline(repo, session_id)
    pipeline.client_key = client
    pipeline.rate_stamp = rate_stamp
    sessions.add(session_id, pipeline)
    pipeline.start()
    print(f"Started new session: {session_id}" + (" (with a GitHub token)" if github_token else ""))
    return pipeline


# GitHub tokens (classic `ghp_…`, fine-grained `github_pat_…`, OAuth / app tokens, legacy hex)
# are base62 plus `_`; anything else (e.g. a newline that could inject a header) is refused.
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]{1,255}")
INVALID_TOKEN_MESSAGE = "That doesn't look like a GitHub access token. Paste the token exactly as GitHub shows it."
EXPIRED_MESSAGE = "This analysis has expired. Start it again with your GitHub access token."


@router.post("/analyze/start")
async def analyze_start(request: Request):
    """
    Start an analysis with the requester's GitHub token (private repositories). Body:
    `{"repo": <github url>, "github_token": <token>}`. The token travels in the body, never in a
    URL, is never echoed back, and only the new analysis gets it. Returns a fresh `session_id`,
    which the client then follows with GET /analyze/stream (a reconnect: no second analysis).
    The body is parsed by hand: FastAPI's validation errors would echo it, token included.
    """
    if _foreign(request):
        return JSONResponse({"detail": "Origin not allowed."}, status_code=403)
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"detail": "Send a JSON object with `repo` and `github_token`."}, status_code=400)
    repo, token = body.get("repo"), body.get("github_token")
    try:
        repo = normalize_github_url(repo if isinstance(repo, str) else "")
    except ValueError as e:
        return JSONResponse({"detail": str(e)}, status_code=400)
    token = token.strip() if isinstance(token, str) else ""
    if not _TOKEN_RE.fullmatch(token):
        return JSONResponse({"detail": INVALID_TOKEN_MESSAGE}, status_code=400)

    session_id = str(uuid.uuid4())   # chosen by the server: unguessable by construction
    try:
        pipeline = await _start_new(request, repo, session_id, github_token=token,
                                    reject_when_queue_full=True)
    except _Refused as r:
        return JSONResponse({"detail": r.message, "rate_limited": True, "retry_after": r.retry_after},
                            status_code=429, headers={"Retry-After": str(r.retry_after)})
    pipeline.expect_viewer()
    return JSONResponse({"session_id": session_id}, headers={"Cache-Control": "no-store"})


@router.get("/analyze/stream")
async def analyze_stream(request: Request, repo: str = "", session_id: str = None, reconnect: bool = False):
    if _foreign(request):
        return JSONResponse({"detail": "Origin not allowed."}, status_code=403)
    try:
        repo = normalize_github_url(repo)
    except ValueError as e:
        return _rejected_stream(str(e))
    if session_id and not _is_session_id(session_id):
        return _rejected_stream("Invalid session id.")

    pipeline = sessions.get(session_id)
    if pipeline and (pipeline.repo_url != repo or pipeline.cancelled):
        pipeline = None  # session id reused for a different repo, or its analysis was cancelled

    if pipeline:
        # Reconnects (EventSource retries automatically) never count against limits. This is
        # also how the client follows an analysis started by POST /analyze/start.
        print(f"Reconnecting to session: {pipeline.repo_id}")
    elif reconnect:
        # Sessions started with a token only reconnect: never restart them anonymously.
        return _rejected_stream(EXPIRED_MESSAGE)
    else:
        # Without a token: public repositories only (the pipeline never uses server credentials).
        try:
            pipeline = await _start_new(request, repo, session_id or str(uuid.uuid4()))
        except _Refused as r:
            return _rejected_stream(r.message, r.retry_after)

    # Snapshot + subscribe happen synchronously, so nothing is missed or duplicated.
    history, client_q = pipeline.subscribe()
    already_done = pipeline.is_done

    async def event_generator():
        try:
            for event in history:
                yield event
            if already_done:
                return
            while True:
                if await request.is_disconnected():
                    break
                try:
                    event, terminal = await asyncio.wait_for(client_q.get(), timeout=HEARTBEAT_SECONDS)
                except asyncio.TimeoutError:
                    yield HEARTBEAT
                    continue
                yield event
                if terminal:
                    break
        except asyncio.CancelledError:
            pass
        finally:
            pipeline.unsubscribe(client_q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.get("/analyze/{session_id}/status")
async def analyze_status(session_id: str):
    pipeline = sessions.get(session_id)
    if not pipeline:
        raise HTTPException(status_code=404, detail="Session not found or expired")
    return {
        "session_id": session_id,
        "repo_url": pipeline.repo_url,
        "done": pipeline.is_done,
        "progress": pipeline.progress,
        "files": len(pipeline.analyzer.files),
        "warnings": pipeline.warnings,
        "search_index": pipeline.vector_index.info(),
    }

