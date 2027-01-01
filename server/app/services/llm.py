"""Shared Groq client helpers."""
import math
import os
import re
import threading
import time
from typing import Any, Dict, Optional

from fastapi import HTTPException

from app.core import config

# Pause after a Groq rate limit that came without a retry time.
DEFAULT_COOLDOWN_SECONDS = 10
_RETRY_IN_RE = re.compile(r"try again in (?:(\d+)h)?(?:(\d+)m(?!s))?(?:([\d.]+)s)?", re.I)


class _Cooldown:
    """
    The Groq quota is shared by everyone using this server. Once Groq answers with a rate limit,
    nobody's request can succeed until the retry time it gave, so until then chat and the AI report
    are refused at once (without calling Groq) instead of each request waiting for its own 429.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._until = 0.0
        self.daily = False

    def trip(self, seconds: float, daily: bool = False) -> None:
        with self._lock:
            until = time.monotonic() + max(1.0, seconds)
            if until > self._until:
                self._until, self.daily = until, daily

    def remaining(self) -> int:
        """Whole seconds until Groq accepts requests again (0: go ahead)."""
        left = self._until - time.monotonic()
        return math.ceil(left) if left > 0 else 0

    def reset(self) -> None:
        with self._lock:
            self._until, self.daily = 0.0, False


llm_cooldown = _Cooldown()


def _wait_text(seconds: int) -> str:
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 2 * 3600:
        return f"about {round(seconds / 60)} min"
    return f"about {round(seconds / 3600)} h"


def shared_limit_error(retry_after: int, daily: bool = False) -> HTTPException:
    """429 for requests refused because the quota every user shares is used up."""
    if daily:
        message = (f"This server has used up its daily AI quota, which all its users share. The AI is "
                   f"available again in {_wait_text(retry_after)}.")
    else:
        message = (f"The AI service is at the usage limit all users of this server share. Please try "
                   f"again in {_wait_text(retry_after)}.")
    message += " Search and the analysis results keep working meanwhile."
    return HTTPException(429, message, headers={"Retry-After": str(retry_after)})


def check_llm_available() -> None:
    """Raise the shared-limit 429 while a Groq rate limit is known to be in force."""
    remaining = llm_cooldown.remaining()
    if remaining:
        raise shared_limit_error(remaining, llm_cooldown.daily)


def _retry_after(e: Exception, message: str) -> Optional[float]:
    """Groq's retry time: the retry-after header, else the "try again in 1m2.5s" in the message."""
    try:
        return float(e.response.headers.get("retry-after"))  # type: ignore[attr-defined]
    except Exception:
        pass
    m = _RETRY_IN_RE.search(message)
    if m and any(m.groups()):
        h, mins, secs = m.groups()
        return int(h or 0) * 3600 + int(mins or 0) * 60 + float(secs or 0)
    return None


def groq_api_key() -> str:
    key = os.getenv("GROQ_API_KEY") or ""
    return "" if key == "your_groq_api_key_here" else key


def client_kwargs() -> Dict[str, Any]:
    """Groq / AsyncGroq constructor arguments."""
    return {"api_key": groq_api_key(), "max_retries": max(0, config.GROQ_MAX_RETRIES)}


def completion_kwargs(max_tokens: int, temperature: float = 0.3) -> Dict[str, Any]:
    """Model-specific request parameters for chat.completions.create."""
    kwargs: Dict[str, Any] = {
        "model": config.GROQ_MODEL,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    model = config.GROQ_MODEL.lower()
    if config.GROQ_REASONING_EFFORT and "gpt-oss" in model:
        # Reasoning tokens count against the (small) free-tier TPM budget.
        kwargs["reasoning_effort"] = config.GROQ_REASONING_EFFORT
    return kwargs


def map_llm_error(e: Exception) -> HTTPException:
    """Turn a Groq error into a user-facing HTTPException. Unrecognized errors get a generic
    message; their details are only logged."""
    error_msg = str(e)
    low = error_msg.lower()
    print(f"LLM API error: {error_msg}")
    status = getattr(e, "status_code", None)

    if status == 413 or "request too large" in low or "reduce your message size" in low:
        return HTTPException(400, "The question context is too large for the AI's rate limit. Try a more specific question.")
    if status == 429 or "rate_limit" in low:
        # Upstream (Groq) quota is shared by every user of this server: pause everyone's AI
        # requests until Groq's retry time, and tell this user when to come back.
        retry_after = _retry_after(e, error_msg)
        seconds = math.ceil(retry_after) if retry_after and retry_after > 0 else DEFAULT_COOLDOWN_SECONDS
        daily = "per day" in low
        llm_cooldown.trip(seconds, daily)
        return shared_limit_error(seconds, daily)
    if status == 401 or "invalid_api_key" in low or "invalid api key" in low:
        return HTTPException(401, "AI service authentication failed. Please check the API key.")
    if "model_not_found" in low or "does not exist" in low:
        return HTTPException(503, f"AI model '{config.GROQ_MODEL}' is unavailable. Set GROQ_MODEL to a model your key can access.")
    if "context_length_exceeded" in low or "maximum context length" in low:
        return HTTPException(400, "The question context is too long. Try asking about specific files.")
    if status == 503 or "service unavailable" in low:
        return HTTPException(503, "AI service is temporarily unavailable. Please try again later.")
    return HTTPException(500, "The AI request failed. Please try again later.")
