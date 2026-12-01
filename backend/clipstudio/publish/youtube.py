"""Google sign-in (desktop app, PKCE, local return address) and the YouTube Data API calls posting needs."""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets as pysecrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

import httpx

from ..errors import ClipStudioError

logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines would put upload addresses in the log file

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API = "https://www.googleapis.com/youtube/v3"
UPLOAD = "https://www.googleapis.com/upload/youtube/v3/videos"
# one permission that covers uploading, rescheduling / unscheduling and reading a video's status
SCOPE = "https://www.googleapis.com/auth/youtube"
CHUNK = 4 * 1024 * 1024  # a multiple of 256 KB, as the upload protocol requires
TIMEOUT = httpx.Timeout(30.0, read=120.0, write=120.0)
LOGIN_TTL = 15 * 60


class YouTubeError(ClipStudioError):
    """A refusal from Google. ``code`` is what the app acts on; the message is for the person."""

    status_code = 502

    def __init__(self, message: str, code: str = "youtube") -> None:
        super().__init__(message)
        self.code = code


class LoginExpired(YouTubeError):
    def __init__(self, message: str = "YouTube needs you to sign in again (Settings → Posting → Reconnect).") -> None:
        super().__init__(message, "login")


class NetworkError(YouTubeError):
    """Worth trying again. ``server``: Google answered with its own error (False = it couldn't be reached)."""

    def __init__(self, message: str = "Couldn't reach YouTube. Check the internet connection.", *, server: bool = False) -> None:
        super().__init__(message, "network")
        self.server = server


class SessionGone(Exception):
    """The upload session no longer exists at YouTube."""


REASONS = {
    "quotaExceeded": ("quota", "YouTube's daily limit for this app is used up. It resets at midnight Pacific time."),
    "dailyLimitExceeded": ("quota", "YouTube's daily limit for this app is used up. It resets at midnight Pacific time."),
    "rateLimitExceeded": ("quota", "YouTube is limiting this app right now. Try again later."),
    "uploadLimitExceeded": ("quota", "This channel has reached YouTube's upload limit for now. Try again tomorrow."),
    "invalidTitle": ("text", "YouTube didn't accept the title."),
    "invalidDescription": ("text", "YouTube didn't accept the description."),
    "invalidTags": ("text", "YouTube didn't accept the tags."),
    "invalidPublishAt": ("time", "YouTube didn't accept the scheduled time."),
    "invalidCategoryId": ("text", "YouTube didn't accept the category."),
    "videoNotFound": ("gone", "The video isn't on YouTube any more."),
    "youtubeSignupRequired": ("channel", "That Google account has no YouTube channel yet. Create one on YouTube first."),
    "accessNotConfigured": ("setup", "Turn on the “YouTube Data API v3” in your Google Cloud project, then try again."),
    "SERVICE_DISABLED": ("setup", "Turn on the “YouTube Data API v3” in your Google Cloud project, then try again."),
    "insufficientPermissions": ("login", "ClipStudio wasn't given permission to manage this channel. Reconnect it and tick every box."),
}


def error_from(r: httpx.Response) -> YouTubeError:
    reason = message = ""
    try:
        err = r.json().get("error") or {}
        if isinstance(err, dict):
            message = str(err.get("message") or "")
            reason = next((str(e.get("reason")) for e in err.get("errors") or [] if e.get("reason")), "") or next((str(d.get("reason")) for d in err.get("details") or [] if d.get("reason")), "")
    except ValueError:
        pass
    if r.status_code == 401:
        return LoginExpired()
    if reason in REASONS:
        code, text = REASONS[reason]
        return LoginExpired(text) if code == "login" else YouTubeError(text, code)
    if r.status_code in (500, 502, 503, 504):
        return NetworkError("YouTube had a problem on its side.", server=True)
    return YouTubeError(f"YouTube refused this ({r.status_code}): {message[:200] or reason or 'no reason given'}", "refused")


def rfc3339(ts: float) -> str:
    return datetime.fromtimestamp(int(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/shorts/{video_id}"


def studio_url(video_id: str) -> str:
    return f"https://studio.youtube.com/video/{video_id}/edit"


@dataclass
class PendingLogin:
    verifier: str
    redirect: str
    client_id: str
    at: float


class GoogleLogin:
    """Sign-ins that have been started but not finished: one-time state → PKCE verifier (memory only)."""

    def __init__(self) -> None:
        self._pending: dict[str, PendingLogin] = {}
        self._lock = threading.Lock()

    def start(self, client_id: str, redirect: str) -> str:
        verifier = pysecrets.token_urlsafe(64)
        state = pysecrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        now = time.time()
        with self._lock:
            self._pending = {k: v for k, v in self._pending.items() if now - v.at < LOGIN_TTL}
            self._pending[state] = PendingLogin(verifier, redirect, client_id, now)
        return AUTH_URL + "?" + urlencode({
            "client_id": client_id, "redirect_uri": redirect, "response_type": "code", "scope": SCOPE, "state": state,
            "code_challenge": challenge, "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent select_account",
        })

    def take(self, state: str) -> PendingLogin | None:
        with self._lock:
            p = self._pending.pop(state, None)
        return p if p and time.time() - p.at < LOGIN_TTL else None


def _token_request(data: dict) -> dict:
    try:
        r = httpx.post(TOKEN_URL, data=data, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        raise NetworkError() from e
    if r.status_code == 200:
        return r.json()
    try:
        err = r.json().get("error", "")
    except ValueError:
        err = ""
    if err == "invalid_grant":
        raise LoginExpired()
    if err in ("invalid_client", "unauthorized_client"):
        raise YouTubeError("Google doesn't recognise the client ID and secret. Check them in Settings → Posting.", "setup")
    if r.status_code >= 500:
        raise NetworkError("Google had a problem on its side.", server=True)
    raise YouTubeError(f"Google refused the sign-in ({err or r.status_code}).", "refused")


def exchange_code(client: dict, pending: PendingLogin, code: str) -> dict:
    t = _token_request({
        "client_id": client["client_id"], "client_secret": client["client_secret"], "code": code,
        "code_verifier": pending.verifier, "grant_type": "authorization_code", "redirect_uri": pending.redirect,
    })
    if SCOPE not in (t.get("scope") or "").split():
        raise YouTubeError("ClipStudio wasn't given permission to manage the channel. Try again and tick every box Google shows.", "login")
    if not t.get("refresh_token"):
        raise YouTubeError("Google didn't return a lasting login. Try connecting again.", "login")
    return t


def refresh(client: dict, refresh_token: str) -> tuple[str, float]:
    t = _token_request({"client_id": client["client_id"], "client_secret": client["client_secret"], "refresh_token": refresh_token, "grant_type": "refresh_token"})
    return t["access_token"], time.time() + float(t.get("expires_in") or 3600) - 120


class YouTube:
    """API calls for one signed-in channel. ``token(force)`` returns a valid access token."""

    def __init__(self, token, client: httpx.Client | None = None) -> None:
        self._token = token
        self._http = client or httpx.Client(timeout=TIMEOUT)

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "YouTube":
        return self

    def __exit__(self, *_) -> None:
        self.close()

    def _send(self, method: str, url: str, *, retry_401: bool = True, **kw) -> httpx.Response:
        headers = kw.pop("headers", {})
        try:
            r = self._http.request(method, url, headers=headers | {"Authorization": f"Bearer {self._token(False)}"}, **kw)
        except httpx.HTTPError as e:
            raise NetworkError() from e
        if r.status_code == 401 and retry_401:
            self._token(True)
            return self._send(method, url, retry_401=False, headers=headers, **kw)
        return r

    def _json(self, method: str, url: str, **kw) -> dict:
        r = self._send(method, url, **kw)
        if r.status_code >= 400:
            raise error_from(r)
        return r.json() if r.content else {}

    # ---- channel and video details
    def my_channel(self) -> dict:
        items = self._json("GET", f"{API}/channels", params={"part": "snippet", "mine": "true"}).get("items") or []
        if not items:
            raise YouTubeError("That Google account has no YouTube channel yet. Create one on YouTube first.", "channel")
        return {"id": items[0]["id"], "name": items[0]["snippet"].get("title") or "YouTube channel", "handle": items[0]["snippet"].get("customUrl")}

    def videos(self, ids: list[str], parts: str = "status") -> dict[str, dict]:
        out: dict[str, dict] = {}
        for i in range(0, len(ids), 50):
            for v in self._json("GET", f"{API}/videos", params={"part": parts, "id": ",".join(ids[i : i + 50])}).get("items") or []:
                out[v["id"]] = v
        return out

    def set_status(self, video_id: str, privacy: str, publish_at: float | None = None) -> dict:
        """Change who can see a video / when it goes public. An update replaces the whole status, so the
        current one is read first. Returns the status YouTube confirms."""
        cur = self.videos([video_id]).get(video_id)
        if cur is None:
            raise YouTubeError("The video isn't on YouTube any more.", "gone")
        keep = ("embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids", "containsSyntheticMedia")
        status = {k: cur["status"][k] for k in keep if k in cur["status"]} | {"privacyStatus": privacy}
        if publish_at is not None:
            status["publishAt"] = rfc3339(publish_at)
        got = self._json("PUT", f"{API}/videos", params={"part": "status"}, json={"id": video_id, "status": status}).get("status") or {}
        if got.get("privacyStatus") != privacy:
            raise YouTubeError("YouTube didn't apply the change. Check the video in YouTube Studio.", "refused")
        if publish_at is None and privacy == "private" and got.get("publishAt"):
            raise YouTubeError("YouTube kept the scheduled time. Remove it in YouTube Studio.", "refused")
        return got

    # ---- resumable upload
    def start_upload(self, meta: dict, size: int) -> str:
        r = self._send(
            "POST", UPLOAD, params={"uploadType": "resumable", "part": ",".join(meta), "notifySubscribers": "true"}, json=meta,
            headers={"X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"},
        )
        if r.status_code >= 400:
            raise error_from(r)
        url = r.headers.get("location")
        if not url:
            raise YouTubeError("YouTube didn't start the upload.", "refused")
        return url

    @staticmethod
    def _progress(r: httpx.Response) -> tuple[int, dict | None]:
        """(bytes received so far, the finished video or None)."""
        if r.status_code in (200, 201):
            return -1, r.json()
        if r.status_code == 308:
            rng = r.headers.get("range")  # bytes=0-999; absent = nothing yet
            return (int(rng.rsplit("-", 1)[1]) + 1 if rng else 0), None
        if r.status_code in (404, 410):
            raise SessionGone()
        raise error_from(r)

    def upload_status(self, session: str, size: int) -> tuple[int, dict | None]:
        return self._progress(self._send("PUT", session, content=b"", headers={"Content-Range": f"bytes */{size}"}))

    def upload_chunk(self, session: str, path_or_file, offset: int, size: int) -> tuple[int, dict | None]:
        path_or_file.seek(offset)
        data = path_or_file.read(min(CHUNK, size - offset))
        return self._progress(self._send("PUT", session, content=data, headers={"Content-Type": "video/mp4", "Content-Range": f"bytes {offset}-{offset + len(data) - 1}/{size}"}))

    def drop_upload(self, session: str) -> None:
        """Tell YouTube to forget an unfinished upload (best effort)."""
        try:
            self._send("DELETE", session)
        except YouTubeError:
            pass


def video_meta(job: dict, *, hold_private: bool) -> dict:
    """The video resource for an upload. ``hold_private``: stay private for now (checked, then made public)."""
    status: dict = {
        "privacyStatus": "private" if hold_private or job["publish_at"] else job["visibility"],
        "selfDeclaredMadeForKids": bool(job["made_for_kids"]),
        "containsSyntheticMedia": bool(job["synthetic"]),
    }
    if job["publish_at"] and not hold_private:
        status["publishAt"] = rfc3339(job["publish_at"])
    snippet = {"title": job["title"], "description": job["description"], "categoryId": job["category"]}
    if job["tags"]:
        snippet["tags"] = job["tags"]
    return {"snippet": snippet, "status": status, "paidProductPlacementDetails": {"hasPaidProductPlacement": bool(job["paid_promotion"])}}


def file_facts(path: Path) -> tuple[int, float]:
    st = path.stat()
    return st.st_size, st.st_mtime
