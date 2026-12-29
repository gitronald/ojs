"""Authenticated download of OJS dashboard report CSVs (website pipeline).

The Review and Articles reports are OJS report-plugin exports reached through the
editorial dashboard (Statistics > Tools), not the REST API. They authenticate by
a login *session cookie* -- the REST ``apiToken`` is rejected on the editorial web
app (see plan 000) -- so this module logs in with editorial-manager credentials to
establish a session on an ``httpx.Client``, then GETs the report URL on that
session and writes the CSV to disk.

httpx is the only dependency; both ``ojs reviews fetch`` and ``ojs articles fetch``
call :func:`download_report`. The report URL is supplied by config (it varies by
OJS install and version); the login routes are the standard OJS paths derived from
``OJS_BASE_URL``.
"""

import html as html_lib
import re
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, cast

import httpx

from ojs.errors import HttpError, OjsError
from ojs.fsutil import write_bytes_atomic
from ojs.retry import retry_transient
from ojs.website.session import load_session

__all__ = [
    "ReportAuthError",
    "download_report",
    "extract_csrf_token",
    "fetch_report",
    "has_session",
    "login",
    "resolve_report_url",
]

# Standard OJS login routes, joined onto OJS_BASE_URL. Only the report URL itself
# is configured explicitly, since that is the part that varies by install.
LOGIN_PATH = "login"
SIGN_IN_PATH = "login/signIn"

# UTF-8 BOM as a str codepoint. Some OJS CSV exports are Excel-friendly and lead
# with a BOM, which httpx leaves as U+FEFF in the decoded text; strip it before
# the CSV-vs-HTML sniff so a BOM never hides the leading '<' of a login page.
_BOM = chr(0xFEFF)


class ReportAuthError(OjsError, RuntimeError):
    """Login failed, or the session was not accepted for the report download.

    Also an :class:`~ojs.errors.OjsError`, so a caller (and the CLI) can handle
    every deliberate pipeline failure with one ``except`` clause. It stays a
    ``RuntimeError`` too, so existing handlers keep working.
    """


class _Response(Protocol):
    """The subset of ``httpx.Response`` the helpers here rely on."""

    @property
    def text(self) -> str: ...
    @property
    def content(self) -> bytes: ...
    def raise_for_status(self) -> object: ...


class _Client(Protocol):
    """A GET/POST-capable client, satisfied by ``httpx.Client`` and test fakes."""

    def get(self, url: str) -> _Response: ...
    def post(self, url: str, *, data: dict[str, str]) -> _Response: ...


def _join(base_url: str, path: str) -> str:
    """Join an OJS route path onto the base URL with exactly one separator."""
    return f"{base_url.rstrip('/')}/{path.lstrip('/')}"


def resolve_report_url(base_url: str, report_url: str) -> str:
    """Return an absolute report URL, joining a relative path onto ``base_url``.

    The configured report URL may be given either absolute (``https://.../...``)
    or as a path relative to ``OJS_BASE_URL``; both resolve to the same request.
    """
    if report_url.startswith(("http://", "https://")):
        return report_url
    return _join(base_url, report_url)


def extract_csrf_token(html: str) -> str | None:
    """Extract the login form's CSRF token from an OJS login page, if present.

    OJS renders the token as a hidden ``csrfToken`` input and also exposes it as a
    JavaScript ``csrfToken`` variable; either form is accepted. Returns ``None``
    when absent (instances that do not gate sign-in on a CSRF token) -- the token
    is only sent when found, so a missing one is harmless.
    """
    # Hidden input, either attribute order: name=...value=... or value=...name=...
    for pattern in (
        r'name=["\']csrfToken["\'][^>]*?\bvalue=["\']([^"\']+)["\']',
        r'\bvalue=["\']([^"\']+)["\'][^>]*?name=["\']csrfToken["\']',
        # JavaScript variable: csrfToken: '...' or csrfToken = "..."
        r'csrfToken["\']?\s*[:=]\s*["\']([^"\']+)["\']',
    ):
        match = re.search(pattern, html)
        if match:
            return match.group(1)
    return None


def _is_login_html(text: str) -> bool:
    """True when ``text`` is an OJS login form (a username *and* a password field).

    Used to tell a re-rendered login page (auth failure) from a real report body:
    a CSV export never contains form fields, so both markers together are a
    reliable signal that we got the sign-in page back instead of the report.
    """
    lowered = text.lower()
    has_username = 'name="username"' in lowered or "name='username'" in lowered
    has_password = 'type="password"' in lowered or "type='password'" in lowered
    return has_username and has_password


def _login_notice(html: str) -> str:
    """The reason OJS shows above a login form it sent back, or ``""``.

    The default theme marks it ``pkp_form_error``; Bootstrap themes use an
    ``alert``.
    """
    match = re.search(
        r'<(div|p|span)\b[^>]*class=["\'][^"\']*(?:pkp_form_error|alert)[^"\']*["\']'
        r"[^>]*>(.*?)</\1>",
        html,
        re.DOTALL | re.IGNORECASE,
    )
    if match is None:
        return ""
    text = html_lib.unescape(re.sub(r"<[^>]+>", " ", match.group(2)))
    return " ".join(text.split())[:200]


def _looks_like_html(text: str) -> bool:
    """True when the (BOM/whitespace-stripped) body begins as an HTML document."""
    return text.lstrip(_BOM).lstrip().startswith("<")


def has_session(client: _Client, base_url: str) -> bool:
    """Whether ``client`` is already signed in.

    OJS sends a signed-in user on from the login page to their dashboard, and
    shows anyone else the form.
    """
    page = client.get(_join(base_url, LOGIN_PATH))
    page.raise_for_status()
    return not _is_login_html(page.text)


def login(
    client: _Client,
    base_url: str,
    username: str,
    password: str,
    *,
    step: Callable[[str], None] | None = None,
) -> None:
    """Establish an authenticated OJS session on ``client``.

    A session saved by ``ojs login`` (:mod:`ojs.website.session`) is used when
    there is one for this site and OJS still accepts it. The password is not
    sent then.

    Otherwise this signs in with the login form: it GETs the login page to read
    its CSRF token, then POSTs the credentials to the sign-in route on the same
    client (whose cookie jar retains the session cookie across the redirect).
    Raises :class:`ReportAuthError` when OJS re-renders the sign-in form, which is
    how it signals bad credentials or a CAPTCHA that was not answered; the message
    carries the reason OJS gave.

    ``step``, when given, is called with each route's path before its request,
    so a caller can say which of the two failed.
    """
    session = load_session(base_url)
    if session is not None:
        # Every client that reaches here outside a test is an httpx.Client.
        session.apply(cast(httpx.Client, client))

    if step is not None:
        step(LOGIN_PATH)
    page = client.get(_join(base_url, LOGIN_PATH))
    page.raise_for_status()
    if session is not None and not _is_login_html(page.text):
        return

    form: dict[str, str] = {"username": username, "password": password, "source": ""}
    csrf = extract_csrf_token(page.text)
    if csrf:
        form["csrfToken"] = csrf

    if step is not None:
        step(SIGN_IN_PATH)
    response = client.post(_join(base_url, SIGN_IN_PATH), data=form)
    response.raise_for_status()

    # A successful sign-in redirects to the dashboard; a failure re-renders the
    # login form (HTTP 200) with an error notice -- detected by its form fields.
    if _is_login_html(response.text):
        notice = _login_notice(response.text)
        reason = f'OJS said "{notice}"' if notice else "OJS returned the sign-in form"
        ended = "The saved session has ended. " if session is not None else ""
        raise ReportAuthError(
            f"Login failed: {reason}. {ended}Check OJS_USERNAME and OJS_PASSWORD, "
            'or run "ojs login" to sign in through a browser if the site uses a '
            "CAPTCHA."
        )


def fetch_report(client: _Client, report_url: str) -> bytes:
    """GET a report CSV on an authenticated session and return its raw bytes.

    Raises :class:`ReportAuthError` when the response is HTML rather than CSV --
    almost always the login page served because the session was not established or
    has expired -- so an HTML blob never gets written into a ``.csv`` file.
    """
    response = client.get(report_url)
    response.raise_for_status()

    if _looks_like_html(response.text):
        if _is_login_html(response.text):
            raise ReportAuthError(
                f"Report download returned the login page, not CSV ({report_url}); "
                "the session was not established or has expired."
            )
        raise ReportAuthError(f"Report download returned HTML, not CSV ({report_url}).")
    return response.content


def download_report(
    *,
    base_url: str,
    username: str,
    password: str,
    report_url: str,
    dest: Path,
) -> Path:
    """Log in, download the report at ``report_url``, and write it to ``dest``.

    ``report_url`` must already be absolute (see :func:`resolve_report_url`). One
    ``httpx.Client`` serves an attempt, so the login session cookie carries into
    the report GET. Returns ``dest``.

    A transient failure of any of the three requests (the login page, the
    sign-in, the report) is retried under the API client's policy
    (:func:`ojs.retry.retry_transient`): a 429 or a 5xx, a timeout, or a refused
    connection, three attempts in all. Each attempt opens a new client and logs
    in again, so none runs on a session a failed request left half made. A
    :class:`ReportAuthError` is never retried: a wrong password comes back as
    the sign-in form, and is sent once.

    A failure that outlasts the retries, or any other error status, raises
    :class:`~ojs.errors.HttpError` so the CLI reports it without a traceback.
    Nothing is written to ``dest`` unless an attempt succeeds.
    """
    # The request under way, by its path alone, for the retry line. The form
    # and the credentials are never part of it.
    current = [LOGIN_PATH]
    report_path = httpx.URL(report_url).path.lstrip("/")

    def attempt() -> bytes:
        with httpx.Client(follow_redirects=True, timeout=60) as client:
            login(client, base_url, username, password, step=current.append)
            current.append(report_path)
            return fetch_report(client, report_url)

    try:
        content = retry_transient(attempt, label=lambda: current[-1])
    except httpx.HTTPStatusError as e:
        raise HttpError(
            str(e),
            status_code=e.response.status_code,
            reason=e.response.reason_phrase,
        ) from None
    except httpx.TransportError as e:
        raise HttpError(f"{e.__class__.__name__}: {e}") from None
    write_bytes_atomic(dest, content)
    return dest
