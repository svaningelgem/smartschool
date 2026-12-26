from __future__ import annotations

import contextlib
import json
from dataclasses import dataclass, field
from functools import cached_property
from http.cookiejar import LoadError, LWPCookieJar
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlencode, urljoin, urlparse

import yaml
from logprise import logger
from requests import Session

from ._common import bs4_html, fill_form, parse_smsc_vars
from ._dev_tracing import DevTracingMixin
from ._exceptions import SmartSchoolAuthenticationError, SmartSchoolDownloadError, SmartSchoolJsonError

if TYPE_CHECKING:
    from requests import Response

    from ._credentials import Credentials

try:
    import pyotp  # ty: ignore[import-not-found]  # optional `mfa` extra
except ImportError:
    pyotp = None

__all__ = ["Smartschool"]


@dataclass
class Smartschool(Session, DevTracingMixin):
    creds: Credentials | None = None
    _login_attempts: int = field(init=False, default=0)
    _max_login_attempts: int = field(init=False, default=3)
    _authenticated_user: dict | None = field(init=False, default=None)

    dev_tracing: bool = False

    def __post_init__(self):
        super().__init__()

        if self.creds:
            self.creds.validate()

        self._initialize_session()

        if self._authenticated_user_file and self._authenticated_user_file.exists():
            self._authenticated_user = yaml.safe_load(self._authenticated_user_file.read_text(encoding="utf8"))

    @property
    def authenticated_user(self) -> dict:
        if self._authenticated_user is None:
            # Every page carries the user; fetching the homepage also logs in when needed.
            response = self.get("/")
            if response.status_code != 200:
                raise SmartSchoolDownloadError("Failed to retrieve the homepage", response)
            self._parse_login_information(response)
        if self._authenticated_user is None:
            raise ValueError("Could not retrieve authenticated user information")

        return self._authenticated_user

    @authenticated_user.setter
    def authenticated_user(self, new_user: dict | None) -> None:
        self._authenticated_user = new_user
        if not self._authenticated_user_file:
            return

        if new_user:
            with self._authenticated_user_file.open(mode="w", encoding="utf8") as fp:
                yaml.dump(new_user, fp)
        else:
            self._authenticated_user_file.unlink(missing_ok=True)

    def ensure_authenticated(self) -> None:
        """
        Log in up front when this session has not seen its user yet.

        A session that dies later is logged in again by :meth:`request`, which treats a
        bare 401 like a redirect to ``/login``.
        """
        _ = self.authenticated_user

    @property
    def _authenticated_user_file(self) -> Path | None:
        if self.creds:
            return self.cache_path / "authenticated_user.yml"
        return None

    def _handle_auth_redirect(self, response: Response) -> Response:
        """
        Run the login/verification/2fa chain when the response is an auth page or a bare 401.

        The XML dispatchers answer a dead session with a 401 instead of redirecting (an empty
        200 when #165 was written), so that case fetches the login page itself. Any other
        response is returned unchanged, so callers can invoke this without gating themselves.
        """
        if not self._is_auth_url(response.url) and response.status_code != 401:
            return response

        if self._login_attempts >= self._max_login_attempts:
            raise SmartSchoolAuthenticationError(f"Max login attempts ({self._max_login_attempts}) reached")

        logger.debug("Auth redirect detected: {}", response.url)
        self._login_attempts += 1

        if not self._is_auth_url(response.url):  # a bare 401: fetch the login page ourselves
            response = self._make_traced_request(super().request, "GET", self.create_url("/login"))
        if response.url.endswith("/login"):
            response = self._do_login(response)
        if response.url.endswith("/account-verification"):
            self._parse_login_information(response)
            response = self._do_login_verification(response)
        if response.url.endswith("/2fa"):
            response = self._complete_verification_2fa()
        return response

    def _reset_login_attempts(self):
        """Reset login attempt counter on successful request."""
        if self._login_attempts > 0:
            logger.debug("Resetting login attempts after successful request")
            self._login_attempts = 0

    @property
    def cache_path(self) -> Path:
        p = Path.home() / ".cache/smartschool"
        if self.creds:
            unscoped = p / self.creds.username  # a cache without the school in its path
            p = p / self.creds.main_url / self.creds.username
            if unscoped.is_dir() and not p.exists():
                p.parent.mkdir(parents=True, exist_ok=True)
                with contextlib.suppress(OSError):  # another process adopted it first
                    unscoped.rename(p)
                    # It can hold the user of another school with this username: read it again.
                    (p / "authenticated_user.yml").unlink(missing_ok=True)

        p.mkdir(parents=True, exist_ok=True)

        return p

    @property
    def cookie_file(self) -> Path:
        return self.cache_path / "cookies.txt"

    def _initialize_session(self):
        self.headers["User-Agent"] = "unofficial Smartschool API interface"
        cookie_jar = LWPCookieJar(self.cookie_file)
        with contextlib.suppress(FileNotFoundError, LoadError):
            cookie_jar.load(ignore_discard=True)

        self.cookies = cookie_jar  # ty: ignore[invalid-assignment]  # requests accepts any CookieJar

    def create_url(self, url: str) -> str:
        return urljoin(self._url, url)

    def _is_auth_url(self, url: str) -> bool:
        """Check if the URL contains authentication-related path segments."""
        auth_segments = {"login", "account-verification", "2fa"}
        path_segments = set(urlparse(url).path.split("/"))

        return bool(auth_segments & path_segments)

    def _require_credentials(self) -> Credentials:
        if self.creds is None:
            raise RuntimeError("Smartschool instance must have valid credentials.")
        return self.creds

    def request(self, method, url, **kwargs) -> Response:  # pylint: disable=arguments-differ  # ty: ignore[incompatible-method-override]  # options go by keyword
        """Override Session.request to handle auth and cookies transparently."""
        self._require_credentials()

        # Convert relative URLs to absolute
        full_url = self.create_url(url) if not url.startswith("http") else url

        response = self._make_traced_request(super().request, method, full_url, **kwargs)

        # Drive the auth chain when the response is a login page or a bare 401
        # (a no-op otherwise), remembering that it fired so the caller's
        # request is redone afterwards.
        auth_needed = self._is_auth_url(response.url) or response.status_code == 401
        response = self._handle_auth_redirect(response)

        # Redo the caller's request once logged in — unless the caller was
        # driving the auth flow themselves (e.g. session.get("/login")). Going
        # through here again lets the attempt cap raise when the login doesn't stick.
        if auth_needed and not self._is_auth_url(full_url):
            return self.request(method, full_url, **kwargs)

        if not self._is_auth_url(response.url):
            self._reset_login_attempts()

        # Save cookies
        self.cookies.save(ignore_discard=True)  # ty: ignore[missing-attribute]  # the LWPCookieJar set in _initialize_session

        return response

    @cached_property
    def platform_id(self) -> int:
        """Smartschool ids look like `<platform>_<id>_<role>`, so the user's id starts with the platform."""
        return int(str(self.authenticated_user["id"]).partition("_")[0])

    def json(self, url, method: str = "get", **kwargs) -> dict:
        """Handle JSON responses with potential double encoding."""
        if method.lower() == "post":
            r = self.request("POST", url, **kwargs)
        else:
            if "data" in kwargs:
                data = urlencode(kwargs.pop("data"))
                url += ("&" if "?" in url else "?") + data
            r = self.request("GET", url, **kwargs)

        if r.status_code != 200:
            raise SmartSchoolDownloadError("Failed to retrieve the json", r) from None

        json_ = r.text
        while isinstance(json_, str):
            if not json_:
                return {}

            try:
                json_ = json.loads(json_)
            except json.JSONDecodeError:
                raise SmartSchoolJsonError("Failed to decode the json", r) from None

        return json_

    def _do_login(self, response: Response) -> Response:
        """Handle login form submission."""
        creds = self._require_credentials()
        logger.info("Logging in with {}", creds.username)
        data = fill_form(
            response,
            'form[name="login_form"]',
            {
                "username": creds.username,
                "password": creds.password,
            },
        )
        return self._make_traced_request(super().request, "POST", response.url, data=data, allow_redirects=True)

    def _do_login_verification(self, response: Response) -> Response:
        """Handle account verification (birthday)."""
        creds = self._require_credentials()
        logger.info("Account verification for {}", creds.username)
        data = fill_form(
            response,
            'form[name="account_verification_form"]',
            {
                "security_question_answer": creds.mfa,
            },
        )
        return self._make_traced_request(super().request, "POST", response.url, data=data, allow_redirects=True)

    def _complete_verification_2fa(self) -> Response:
        """Handle 2FA verification using TOTP."""
        if pyotp is None:
            raise SmartSchoolAuthenticationError("2FA verification requires 'pyotp' package. Install with: pip install pyotp")

        creds = self._require_credentials()
        logger.info("2FA verification for {}", creds.username)

        # Check 2FA config
        config_resp = self._make_traced_request(super().request, "GET", self.create_url("/2fa/api/v1/config"), allow_redirects=True)
        config_resp.raise_for_status()

        if config_resp.status_code != 200:
            raise SmartSchoolAuthenticationError("Could not access 2FA API endpoint")

        config_data = json.loads(config_resp.text)
        if "googleAuthenticator" not in config_data.get("possibleAuthenticationMechanisms", []):
            raise SmartSchoolAuthenticationError("Only googleAuthenticator 2FA is supported")

        # Generate TOTP code and submit
        totp = pyotp.TOTP(creds.mfa)
        data = f'{{"google2fa":"{totp.now()}"}}'

        return self._make_traced_request(super().request, "POST", self.create_url("/2fa/api/v1/google-authenticator"), data=data, allow_redirects=True)

    def _parse_login_information(self, response: Response) -> None:
        """Parse authenticated user information from response."""
        for script in bs4_html(response).select("script"):
            smsc_vars = parse_smsc_vars(script.text)
            if "authenticatedUser" in smsc_vars:
                self.authenticated_user = smsc_vars["authenticatedUser"]
                return

    @cached_property
    def _url(self) -> str:
        return "https://" + self._require_credentials().main_url

    def __repr__(self) -> str:
        return f"{self.__class__.__name__}(for: {self._require_credentials().username})"


@dataclass
class SessionMixin:
    session: Smartschool
