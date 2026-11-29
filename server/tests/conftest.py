import pytest

from app.core import config
from app.services import analysis_cache


@pytest.fixture(autouse=True)
def _isolated_analysis_cache(tmp_path, monkeypatch):
    """Every test gets an empty analysis cache of its own, never the server's real one."""
    monkeypatch.setattr(config, "ANALYSIS_CACHE_DIR", str(tmp_path / "analysis-cache"))
    monkeypatch.setattr(analysis_cache, "_cache", None)
