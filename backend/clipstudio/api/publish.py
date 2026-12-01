"""Automatic posting: Google sign-in, channels, and the posting queue."""

from __future__ import annotations

import html
import logging

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, model_validator
from typing import Literal
from urllib.parse import urlparse

from ..campaigns.models import Visibility
from ..errors import ClipStudioError, InvalidInput
from ..publish.rules import CATEGORIES
from ..publish.service import Publisher

log = logging.getLogger(__name__)
LOCAL = {"127.0.0.1", "localhost", "::1", "testserver"}


class Forbidden(ClipStudioError):
    status_code = 403


def same_site(request: Request) -> None:
    """Posting is public and can't be fully undone, so another web page open in the browser must not be able
    to trigger it: a browser always says which page a change came from."""
    if request.method in ("GET", "HEAD"):
        return
    origin = request.headers.get("origin")
    if origin and (urlparse(origin).hostname or "") not in LOCAL:
        raise Forbidden("This can only be done from ClipStudio itself.")


router = APIRouter(prefix="/api/posting", tags=["posting"], dependencies=[Depends(same_site)])


def publisher(request: Request) -> Publisher:
    return request.app.state.publisher


class GoogleClient(BaseModel):
    client_id: str = Field(min_length=10, max_length=300)
    client_secret: str = Field(min_length=10, max_length=300)


class PrepareBody(BaseModel):
    clip_ids: list[str] = Field(min_length=1, max_length=50)


class PlanBody(BaseModel):
    channel_id: str = Field(max_length=40)
    count: int = Field(ge=1, le=50)
    start: float | None = None  # None = now
    gap_minutes: int = Field(120, ge=15, le=14 * 1440)
    from_hour: int | None = Field(None, ge=0, le=23)
    to_hour: int | None = Field(None, ge=0, le=24)
    daily_cap: int | None = Field(None, ge=1, le=50)


class PublishItem(BaseModel):
    clip_id: str = Field(max_length=40)
    title: str = Field(max_length=300)
    description: str = Field("", max_length=10000)
    publish_at: float | None = None


class PublishBody(BaseModel):
    channel_id: str = Field(max_length=40)
    mode: Literal["all", "sequence", "spaced"] = "all"
    visibility: Visibility = "private"
    made_for_kids: bool
    paid_promotion: bool
    synthetic: bool
    category: str = "20"
    items: list[PublishItem] = Field(min_length=1, max_length=50)

    @model_validator(mode="after")
    def _known(self):
        if self.category not in CATEGORIES:
            raise ValueError("Unknown category")
        return self


class When(BaseModel):
    publish_at: float | None = None


class Resolve(BaseModel):
    url: str | None = Field(None, max_length=500)  # None = it isn't on YouTube


# ---------------------------------------------------------------------------------- setup
@router.get("/status")
def status(p: Publisher = Depends(publisher)):
    return p.status()


@router.put("/youtube/client")
def set_client(body: GoogleClient, p: Publisher = Depends(publisher)):
    p.set_client(body.client_id, body.client_secret)
    return p.status()


@router.delete("/youtube/client")
def remove_client(p: Publisher = Depends(publisher)):
    p.remove_client()
    return p.status()


@router.post("/youtube/connect")
def connect(p: Publisher = Depends(publisher)):
    return {"url": p.start_login()}


def _page(title: str, body: str, ok: bool) -> HTMLResponse:
    color = "#12a150" if ok else "#d93a3a"
    return HTMLResponse(
        f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>{html.escape(title)} · ClipStudio</title><meta name="viewport" content="width=device-width">
<style>:root{{color-scheme:light dark}}body{{font:16px/1.5 -apple-system,system-ui,sans-serif;display:grid;place-items:center;min-height:100vh;margin:0;padding:24px;background:Canvas;color:CanvasText}}
main{{max-width:420px;text-align:center}}h1{{font-size:22px;color:{color}}}</style></head><body><main><h1>{html.escape(title)}</h1><p>{html.escape(body)}</p><p>You can close this tab and go back to ClipStudio.</p></main></body></html>""",
        status_code=200 if ok else 400,
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/youtube/callback", include_in_schema=False)
def callback(state: str = Query("", max_length=200), code: str = Query("", max_length=2000), error: str = Query("", max_length=200), p: Publisher = Depends(publisher)):
    """Google sends the browser back here after the sign-in. Only the one-time ``state`` this app made is accepted."""
    if error or not code or not state:
        if state:
            p.login.take(state)
        return _page("Not connected", "The sign-in was cancelled." if error == "access_denied" else f"Google said: {error or 'nothing'}", False)
    try:
        ch = p.finish_login(state, code)
    except ClipStudioError as e:
        return _page("Not connected", str(e), False)
    except Exception:
        log.exception("YouTube sign-in failed")
        return _page("Not connected", "Something went wrong. Try again from Settings → Posting.", False)
    return _page("Connected", f"ClipStudio can now post to {ch['name']}.", True)


@router.post("/channels/{cid}/test")
def test_channel(cid: str, p: Publisher = Depends(publisher)):
    p.test_channel(cid)
    return p.status()


@router.delete("/channels/{cid}")
def disconnect(cid: str, p: Publisher = Depends(publisher)):
    p.disconnect(cid)
    return p.status()


# ---------------------------------------------------------------------------------- posting
@router.post("/prepare")
def prepare(body: PrepareBody, p: Publisher = Depends(publisher)):
    return {"clips": p.prepare(body.clip_ids)}


@router.post("/plan")
def plan(body: PlanBody, p: Publisher = Depends(publisher)):
    p.channel(body.channel_id)
    if (body.from_hour is None) != (body.to_hour is None):
        raise InvalidInput("Choose both the first and the last hour.")
    window = (body.from_hour, body.to_hour) if body.from_hour is not None and body.to_hour is not None else None
    return {"times": p.plan(body.channel_id, body.count, start=body.start, gap_minutes=body.gap_minutes, window=window, daily_cap=body.daily_cap)}


@router.post("/publish")
def publish(body: PublishBody, p: Publisher = Depends(publisher)):
    return {"jobs": p.create(body.model_dump())}


@router.get("/jobs")
def jobs(campaign_id: str | None = Query(None, max_length=40), clip_id: str | None = Query(None, max_length=40), active: bool = False, p: Publisher = Depends(publisher)):
    held = p.held() or {}
    return {"jobs": p.jobs(campaign_id=campaign_id, clip_id=clip_id, active=active), "paused": p.paused, "retry_at": held.get("until"), "retry_why": held.get("why")}


@router.post("/jobs/{jid}/cancel")
def cancel(jid: str, p: Publisher = Depends(publisher)):
    return p.public(p.cancel(jid))


@router.post("/jobs/{jid}/retry")
def retry(jid: str, body: When, p: Publisher = Depends(publisher)):
    return p.public(p.retry(jid, body.publish_at))


@router.post("/jobs/{jid}/reschedule")
def reschedule(jid: str, body: When, p: Publisher = Depends(publisher)):
    if body.publish_at is None:
        raise InvalidInput("Pick a time.")
    return p.public(p.reschedule(jid, body.publish_at))


@router.post("/jobs/{jid}/make-public")
def make_public(jid: str, p: Publisher = Depends(publisher)):
    return p.public(p.make_public(jid))


@router.post("/jobs/{jid}/resolve")
def resolve(jid: str, body: Resolve, p: Publisher = Depends(publisher)):
    return p.public(p.resolve(jid, body.url))


@router.post("/jobs/{jid}/dismiss")
def dismiss(jid: str, p: Publisher = Depends(publisher)):
    return p.public(p.dismiss(jid))


@router.post("/pause")
def pause(p: Publisher = Depends(publisher)):
    p.pause()
    return p.status()


@router.post("/resume")
def resume(p: Publisher = Depends(publisher)):
    p.resume()
    return p.status()
