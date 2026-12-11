"""Instagram Graph API: container -> poll -> publish, and token refresh.

Hosts per Meta's docs (checked 2026-11-05): graph.instagram.com for Instagram
Login, graph.facebook.com for Facebook Login. Stories need a Business account and
can't be deleted through the API.

media_publish is only retried when Instagram explicitly answers with a transient
error. A timeout may mean the Story went out, so it is never retried.
"""
from __future__ import annotations

import logging
import time

import requests

log = logging.getLogger(__name__)

TRANSIENT_CODES = {1, 2, 4, 17, 32, 613}
NOT_READY_CODE = 9007


class InstagramError(RuntimeError):
    def __init__(self, message: str, transient: bool = False, code: int | None = None):
        super().__init__(message)
        self.transient = transient
        self.code = code


class UnknownOutcome(InstagramError):
    """The publish request got no clear answer. The Story may or may not be live."""


def _clean(text: str, token: str) -> str:
    return text.replace(token, "***") if token else text


class Instagram:
    def __init__(self, user_id: str, token: str, login_flow: str = "instagram", api_version: str = "v24.0",
                 poll_seconds: float = 15, poll_timeout: float = 300, session=None, sleep=time.sleep):
        if not user_id or not token:
            raise ValueError("IG_USER_ID and IG_ACCESS_TOKEN must be set in .env")
        self.user_id, self.token = user_id, token
        self.login_flow = login_flow
        host = "graph.instagram.com" if login_flow == "instagram" else "graph.facebook.com"
        self.host = f"https://{host}"
        self.base = f"{self.host}/{api_version}"
        self.poll_seconds, self.poll_timeout = poll_seconds, poll_timeout
        self.session = session or requests.Session()
        self.sleep = sleep

    def _parse(self, resp) -> dict:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code < 400 and "error" not in body:
            return body
        err = body.get("error", {})
        code = err.get("code")
        transient = resp.status_code >= 500 or code in TRANSIENT_CODES or bool(err.get("is_transient"))
        message = _clean(str(err.get("message") or f"HTTP {resp.status_code}"), self.token)
        raise InstagramError(f"{message} (code {code})", transient=transient, code=code)

    def _request(self, method: str, url: str, **kwargs) -> dict:
        try:
            return self._parse(self.session.request(method, url, timeout=60, **kwargs))
        except requests.RequestException as exc:
            # str(exc) can include the URL and token, so report only the type.
            raise InstagramError(f"network error: {type(exc).__name__}", transient=True) from None

    def _with_retries(self, fn, attempts: int = 4):
        for attempt in range(attempts):
            try:
                return fn()
            except InstagramError as exc:
                if not exc.transient or isinstance(exc, UnknownOutcome) or attempt == attempts - 1:
                    raise
                log.warning("transient Instagram error, retrying: %s", exc)
                self.sleep(5 * 2 ** attempt)

    def whoami(self) -> dict:
        """Read-only: which account this token belongs to. user_id is the id publishing needs."""
        if self.login_flow != "instagram":
            raise ValueError("whoami only supports publish.login_flow: instagram")
        return self._request("GET", f"{self.base}/me",
                             params={"fields": "user_id,username,account_type", "access_token": self.token})

    def create_story_container(self, video_url: str) -> str:
        data = {"media_type": "STORIES", "video_url": video_url, "access_token": self.token}
        return self._with_retries(lambda: self._request("POST", f"{self.base}/{self.user_id}/media", data=data))["id"]

    def wait_until_ready(self, container_id: str) -> None:
        waited = 0.0
        while True:
            body = self._with_retries(lambda: self._request(
                "GET", f"{self.base}/{container_id}", params={"fields": "status_code,status", "access_token": self.token}))
            status = body.get("status_code")
            if status in ("FINISHED", "PUBLISHED"):
                return
            if status in ("ERROR", "EXPIRED"):
                raise InstagramError(f"container {status}: {body.get('status', '')}")
            if waited >= self.poll_timeout:
                raise InstagramError(f"container still {status} after {self.poll_timeout:.0f}s")
            self.sleep(self.poll_seconds)
            waited += self.poll_seconds

    def publish_container(self, container_id: str) -> str:
        data = {"creation_id": container_id, "access_token": self.token}
        for attempt in range(4):
            try:
                resp = self.session.post(f"{self.base}/{self.user_id}/media_publish", data=data, timeout=120)
            except requests.RequestException as exc:
                raise UnknownOutcome(f"no answer to publish request: {type(exc).__name__}") from None
            try:
                return self._parse(resp)["id"]
            except InstagramError as exc:
                # A 5xx may have happened after the post went out; only a clear
                # refusal is safe to retry.
                if resp.status_code >= 500:
                    raise UnknownOutcome(str(exc), code=exc.code) from None
                if not (exc.transient or exc.code == NOT_READY_CODE) or attempt == 3:
                    raise
                self.sleep(5 * 2 ** attempt)

    def refresh_token(self, app_id: str = "", app_secret: str = "") -> str:
        """Returns the new long-lived token. Facebook Login needs the app id and secret."""
        if self.login_flow == "instagram":
            body = self._request("GET", f"{self.host}/refresh_access_token",
                                 params={"grant_type": "ig_refresh_token", "access_token": self.token})
        else:
            if not app_id or not app_secret:
                raise ValueError("IG_APP_ID and IG_APP_SECRET are needed to refresh a Facebook Login token")
            body = self._request("GET", f"{self.base}/oauth/access_token",
                                 params={"grant_type": "fb_exchange_token", "client_id": app_id,
                                         "client_secret": app_secret, "fb_exchange_token": self.token})
        return body["access_token"]
