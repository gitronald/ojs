"""A website session opened by a person in a browser, saved for later requests.

Some OJS sites put a CAPTCHA on the login form, which the scripted sign-in in
:mod:`ojs.website.reports` cannot answer. :func:`browser_login` opens a browser
window on the login page with the configured username and password filled in,
and leaves the rest (any CAPTCHA, and pressing Login) to the person. Once they
are signed in it saves the site's cookies, and :func:`ojs.website.reports.login`
uses them until OJS ends the session.

The User-Agent is saved with the cookies because OJS ties a session to the one
it was opened with, and ends the session when a request sends another.

The file is a credential: whoever holds it is signed in as that account. It is
written readable by its owner only, holds the OJS site's cookies and no others,
and never holds the password.
"""

import json
import logging
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from http.cookiejar import Cookie
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx

from ojs.errors import ConfigError, OjsError
from ojs.fsutil import write_bytes_atomic

if TYPE_CHECKING:
    from playwright.sync_api import Browser, Page, Playwright

__all__ = [
    "DEFAULT_SESSION_PATH",
    "LoginWindowError",
    "SavedSession",
    "browser_login",
    "load_session",
    "save_session",
    "session_path",
]

logger = logging.getLogger(__name__)

DEFAULT_SESSION_PATH = "~/.config/ojs/session.json"

# Milliseconds between looks at the window.
_POLL_MS = 500


class LoginWindowError(OjsError):
    """The login window closed, or timed out, before anyone signed in."""


@dataclass(frozen=True)
class SavedSession:
    """The cookies and User-Agent of a signed-in browser, for one OJS site."""

    base_url: str
    user_agent: str
    # Playwright's cookie dicts: name, value, domain, path, expires, secure.
    cookies: list[dict[str, Any]]
    saved_at: str

    def apply(self, client: httpx.Client) -> None:
        """Make ``client`` send this session's cookies and User-Agent."""
        client.headers["User-Agent"] = self.user_agent
        for cookie in self.cookies:
            client.cookies.jar.set_cookie(_cookie(cookie))


def _cookie(data: dict[str, Any]) -> Cookie:
    """A cookie jar entry that keeps the browser's domain, path, and secure flag.

    ``httpx.Cookies.set`` drops ``secure``, which would let the session cookie go
    out over plain http.
    """
    domain = str(data["domain"])
    expires = float(data.get("expires", -1))
    return Cookie(
        version=0,
        name=str(data["name"]),
        value=str(data["value"]),
        port=None,
        port_specified=False,
        domain=domain,
        domain_specified=domain.startswith("."),
        domain_initial_dot=domain.startswith("."),
        path=str(data.get("path", "/")),
        path_specified=True,
        secure=bool(data.get("secure", False)),
        # Playwright gives -1 for a cookie that lasts as long as the browser.
        expires=int(expires) if expires > 0 else None,
        discard=expires <= 0,
        comment=None,
        comment_url=None,
        rest={},
    )


def session_path() -> Path:
    """Where the session is saved: ``$OJS_SESSION_PATH``, else the default."""
    return Path(os.environ.get("OJS_SESSION_PATH") or DEFAULT_SESSION_PATH).expanduser()


def _site(base_url: str) -> tuple[str, str]:
    parts = urlsplit(base_url)
    return parts.scheme, parts.netloc.lower()


def save_session(session: SavedSession) -> Path:
    """Write the session file, readable by its owner only, and return its path."""
    path = session_path()
    data = {
        "base_url": session.base_url,
        "user_agent": session.user_agent,
        "cookies": session.cookies,
        "saved_at": session.saved_at,
    }
    write_bytes_atomic(path, json.dumps(data, indent=2).encode(), mode=0o600)
    return path


def load_session(base_url: str) -> SavedSession | None:
    """The saved session for ``base_url``'s site, or ``None`` without one.

    A session saved for another scheme or host is never used, so its cookies
    are not sent there. An unreadable file is reported and passed over: the
    caller then signs in with the form, as it would with no file.
    """
    path = session_path()
    try:
        data = json.loads(path.read_text())
        session = SavedSession(
            base_url=str(data["base_url"]),
            user_agent=str(data["user_agent"]),
            cookies=[dict(cookie) for cookie in data["cookies"]],
            saved_at=str(data["saved_at"]),
        )
        for cookie in session.cookies:
            _cookie(cookie)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError) as e:
        logger.warning(
            f"WARNING: could not read the saved session at {path} "
            f'({type(e).__name__}); run "ojs login" to replace it.'
        )
        return None
    return session if _site(session.base_url) == _site(base_url) else None


def _is_signed_in(session: SavedSession) -> bool:
    """Whether OJS accepts the session outside the browser.

    Asked with ``httpx``, as every later request is, so a session is saved only
    once it is known to work there.
    """
    from ojs.website.reports import has_session

    with httpx.Client(follow_redirects=True, timeout=60) as client:
        session.apply(client)
        try:
            return has_session(client, session.base_url)
        except httpx.HTTPError as e:
            logger.warning(f"WARNING: could not check the session: {type(e).__name__}")
            return False


def _launch(playwright: "Playwright") -> "Browser":
    """Open a visible window in the installed Chrome, else Playwright's Chromium."""
    from playwright.sync_api import Error

    try:
        return playwright.chromium.launch(channel="chrome", headless=False)
    except Error:
        pass
    try:
        return playwright.chromium.launch(headless=False)
    except Error as e:
        raise ConfigError(
            "could not open a browser window: this needs a display, and Chrome or "
            '"playwright install chromium".'
        ) from e


def _fill(page: "Page", username: str, password: str) -> None:
    """Fill in the visible login form, and leave submitting it to the person."""
    form = page.locator("form:visible").filter(
        has=page.locator("input[name=password]:visible")
    )
    if not form.count():
        return
    if username:
        form.first.locator("input[name=username]").fill(username)
    if password:
        form.first.locator("input[name=password]").fill(password)
    # Without "Keep me logged in" OJS ends the session after a day's idleness.
    remember = form.first.locator("input[name=remember]")
    if remember.count():
        remember.first.check()


def _wait_for_sign_in(page: "Page", base_url: str, timeout: float) -> SavedSession:
    """Watch the window until its session is signed in, and return the session."""
    user_agent = str(page.evaluate("navigator.userAgent"))
    login_url = f"{base_url}/login"
    checked = ""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        page.wait_for_timeout(_POLL_MS)
        url = page.url
        # Still on the form (or its error page), or a page already looked at.
        if url == checked or url.startswith(login_url) or _site(url) != _site(base_url):
            continue
        checked = url
        session = SavedSession(
            base_url=base_url,
            user_agent=user_agent,
            cookies=[dict(c) for c in page.context.cookies(base_url)],
            saved_at=datetime.now(UTC).isoformat(timespec="seconds"),
        )
        if _is_signed_in(session):
            return session
    raise LoginWindowError(
        f"no sign-in after {timeout:.0f} seconds; nothing was saved."
    )


def browser_login(
    *,
    base_url: str | None = None,
    username: str | None = None,
    password: str | None = None,
    timeout: float = 300,
) -> Path:
    """Open a window for a person to sign in, save the session, return its path.

    ``None`` arguments are read from the environment. The username and password
    are optional: whichever is missing is left for the person to type.

    Raises:
        ConfigError: no base URL, no Playwright, or no browser window.
        LoginWindowError: the window closed or timed out before a sign-in.
    """
    base_url = (base_url or os.environ.get("OJS_BASE_URL") or "").rstrip("/")
    username = username or os.environ.get("OJS_USERNAME") or ""
    password = password or os.environ.get("OJS_PASSWORD") or ""
    if not base_url:
        raise ConfigError("OJS_BASE_URL must be set to sign in.")
    try:
        from playwright.sync_api import Error, sync_playwright
    except ImportError as e:
        raise ConfigError(
            'signing in through a browser needs Playwright: install "ojs[browser]".'
        ) from e

    with sync_playwright() as playwright:
        browser = _launch(playwright)
        page = browser.new_page()
        try:
            page.goto(f"{base_url}/login")
            _fill(page, username, password)
            logger.info(
                "A browser window is open on the OJS login page. Complete any "
                f"check it shows and press Login (waiting {timeout:.0f} seconds)."
            )
            session = _wait_for_sign_in(page, base_url, timeout)
        except Error as e:
            if browser.is_connected() and not page.is_closed():
                raise LoginWindowError(f"the login page failed: {e.message}") from e
            raise LoginWindowError(
                "the window was closed before a sign-in; nothing was saved."
            ) from e
        finally:
            browser.close()
    return save_session(session)
