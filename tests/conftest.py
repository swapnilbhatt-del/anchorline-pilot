import pytest


@pytest.fixture(autouse=True)
def _no_real_github_dispatch(monkeypatch):
    """Tests must never start the real mail-relay workflow."""
    monkeypatch.delenv("GITHUB_DISPATCH_TOKEN", raising=False)
