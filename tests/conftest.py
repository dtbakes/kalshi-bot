import pytest

from kalshi_bot import injuries


@pytest.fixture(autouse=True)
def _no_espn(monkeypatch):
    """Tests never call ESPN: the injury report is empty unless a test fakes one."""
    monkeypatch.setattr(injuries, "fetch", lambda league_key, **kw: {})
