"""Tests for the saved website session and the `ojs login` command."""

import json
import stat
import time

import httpx
import pytest

from ojs.errors import ConfigError
from ojs.website import reports, session
from ojs.website.session import SavedSession, load_session, save_session, session_path

BASE = "https://ojs.example.org/index.php/j"
AGENT = "Browser/1.0"
LOGIN_HTML = (
    '<form><input name="csrfToken" value="T"><input name="username">'
    '<input type="password" name="password"></form>'
)
CAPTCHA_HTML = (
    '<div class="alert alert-danger" role="alert">You must complete the\n'
    " <b>validation</b> check.</div>" + LOGIN_HTML
)


def _saved(base_url: str = BASE, value: str = "good") -> SavedSession:
    cookie = {
        "name": "OJSSID",
        "value": value,
        "domain": ".ojs.example.org",
        "path": "/",
        "expires": -1,
        "secure": True,
    }
    return SavedSession(base_url, AGENT, [cookie], "2026-01-01T00:00:00+00:00")


def _site(requests: list[httpx.Request]) -> httpx.MockTransport:
    """An OJS that knows one session, tied to the User-Agent that opened it, and
    refuses every scripted sign-in for want of a CAPTCHA."""

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        known = (
            "OJSSID=good" in request.headers.get("cookie", "")
            and request.headers["user-agent"] == AGENT
        )
        if request.url.path.endswith("/login"):
            if known:
                return httpx.Response(302, headers={"location": f"{BASE}/submissions"})
            return httpx.Response(200, text=LOGIN_HTML)
        if request.url.path.endswith("/signIn"):
            return httpx.Response(200, text=CAPTCHA_HTML)
        return httpx.Response(200, text="<html>Dashboard</html>")

    return httpx.MockTransport(handle)


def _client(requests: list[httpx.Request]) -> httpx.Client:
    return httpx.Client(transport=_site(requests), follow_redirects=True)


def test_saved_session_round_trips_owner_only():
    path = save_session(_saved())
    assert path == session_path()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert load_session(BASE) == _saved()


def test_load_session_without_a_file():
    assert load_session(BASE) is None


@pytest.mark.parametrize(
    "other",
    ["https://www.ojs.example.org/index.php/j", "http://ojs.example.org/index.php/j"],
)
def test_load_session_ignores_another_site(other):
    save_session(_saved())
    assert load_session(other) is None


@pytest.mark.parametrize("text", ["not json", "[]", '{"base_url": "x"}'])
def test_load_session_passes_over_an_unreadable_file(text, caplog):
    session_path().write_text(text)
    assert load_session(BASE) is None
    assert "ojs login" in caplog.text


def test_session_cookie_is_not_sent_over_plain_http():
    requests: list[httpx.Request] = []
    with _client(requests) as client:
        _saved().apply(client)
        client.get("http://ojs.example.org/index.php/j/about")
    assert "cookie" not in requests[0].headers


def test_login_uses_the_saved_session_and_sends_no_password():
    save_session(_saved())
    requests: list[httpx.Request] = []
    with _client(requests) as client:
        reports.login(client, BASE, "editor", "pw")
    assert {r.method for r in requests} == {"GET"}
    assert all(r.headers["user-agent"] == AGENT for r in requests)


def test_login_with_an_ended_session_says_so_and_why():
    save_session(_saved(value="stale"))
    requests: list[httpx.Request] = []
    with (
        _client(requests) as client,
        pytest.raises(reports.ReportAuthError) as caught,
    ):
        reports.login(client, BASE, "editor", "pw")
    message = str(caught.value)
    assert "You must complete the validation check." in message
    assert "saved session has ended" in message
    assert "ojs login" in message
    assert requests[-1].method == "POST"


def test_login_refused_without_a_saved_session_does_not_mention_one():
    with _client([]) as client, pytest.raises(reports.ReportAuthError) as caught:
        reports.login(client, BASE, "editor", "pw")
    assert "saved session" not in str(caught.value)


def _window(monkeypatch, *, value: str = "good") -> list[str]:
    """Stand in for the window and its profile; returns the addresses opened."""
    opened: list[str] = []
    monkeypatch.setattr(session, "_find_browser", lambda: "chrome")
    monkeypatch.setattr(
        session, "_open_window", lambda _b, _p, url, _t: opened.append(url)
    )
    monkeypatch.setattr(session, "_read_profile", lambda *_: _saved(value=value))
    monkeypatch.setattr(
        session, "_is_signed_in", lambda s: s.cookies[0]["value"] == "good"
    )
    return opened


def test_browser_login_saves_a_working_session(monkeypatch):
    opened = _window(monkeypatch)
    assert session.browser_login(base_url=BASE + "/") == session_path()
    assert opened == [f"{BASE}/login"]
    assert load_session(BASE) == _saved()
    profile = session_path().with_name("chrome-profile")
    assert stat.S_IMODE(profile.stat().st_mode) == 0o700


def test_browser_login_without_a_sign_in_keeps_the_earlier_session(monkeypatch):
    save_session(_saved())
    _window(monkeypatch, value="stale")
    with pytest.raises(session.LoginWindowError, match="Keep me logged in"):
        session.browser_login(base_url=BASE)
    assert load_session(BASE) == _saved()


def test_browser_login_needs_a_browser(monkeypatch):
    monkeypatch.setattr(session.shutil, "which", lambda _name: None)
    with pytest.raises(ConfigError, match="Chrome"):
        session.browser_login(base_url=BASE)


def test_open_window_closes_a_window_left_open(tmp_path):
    script = tmp_path / "browser"
    script.write_text("#!/bin/sh\nexec sleep 60\n")
    script.chmod(0o755)
    start = time.monotonic()
    session._open_window(str(script), tmp_path, BASE, 0.2)
    assert time.monotonic() - start < 10


def test_is_signed_in_asks_with_the_session(monkeypatch):
    real = httpx.Client
    monkeypatch.setattr(
        session.httpx, "Client", lambda **kw: real(transport=_site([]), **kw)
    )
    assert session._is_signed_in(_saved())
    assert not session._is_signed_in(_saved(value="stale"))


def test_browser_login_needs_a_base_url(monkeypatch):
    monkeypatch.delenv("OJS_BASE_URL", raising=False)
    with pytest.raises(ConfigError, match="OJS_BASE_URL"):
        session.browser_login()


def test_login_command(monkeypatch, tmp_path):
    from typer.testing import CliRunner

    from ojs import cli

    monkeypatch.setattr(session, "browser_login", lambda *, timeout: tmp_path / "s")
    r = CliRunner().invoke(cli.app, ["login", "--timeout", "5"])
    assert r.exit_code == 0 and "Signed in" in r.output

    def closed(*, timeout: int) -> None:
        raise session.LoginWindowError("the window was closed")

    monkeypatch.setattr(session, "browser_login", closed)
    r = CliRunner().invoke(cli.app, ["login"])
    assert r.exit_code == 1 and "Error: the window was closed" in r.output


def test_session_file_holds_no_password():
    save_session(_saved())
    assert set(json.loads(session_path().read_text())) == {
        "base_url",
        "user_agent",
        "cookies",
        "saved_at",
    }
