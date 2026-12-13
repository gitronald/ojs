import pytest


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    """Skip the retry backoff so retried requests don't slow tests."""
    from ojs import retry

    monkeypatch.setattr(retry.time, "sleep", lambda _seconds: None)
