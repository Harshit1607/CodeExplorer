import pytest

from app.core import config
from app.services import analysis_cache, streaming_pipeline
from app.services.analysis_queue import analysis_queue
from app.services.llm import llm_cooldown


@pytest.fixture(autouse=True)
def _isolated_analysis_cache(tmp_path, monkeypatch):
    """Every test gets an empty analysis cache of its own, never the server's real one."""
    monkeypatch.setattr(config, "ANALYSIS_CACHE_DIR", str(tmp_path / "analysis-cache"))
    monkeypatch.setattr(analysis_cache, "_cache", None)


@pytest.fixture(autouse=True)
def _fresh_shared_state():
    """Analyses in line, runs in flight and the AI cooldown are process-wide: start each test clean."""
    analysis_queue.reset()
    streaming_pipeline._in_flight.clear()
    llm_cooldown.reset()
    yield
    analysis_queue.reset()
    streaming_pipeline._in_flight.clear()
    llm_cooldown.reset()
