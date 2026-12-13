"""Tests for the website report-fetch module and the `fetch` CLI commands."""

import httpx
import pytest

from ojs.website import reports
from ojs.website.reports import (
    ReportAuthError,
    extract_csrf_token,
    fetch_report,
    login,
    resolve_report_url,
)

# A realistic OJS login page: a hidden CSRF token plus username and password
# fields. `_is_login_html` keys off the two form fields; `extract_csrf_token`
# off the hidden input.
LOGIN_HTML = """<!DOCTYPE html>
<html><body>
<form method="post" action="https://ojs.example.org/index.php/j/login/signIn">
  <input type="hidden" name="csrfToken" value="TOK123">
  <input type="text" name="username" value="">
  <input type="password" name="password" value="">
  <button type="submit">Login</button>
</form>
</body></html>"""

# The post-login landing page (no login form) -- a successful sign-in.
DASHBOARD_HTML = "<!DOCTYPE html><html><body>Editorial dashboard</body></html>"

REPORT_CSV = "Submission ID,Round,Reviewer\n1,1,alice\n2,1,bob\n"


class _Resp:
    """Minimal stand-in for httpx.Response (text/content/raise_for_status)."""

    def __init__(
        self, text: str = "", *, content: bytes | None = None, status: int = 200
    ):
        self._text = text
        self._content = content if content is not None else text.encode()
        self._status = status

    @property
    def text(self) -> str:
        return self._text

    @property
    def content(self) -> bytes:
        return self._content

    def raise_for_status(self) -> object:
        if self._status >= 400:
            request = httpx.Request("GET", "http://x")
            response = httpx.Response(self._status, request=request)
            raise httpx.HTTPStatusError("err", request=request, response=response)
        return self


class _FlowClient:
    """Fakes the whole login+fetch flow on one client (as httpx would).

    Records the GET urls and POST payloads so tests can assert what was sent, and
    returns the login page for the `/login` GET, `post_resp` for the sign-in POST,
    and `report_resp` for the report GET -- exercising that a single client carries
    the session from login into the report download.
    """

    def __init__(self, *, login_html=LOGIN_HTML, post_resp=None, report_resp=None):
        self.login_html = login_html
        self.post_resp = post_resp if post_resp is not None else _Resp(DASHBOARD_HTML)
        self.report_resp = report_resp if report_resp is not None else _Resp(REPORT_CSV)
        self.gets: list[str] = []
        self.posts: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def get(self, url):
        self.gets.append(url)
        if url.endswith("/login"):
            return _Resp(self.login_html)
        return self.report_resp

    def post(self, url, *, data):
        self.posts.append({"url": url, "data": dict(data)})
        return self.post_resp


# --- resolve_report_url -------------------------------------------------------


def test_resolve_report_url_absolute_passthrough():
    url = "https://ojs.example.org/index.php/j/management/tools/report"
    assert resolve_report_url("https://ojs.example.org/index.php/j", url) == url


def test_resolve_report_url_joins_relative_path():
    assert (
        resolve_report_url("https://host/index.php/j/", "management/tools/report")
        == "https://host/index.php/j/management/tools/report"
    )


# --- extract_csrf_token -------------------------------------------------------


def test_extract_csrf_token_hidden_input():
    assert extract_csrf_token(LOGIN_HTML) == "TOK123"


def test_extract_csrf_token_value_before_name():
    html = '<input value="ABC" type="hidden" name="csrfToken">'
    assert extract_csrf_token(html) == "ABC"


def test_extract_csrf_token_js_variable():
    html = "<script>var x = {csrfToken: 'JS_TOKEN', other: 1};</script>"
    assert extract_csrf_token(html) == "JS_TOKEN"


def test_extract_csrf_token_absent_returns_none():
    assert extract_csrf_token("<html><body>no token here</body></html>") is None


# --- login --------------------------------------------------------------------


def test_login_posts_credentials_and_csrf():
    client = _FlowClient()
    login(client, "https://host/index.php/j", "editor", "s3cret")

    # GET the login page, then POST to the sign-in route on the same client.
    assert client.gets == ["https://host/index.php/j/login"]
    assert client.posts[0]["url"] == "https://host/index.php/j/login/signIn"
    sent = client.posts[0]["data"]
    assert sent["username"] == "editor"
    assert sent["password"] == "s3cret"
    # The CSRF token scraped from the login page is echoed back.
    assert sent["csrfToken"] == "TOK123"


def test_login_omits_csrf_when_absent():
    client = _FlowClient(login_html="<html><input name='username'></html>")
    login(client, "https://host/index.php/j", "editor", "pw")
    assert "csrfToken" not in client.posts[0]["data"]


def test_login_bad_credentials_raises():
    # OJS re-renders the login form (HTTP 200) on bad credentials.
    client = _FlowClient(post_resp=_Resp(LOGIN_HTML))
    with pytest.raises(ReportAuthError) as exc:
        login(client, "https://host/index.php/j", "editor", "wrong")
    assert "OJS_USERNAME" in str(exc.value)


# --- fetch_report -------------------------------------------------------------


class _SingleGet:
    """A client whose GET always returns one staged response."""

    def __init__(self, resp):
        self.resp = resp

    def get(self, url):
        return self.resp

    def post(self, url, *, data):  # pragma: no cover - not used here
        raise AssertionError("post not expected")


def test_fetch_report_returns_csv_bytes():
    content = fetch_report(_SingleGet(_Resp(REPORT_CSV)), "http://host/report")
    assert content == REPORT_CSV.encode()


def test_fetch_report_strips_bom_before_sniff():
    # A BOM-led CSV is still recognized as CSV (not mistaken for HTML).
    bom_csv = "﻿Submission ID,Round\n1,1\n"
    content = fetch_report(_SingleGet(_Resp(bom_csv)), "http://host/report")
    assert content == bom_csv.encode()


def test_fetch_report_login_page_raises():
    with pytest.raises(ReportAuthError) as exc:
        fetch_report(_SingleGet(_Resp(LOGIN_HTML)), "http://host/report")
    assert "login page" in str(exc.value)


def test_fetch_report_generic_html_raises():
    html = "<!DOCTYPE html><html><body>Server error</body></html>"
    with pytest.raises(ReportAuthError) as exc:
        fetch_report(_SingleGet(_Resp(html)), "http://host/report")
    assert "HTML" in str(exc.value)


# --- download_report ----------------------------------------------------------


def test_download_report_writes_csv_atomically(tmp_path, monkeypatch):
    client = _FlowClient()
    monkeypatch.setattr(reports.httpx, "Client", lambda **kwargs: client)

    dest = tmp_path / "reviews-20260101.csv"
    result = reports.download_report(
        base_url="https://host/index.php/j",
        username="editor",
        password="pw",
        report_url="https://host/index.php/j/report",
        dest=dest,
    )
    assert result == dest
    assert dest.read_text() == REPORT_CSV
    # The report GET happened after login on the same client.
    assert client.gets[-1] == "https://host/index.php/j/report"
    # Atomic write leaves no stray temp file behind.
    assert [p.name for p in tmp_path.iterdir()] == ["reviews-20260101.csv"]


def test_download_report_http_error_raises_ojs_error(tmp_path, monkeypatch):
    from ojs.errors import HttpError, OjsError

    client = _FlowClient(report_resp=_Resp(status=503))
    monkeypatch.setattr(reports.httpx, "Client", lambda **kwargs: client)

    dest = tmp_path / "reviews-20260101.csv"
    with pytest.raises(HttpError) as exc:
        reports.download_report(
            base_url="https://host/index.php/j",
            username="editor",
            password="pw",
            report_url="https://host/index.php/j/report",
            dest=dest,
        )
    # An OjsError, so the CLI prints "Error: ..." instead of a traceback.
    assert isinstance(exc.value, OjsError)
    assert exc.value.status_code == 503
    assert not dest.exists()


def test_download_report_transport_error_raises_ojs_error(tmp_path, monkeypatch):
    from ojs.errors import HttpError

    class _Unreachable:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def get(self, url):
            raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(reports.httpx, "Client", lambda **kwargs: _Unreachable())
    with pytest.raises(HttpError) as exc:
        reports.download_report(
            base_url="https://host/index.php/j",
            username="editor",
            password="pw",
            report_url="https://host/index.php/j/report",
            dest=tmp_path / "r.csv",
        )
    assert exc.value.status_code is None
    assert "ConnectError" in str(exc.value)


# --- download_report retries --------------------------------------------------

BASE = "https://host/index.php/j"
REPORT_URL = f"{BASE}/stats/reports/report?pluginName=x"


def _status_error(status, *, headers=None):
    request = httpx.Request("GET", "http://x")
    response = httpx.Response(status, request=request, headers=headers)
    return httpx.HTTPStatusError("err", request=request, response=response)


class _Attempts:
    """A client factory whose n-th client fails as the n-th script says.

    Each script maps a step (``login``, ``sign-in``, ``report``) to the
    exception or response that step gives on that client; a step left out
    succeeds. Stands in for ``httpx.Client``, so each call is one attempt on a
    new client, and ``clients`` records them in order.
    """

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.clients: list[_ScriptedFlow] = []

    def __call__(self, **kwargs):
        made = len(self.clients)
        script = self.scripts[made] if made < len(self.scripts) else {}
        client = _ScriptedFlow(script)
        self.clients.append(client)
        return client


class _ScriptedFlow:
    def __init__(self, script):
        self.script = script
        self.steps: list[str] = []
        self.posts: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def _answer(self, step, default):
        self.steps.append(step)
        outcome = self.script.get(step, default)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    def get(self, url):
        if url.endswith("/login"):
            return self._answer("login", _Resp(LOGIN_HTML))
        return self._answer("report", _Resp(REPORT_CSV))

    def post(self, url, *, data):
        self.posts.append({"url": url, "data": dict(data)})
        return self._answer("sign-in", _Resp(DASHBOARD_HTML))


@pytest.fixture
def sleeps(monkeypatch):
    """Record each retry wait in place of sleeping."""
    from ojs import retry

    waits: list[float] = []
    monkeypatch.setattr(retry.time, "sleep", waits.append)
    return waits


def _download(monkeypatch, tmp_path, *scripts):
    attempts = _Attempts(*scripts)
    monkeypatch.setattr(reports.httpx, "Client", attempts)
    dest = tmp_path / "reviews-20260101.csv"

    def run():
        return reports.download_report(
            base_url=BASE,
            username="editor",
            password="s3cret-pw",
            report_url=REPORT_URL,
            dest=dest,
        )

    return attempts, dest, run


def test_download_report_retries_a_502_on_the_login_page(
    tmp_path, monkeypatch, sleeps, caplog
):
    attempts, dest, run = _download(
        monkeypatch, tmp_path, {"login": _status_error(502)}
    )
    with caplog.at_level("INFO", logger="ojs"):
        run()

    assert dest.read_text() == REPORT_CSV
    assert [c.steps for c in attempts.clients] == [
        ["login"],
        ["login", "sign-in", "report"],
    ]
    assert sleeps == [2]
    assert "Retry 1/3 after HTTP 502 (login), waiting 2s..." in caplog.text


def test_download_report_logs_in_again_after_a_503_on_the_sign_in(
    tmp_path, monkeypatch, sleeps, caplog
):
    attempts, dest, run = _download(
        monkeypatch, tmp_path, {"sign-in": _status_error(503)}
    )
    with caplog.at_level("INFO", logger="ojs"):
        run()

    assert dest.read_text() == REPORT_CSV
    first, second = attempts.clients
    # The second attempt is a new client that starts again from the login page.
    assert first is not second
    assert first.steps == ["login", "sign-in"]
    assert second.steps == ["login", "sign-in", "report"]
    assert len(first.posts) == len(second.posts) == 1
    assert "Retry 1/3 after HTTP 503 (login/signIn)" in caplog.text
    # The retry line names the step by its path: no form, name, or password.
    for secret in ("editor", "s3cret-pw", "TOK123", "pluginName"):
        assert secret not in caplog.text


def test_download_report_retries_a_timeout_on_the_report(
    tmp_path, monkeypatch, sleeps, caplog
):
    attempts, dest, run = _download(
        monkeypatch, tmp_path, {"report": httpx.ReadTimeout("timed out")}
    )
    with caplog.at_level("INFO", logger="ojs"):
        run()

    assert dest.read_text() == REPORT_CSV
    assert len(attempts.clients) == 2
    assert sleeps == [2]
    assert (
        "Retry 1/3 after ReadTimeout (index.php/j/stats/reports/report)" in caplog.text
    )


def test_download_report_gives_up_after_three_failures(tmp_path, monkeypatch, sleeps):
    from ojs.errors import HttpError

    attempts, dest, run = _download(
        monkeypatch,
        tmp_path,
        {"login": _status_error(502)},
        {"report": httpx.ConnectError("refused")},
        {"report": _status_error(504)},
    )
    with pytest.raises(HttpError) as exc:
        run()

    assert exc.value.status_code == 504
    assert len(attempts.clients) == 3
    assert sleeps == [2, 4]
    assert not dest.exists()
    assert list(tmp_path.iterdir()) == []


def test_download_report_exhausted_timeouts_raise_http_error(
    tmp_path, monkeypatch, sleeps
):
    from ojs.errors import HttpError

    timeout = {"report": httpx.ReadTimeout("timed out")}
    attempts, dest, run = _download(monkeypatch, tmp_path, timeout, timeout, timeout)
    with pytest.raises(HttpError) as exc:
        run()

    assert exc.value.status_code is None
    assert "ReadTimeout" in str(exc.value)
    assert len(attempts.clients) == 3
    assert not dest.exists()


def test_download_report_never_retries_a_refused_sign_in(tmp_path, monkeypatch, sleeps):
    attempts, dest, run = _download(
        monkeypatch, tmp_path, {"sign-in": _Resp(LOGIN_HTML)}
    )
    with pytest.raises(ReportAuthError, match="sign-in form"):
        run()

    # The credentials were posted once.
    assert len(attempts.clients) == 1
    assert len(attempts.clients[0].posts) == 1
    assert sleeps == []
    assert not dest.exists()


def test_download_report_never_retries_html_for_the_report(
    tmp_path, monkeypatch, sleeps
):
    attempts, dest, run = _download(
        monkeypatch, tmp_path, {"report": _Resp(LOGIN_HTML)}
    )
    with pytest.raises(ReportAuthError, match="login page"):
        run()

    assert len(attempts.clients) == 1
    assert sleeps == []


def test_download_report_does_not_retry_a_404(tmp_path, monkeypatch, sleeps):
    from ojs.errors import HttpError

    attempts, dest, run = _download(
        monkeypatch, tmp_path, {"report": _status_error(404)}
    )
    with pytest.raises(HttpError) as exc:
        run()

    assert exc.value.status_code == 404
    assert len(attempts.clients) == 1
    assert sleeps == []
    assert not dest.exists()


@pytest.mark.parametrize(("header", "waited"), [("30", 30), ("900", 60), ("1", 2)])
def test_download_report_honors_retry_after_up_to_the_cap(
    tmp_path, monkeypatch, sleeps, header, waited
):
    attempts, dest, run = _download(
        monkeypatch,
        tmp_path,
        {"report": _status_error(429, headers={"Retry-After": header})},
    )
    run()

    assert dest.read_text() == REPORT_CSV
    assert sleeps == [waited]


# --- retry_transient ----------------------------------------------------------


def test_retry_transient_passes_other_exceptions_through(sleeps):
    from ojs.retry import retry_transient

    calls = []

    def attempt():
        calls.append(1)
        raise ValueError("not transient")

    with pytest.raises(ValueError, match="not transient"):
        retry_transient(attempt)
    assert len(calls) == 1
    assert sleeps == []


def test_retry_transient_labels_the_retry_line(sleeps, caplog):
    from ojs.retry import retry_transient

    outcomes = [httpx.ConnectError("refused"), _status_error(500), "done"]

    def attempt():
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with caplog.at_level("INFO", logger="ojs"):
        assert retry_transient(attempt, label="the step") == "done"
    assert "Retry 1/3 after ConnectError (the step), waiting 2s..." in caplog.text
    assert "Retry 2/3 after HTTP 500 (the step), waiting 4s..." in caplog.text
    assert sleeps == [2, 4]


def test_retry_constants_are_one_definition():
    from ojs import retry
    from ojs.api import client

    for name in ("MAX_RETRIES", "RETRY_DELAY", "RETRY_STATUSES", "MAX_RETRY_AFTER"):
        assert getattr(client, name) is getattr(retry, name)


# --- write_bytes_atomic -------------------------------------------------------


def test_write_bytes_atomic_failure_keeps_prior_file_and_cleans_up(
    tmp_path, monkeypatch
):
    from ojs import fsutil

    dest = tmp_path / "report.csv"
    dest.write_bytes(b"previous")

    def boom(fd):
        raise OSError("disk full")

    monkeypatch.setattr(fsutil.os, "fsync", boom)
    with pytest.raises(OSError, match="disk full"):
        fsutil.write_bytes_atomic(dest, b"new content")
    # The previous file survives intact and no temp file is left behind.
    assert dest.read_bytes() == b"previous"
    assert [p.name for p in tmp_path.iterdir()] == ["report.csv"]


# --- CLI: reviews fetch / articles fetch --------------------------------------


def _patch_website_env(tmp_path, monkeypatch, *, report_var, url):
    monkeypatch.setenv("OJS_BASE_URL", "https://host/index.php/j")
    monkeypatch.setenv("OJS_USERNAME", "editor")
    monkeypatch.setenv("OJS_PASSWORD", "pw")
    monkeypatch.setenv("OJS_DOWNLOADS_DIR", str(tmp_path))
    monkeypatch.setenv(report_var, url)


def test_reviews_fetch_writes_dated_csv_then_norm_consumes_it(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from ojs import cli

    _patch_website_env(
        tmp_path, monkeypatch, report_var="OJS_REVIEWS_REPORT_URL", url="report/reviews"
    )
    client = _FlowClient()
    monkeypatch.setattr(reports.httpx, "Client", lambda **kwargs: client)

    r = CliRunner().invoke(cli.app, ["reviews", "fetch"])
    assert r.exit_code == 0, r.output

    # A date-stamped reviews-*.csv landed in OJS_DOWNLOADS_DIR with the fetched body.
    matches = list(tmp_path.glob("reviews-*.csv"))
    assert len(matches) == 1
    assert matches[0].read_text() == REPORT_CSV
    # The relative report URL was resolved against OJS_BASE_URL.
    assert client.gets[-1] == "https://host/index.php/j/report/reviews"

    # The freshly fetched export feeds `reviews norm` unchanged.
    r2 = CliRunner().invoke(cli.app, ["reviews", "norm"])
    assert r2.exit_code == 0, r2.output
    assert (tmp_path / "reviews" / "reviews.csv").exists()


def test_articles_fetch_writes_dated_csv(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from ojs import cli

    _patch_website_env(
        tmp_path,
        monkeypatch,
        report_var="OJS_ARTICLES_REPORT_URL",
        url="https://host/index.php/j/report/articles",
    )
    client = _FlowClient(report_resp=_Resp("Submission ID,Title\n1,Paper\n"))
    monkeypatch.setattr(reports.httpx, "Client", lambda **kwargs: client)

    r = CliRunner().invoke(cli.app, ["articles", "fetch"])
    assert r.exit_code == 0, r.output
    assert len(list(tmp_path.glob("articles-*.csv"))) == 1


def test_reviews_fetch_missing_config_exits_nonzero(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from ojs import cli

    monkeypatch.setenv("OJS_BASE_URL", "https://host/index.php/j")
    monkeypatch.setenv("OJS_USERNAME", "editor")
    monkeypatch.setenv("OJS_DOWNLOADS_DIR", str(tmp_path))
    monkeypatch.delenv("OJS_PASSWORD", raising=False)
    monkeypatch.delenv("OJS_REVIEWS_REPORT_URL", raising=False)

    r = CliRunner().invoke(cli.app, ["reviews", "fetch"])
    assert r.exit_code == 1
    # The error names exactly what is missing.
    assert "OJS_PASSWORD" in r.output
    assert "OJS_REVIEWS_REPORT_URL" in r.output


def test_reviews_fetch_surfaces_auth_error(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    from ojs import cli

    _patch_website_env(
        tmp_path, monkeypatch, report_var="OJS_REVIEWS_REPORT_URL", url="report/reviews"
    )
    # Bad credentials: the sign-in POST returns the login form again.
    client = _FlowClient(post_resp=_Resp(LOGIN_HTML))
    monkeypatch.setattr(reports.httpx, "Client", lambda **kwargs: client)

    r = CliRunner().invoke(cli.app, ["reviews", "fetch"])
    assert r.exit_code == 1
    assert "Login failed" in r.output
    # No file was written on failure.
    assert list(tmp_path.glob("reviews-*.csv")) == []
