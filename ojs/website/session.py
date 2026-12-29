"""A website session opened by a person in a browser, saved for later requests.

Some OJS sites put a CAPTCHA on the login form, which the scripted sign-in in
:mod:`ojs.website.reports` cannot answer. :func:`browser_login` opens an ordinary
Chrome window on the login page, with a profile of its own, and the person signs
in and closes it. Nothing drives that window: a check that scores the browser
(reCAPTCHA v3) refuses one under automation, and it is the person it should be
judging. Once the window is closed the site's cookies are read from the profile
and saved, and :func:`ojs.website.reports.login` uses them until OJS ends the
session.

The User-Agent is saved with the cookies because OJS ties a session to the one
it was opened with, and ends the session when a request sends another.

The file is a credential: whoever holds it is signed in as that account. It is
written readable by its owner only, holds the OJS site's cookies and no others,
and never holds the password. The Chrome profile beside it holds the same session.
"""

import importlib.util
import json
import logging
import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import UTC, datetime
from http.cookiejar import Cookie
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from ojs.errors import ConfigError, OjsError
from ojs.fsutil import write_bytes_atomic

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

# Where Chrome or Chromium is looked for: commands on PATH, then macOS apps.
_BROWSERS = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


class LoginWindowError(OjsError):
    """The login window closed, or timed out, with nobody signed in."""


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


def _find_browser() -> str:
    """The installed Chrome or Chromium."""
    for name in _BROWSERS:
        found = shutil.which(name)
        if found:
            return found
    raise ConfigError("signing in through a browser needs Chrome or Chromium.")


def _profile_dir() -> Path:
    """The login window's Chrome profile, beside the session file."""
    return session_path().with_name("chrome-profile")


def _open_window(browser: str, profile: Path, url: str, timeout: float) -> None:
    """Open ``url`` in a plain browser window and wait for it to be closed.

    A window still open after ``timeout`` seconds is closed.
    """
    process = subprocess.Popen(
        [
            browser,
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            # What Playwright reads the profile with; a desktop keyring would
            # leave the cookies unreadable to it.
            "--password-store=basic",
            url,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        logger.info("Time is up; closing the window.")
    finally:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=30)


def _read_profile(browser: str, profile: Path, base_url: str) -> SavedSession:
    """The site's cookies in a closed window's profile, and its User-Agent."""
    from playwright.sync_api import Error, sync_playwright

    try:
        with sync_playwright() as playwright:
            context = playwright.chromium.launch_persistent_context(
                profile, executable_path=browser, headless=True
            )
            try:
                cookies = [dict(c) for c in context.cookies(base_url)]
                agent = str(context.new_page().evaluate("navigator.userAgent"))
            finally:
                context.close()
    except Error as e:
        raise LoginWindowError(
            f"could not read the login window's profile: {e.message}"
        ) from e
    return SavedSession(
        base_url=base_url,
        # The same browser names itself differently with no window.
        user_agent=agent.replace("HeadlessChrome", "Chrome"),
        cookies=cookies,
        saved_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


def browser_login(*, base_url: str | None = None, timeout: float = 300) -> Path:
    """Open a window for a person to sign in, save the session, return its path.

    ``base_url`` is read from ``OJS_BASE_URL`` when it is not given.

    Raises:
        ConfigError: no base URL, no Playwright, or no Chrome.
        LoginWindowError: the window closed or timed out without a sign-in.
    """
    base_url = (base_url or os.environ.get("OJS_BASE_URL") or "").rstrip("/")
    if not base_url:
        raise ConfigError("OJS_BASE_URL must be set to sign in.")
    if importlib.util.find_spec("playwright") is None:
        raise ConfigError(
            'signing in through a browser needs Playwright: install "ojs[browser]".'
        )
    browser = _find_browser()
    profile = _profile_dir()
    profile.mkdir(mode=0o700, parents=True, exist_ok=True)

    logger.info(
        'A browser window is open on the OJS login page. Sign in with "Keep me '
        f'logged in" ticked, then close the window (waiting {timeout:.0f} seconds).'
    )
    _open_window(browser, profile, f"{base_url}/login", timeout)
    session = _read_profile(browser, profile, base_url)
    if not _is_signed_in(session):
        raise LoginWindowError(
            "the window closed without a lasting sign-in; nothing was saved. "
            'Tick "Keep me logged in" when signing in.'
        )
    return save_session(session)
