import pytest


@pytest.fixture(autouse=True)
def _own_session_file(tmp_path_factory, monkeypatch):
    """Keep tests off the session file of whoever runs them."""
    path = tmp_path_factory.mktemp("session") / "session.json"
    monkeypatch.setenv("OJS_SESSION_PATH", str(path))


@pytest.fixture(autouse=True)
def _no_retry_sleep(monkeypatch):
    """Skip the retry backoff so retried requests don't slow tests."""
    from ojs import retry

    monkeypatch.setattr(retry.time, "sleep", lambda _seconds: None)
