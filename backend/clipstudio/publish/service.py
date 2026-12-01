"""Posting jobs and channels: everything the API and the upload worker share.

States of a job:
  waiting → uploading → scheduled → posted      (goes public at its time)
                      → uploaded → posted       (private / unlisted, until it is made public)
                      → posted                  (public straight away)
  check     the last bytes were sent but YouTube's answer was lost: the person says whether it is there
  failed / cancelled
"""

from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from pathlib import Path

from ..campaigns import posting
from ..campaigns.posting import LIVE_STATES, _in
from ..context import AppContext
from ..db import new_id
from ..errors import InvalidInput, NotFound
from . import rules, youtube
from .secrets import SecretStore, store_for

log = logging.getLogger(__name__)
CLIENT = "google_client"
PLATFORM = "shorts"
CHANGED = "The clip changed after you queued it: "


class Publisher:
    def __init__(self, ctx: AppContext, secrets: SecretStore | None = None) -> None:
        self.ctx = ctx
        self.secrets = secrets or store_for(ctx.env)
        self.login = youtube.GoogleLogin()
        self.wake = threading.Event()  # tells the worker there is something to do
        self.lock = threading.RLock()  # creating / claiming / moving jobs
        self.cancels: dict[str, threading.Event] = {}  # job being uploaded → "stop"
        # YouTube couldn't be reached: nothing new starts before this time (not saved: a restart tries at once)
        self.hold_until = 0.0
        self.hold_why: str | None = None
        self._tokens: dict[str, tuple[str, float]] = {}
        self._token_lock = threading.Lock()

    # ------------------------------------------------------------------ small state
    def flag(self, key: str) -> str | None:
        r = self.ctx.db.one("SELECT value FROM publish_state WHERE key = ?", (key,))
        return r["value"] if r else None

    def set_flag(self, key: str, value: str | None) -> None:
        if value is None:
            self.ctx.db.execute("DELETE FROM publish_state WHERE key = ?", (key,))
        else:
            self.ctx.db.execute("INSERT INTO publish_state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))

    @property
    def paused(self) -> str | None:
        """Why posting is paused (None = it isn't)."""
        return self.flag("paused")

    def pause(self, why: str = "You paused posting.") -> None:
        self.set_flag("paused", why)

    def resume(self) -> None:
        self.set_flag("paused", None)
        self.release_hold()
        self.wake.set()

    def hold(self, seconds: float, why: str) -> None:
        self.hold_until, self.hold_why = time.time() + seconds, why

    def release_hold(self) -> None:
        self.hold_until, self.hold_why = 0.0, None

    def held(self) -> dict | None:
        """The wait before the next try, while YouTube can't be reached."""
        return {"until": self.hold_until, "why": self.hold_why} if time.time() < self.hold_until else None

    # ------------------------------------------------------------------ Google client and channels
    def client(self) -> dict | None:
        return self.secrets.get(CLIENT)

    def client_hint(self) -> str | None:
        """Part of the client id, for the settings page. Not worth a Keychain read on every poll."""
        return self.flag("client_hint")

    def set_client(self, client_id: str, client_secret: str) -> None:
        client_id, client_secret = client_id.strip(), client_secret.strip()
        if not re.fullmatch(r"[\w.-]+\.apps\.googleusercontent\.com", client_id):
            raise InvalidInput("That isn't a Google client ID. It ends with .apps.googleusercontent.com")
        if not re.fullmatch(r"[\w-]{10,200}", client_secret):
            raise InvalidInput("That doesn't look like a Google client secret.")
        old = self.client()
        self.secrets.set(CLIENT, {"client_id": client_id, "client_secret": client_secret})
        self.set_flag("client_hint", client_id[:12] + "…")
        if old and old["client_id"] != client_id:  # logins belong to the client they were made with
            self.ctx.db.execute("UPDATE channels SET status = 'expired', error = 'The Google client changed: reconnect.', updated_at = ? WHERE status = 'connected'", (time.time(),))
        with self._token_lock:
            self._tokens.clear()

    def remove_client(self) -> None:
        self.secrets.delete(CLIENT)
        self.set_flag("client_hint", None)
        self.ctx.db.execute("UPDATE channels SET status = 'expired', error = 'Add your Google client again, then reconnect.', updated_at = ? WHERE status = 'connected'", (time.time(),))
        with self._token_lock:
            self._tokens.clear()

    def need_client(self) -> dict:
        c = self.client()
        if not c:
            raise InvalidInput("Add your Google client ID and secret first (Settings → Posting).")
        return c

    def start_login(self) -> str:
        c = self.need_client()
        return self.login.start(c["client_id"], f"http://127.0.0.1:{self.ctx.env.port}/api/posting/youtube/callback")

    def finish_login(self, state: str, code: str) -> dict:
        pending = self.login.take(state)
        if pending is None:
            raise InvalidInput("This sign-in link is old or was already used. Press Connect YouTube again.")
        c = self.need_client()
        if c["client_id"] != pending.client_id:
            raise InvalidInput("The Google client changed during the sign-in. Press Connect YouTube again.")
        t = youtube.exchange_code(c, pending, code)
        with youtube.YouTube(lambda force: t["access_token"]) as yt:
            me = yt.my_channel()
        db = self.ctx.db
        now = time.time()
        row = db.one("SELECT * FROM channels WHERE platform = 'youtube' AND external_id = ?", (me["id"],))
        cid = row["id"] if row else new_id()
        self.secrets.set(f"channel:{cid}", {"refresh_token": t["refresh_token"]})
        vals = {"name": me["name"], "handle": me["handle"], "status": "connected", "error": None}
        if row:
            db.update("channels", cid, vals)
        else:
            db.insert("channels", {"id": cid, "platform": "youtube", "external_id": me["id"], "created_at": now, "updated_at": now} | vals)
        with self._token_lock:
            self._tokens[cid] = (t["access_token"], now + float(t.get("expires_in") or 3600) - 120)
        self.wake.set()
        return db.one("SELECT * FROM channels WHERE id = ?", (cid,))

    def channel(self, cid: str) -> dict:
        row = self.ctx.db.one("SELECT * FROM channels WHERE id = ?", (cid,))
        if row is None:
            raise NotFound("Channel not found")
        return row

    def channels(self, all_: bool = False) -> list[dict]:
        return self.ctx.db.query("SELECT * FROM channels" + ("" if all_ else " WHERE status != 'disconnected'") + " ORDER BY created_at")

    def disconnect(self, cid: str) -> None:
        self.channel(cid)
        with self.lock:
            if self.ctx.db.one("SELECT 1 FROM publish_jobs WHERE channel_id = ? AND state = 'uploading'", (cid,)):
                raise InvalidInput("A clip is uploading to this channel. Cancel it or wait for it to finish.")
            self.ctx.db.execute(
                "UPDATE publish_jobs SET state = 'cancelled', error = 'The channel was disconnected.', finished_at = ?, updated_at = ? WHERE channel_id = ? AND state = 'waiting' AND final_sent = 0",
                (time.time(), time.time(), cid),
            )
            self.secrets.delete(f"channel:{cid}")
            self.ctx.db.update("channels", cid, {"status": "disconnected", "error": None})
        with self._token_lock:
            self._tokens.pop(cid, None)

    def token(self, cid: str, force: bool = False) -> str:
        with self._token_lock:
            t = self._tokens.get(cid)
            if t and not force and t[1] > time.time():
                return t[0]
            c = self.client()
            login = self.secrets.get(f"channel:{cid}")
            try:
                if not c or not login:
                    raise youtube.LoginExpired()
                self._tokens[cid] = youtube.refresh(c, login["refresh_token"])
            except youtube.LoginExpired as e:
                self._tokens.pop(cid, None)
                self.ctx.db.execute("UPDATE channels SET status = 'expired', error = ?, updated_at = ? WHERE id = ? AND status = 'connected'", (str(e), time.time(), cid))
                raise
            return self._tokens[cid][0]

    def yt(self, cid: str) -> youtube.YouTube:
        return youtube.YouTube(lambda force: self.token(cid, force))

    def test_channel(self, cid: str) -> dict:
        ch = self.channel(cid)
        with self.yt(cid) as yt:
            me = yt.my_channel()
        if me["id"] != ch["external_id"]:
            raise InvalidInput("This login now belongs to a different channel. Reconnect it.")
        self.ctx.db.update("channels", cid, {"name": me["name"], "handle": me["handle"], "status": "connected", "error": None})
        return self.channel(cid)

    # ------------------------------------------------------------------ jobs: reading
    def job(self, jid: str) -> dict:
        j = self.ctx.db.one("SELECT * FROM publish_jobs WHERE id = ?", (jid,))
        if j is None:
            raise NotFound("This post doesn't exist any more")
        return j

    def update(self, jid: str, **vals) -> None:
        self.ctx.db.update("publish_jobs", jid, vals)

    def jobs(self, *, campaign_id: str | None = None, clip_id: str | None = None, active: bool = False, limit: int = 200) -> list[dict]:
        where, args = [], []
        if campaign_id:
            where.append("p.campaign_id = ?")
            args.append(campaign_id)
        if clip_id:
            where.append("j.clip_id = ?")
            args.append(clip_id)
        if active:
            where.append(f"j.state IN {_in((*LIVE_STATES, 'failed'))}")
        rows = self.ctx.db.query(
            "SELECT j.*, c.title AS clip_title, c.project_id, p.campaign_id, ch.status AS channel_status FROM publish_jobs j JOIN clips c ON c.id = j.clip_id JOIN projects p ON p.id = c.project_id "
            "LEFT JOIN channels ch ON ch.id = j.channel_id "
            # only a clip's latest job matters to the screens
            "WHERE j.rowid = (SELECT MAX(x.rowid) FROM publish_jobs x WHERE x.clip_id = j.clip_id AND x.platform = j.platform)"
            + "".join(f" AND {w}" for w in where) + " ORDER BY j.created_at DESC, j.position LIMIT ?",
            (*args, limit),
        )
        return [self.public(r) for r in rows]

    def public(self, j: dict) -> dict:
        keep = ("id", "batch_id", "position", "mode", "clip_id", "clip_title", "project_id", "campaign_id", "channel_id", "channel_name", "channel_status", "platform", "title", "visibility", "publish_at", "state", "progress", "code", "error", "video_id", "url", "created_at", "started_at", "finished_at", "updated_at")
        out = {k: j.get(k) for k in keep}
        out["studio_url"] = youtube.studio_url(j["video_id"]) if j.get("video_id") else None
        out["can_retry"] = j["state"] == "failed" and not j.get("video_id")
        out["can_check"] = j["state"] == "check" and bool(j.get("session_url"))  # YouTube can be asked again
        return out

    def status(self) -> dict:
        counts = {r["state"]: r["n"] for r in self.ctx.db.query(f"SELECT state, COUNT(*) AS n FROM publish_jobs WHERE state IN {_in((*LIVE_STATES, 'failed'))} GROUP BY state")}
        chans = []
        for ch in self.channels():
            n = {r["state"]: r["n"] for r in self.ctx.db.query(f"SELECT state, COUNT(*) AS n FROM publish_jobs WHERE channel_id = ? AND state IN {_in(LIVE_STATES)} GROUP BY state", (ch["id"],))}
            chans.append({k: ch[k] for k in ("id", "platform", "name", "handle", "status", "error", "created_at")} | {"waiting": n.get("waiting", 0), "scheduled": n.get("scheduled", 0), "uploading": n.get("uploading", 0), "today": len(self.taken_today(ch["id"]))})
        s = self.ctx.settings.get()
        return {"client": self.client_hint(), "redirect_port": self.ctx.env.port, "channels": chans, "paused": self.paused, "counts": counts, "parallel": s.publish_parallel, "daily_cap": s.publish_daily_cap, "categories": rules.CATEGORIES}

    # ------------------------------------------------------------------ jobs: timing
    def taken(self, channel_id: str, *, skip: str | None = None) -> list[float]:
        """When this channel's posts go (or went) out, from the start of today on."""
        day0 = time.mktime(time.localtime()[:3] + (0, 0, 0, 0, 0, -1))
        rows = self.ctx.db.query(
            f"SELECT id, publish_at, state, finished_at FROM publish_jobs WHERE channel_id = ? AND (state IN {_in(LIVE_STATES)} OR (state = 'posted' AND finished_at >= ?))", (channel_id, day0)
        )
        times = []
        for r in rows:
            if r["id"] == skip or (r["state"] == "uploaded"):  # not going public by itself
                continue
            t = r["publish_at"] or r["finished_at"] or time.time()
            if t >= day0:
                times.append(t)
        return times

    def taken_today(self, channel_id: str) -> list[float]:
        today = rules._day(time.time())
        return [t for t in self.taken(channel_id) if rules._day(t) == today]

    def plan(self, channel_id: str, n: int, *, start: float | None, gap_minutes: int, window: tuple[int, int] | None, daily_cap: int | None) -> list[float | None]:
        """Going-public times for a spaced batch. The first is ``None`` (as soon as it is uploaded) when it starts now."""
        cap = min(daily_cap or 50, self.ctx.settings.get().publish_daily_cap)
        now = time.time()
        if start is not None:
            start = max(start, now + rules.MIN_LEAD + 60)
        times = rules.plan_times(n, start=start or now, gap=gap_minutes * 60, window=window, daily_cap=cap, taken=self.taken(channel_id), now=now)
        # YouTube's own scheduler needs a little notice; whole minutes read better too
        out: list[float | None] = []
        for k, t in enumerate(times):
            if k == 0 and start is None and t - now < 60:
                out.append(None)
            else:
                out.append(float(int(max(t, now + rules.MIN_LEAD + 60) + 59) // 60 * 60))
        return out

    def check_time(self, t: float | None) -> float | None:
        if t is None:
            return None
        now = time.time()
        if t < now + rules.MIN_LEAD - 30:
            raise InvalidInput("Pick a time at least 5 minutes from now.")
        if t > now + rules.MAX_AHEAD:
            raise InvalidInput("Pick a time within the next 6 months.")
        return float(t)

    def _check_cap(self, channel_id: str, times: list[float | None], *, skip: str | None = None) -> None:
        cap = self.ctx.settings.get().publish_daily_cap
        days: dict[str, int] = {}
        for t in [*self.taken(channel_id, skip=skip), *[x if x is not None else time.time() for x in times]]:
            days[rules._day(t)] = days.get(rules._day(t), 0) + 1
        for t in times:
            d = rules._day(t if t is not None else time.time())
            if days[d] > cap:
                raise InvalidInput(f"That makes {days[d]} posts on {d} for this channel; your daily limit is {cap} (Settings → Posting). Space them out or raise the limit.")

    # ------------------------------------------------------------------ jobs: creating
    def prepare(self, clip_ids: list[str]) -> list[dict]:
        """What the confirm dialog shows for each clip."""
        db = self.ctx.db
        out = []
        for cid in dict.fromkeys(clip_ids):
            clip = db.one("SELECT * FROM clips WHERE id = ?", (cid,))
            if clip is None:
                continue
            project = db.one("SELECT * FROM projects WHERE id = ?", (clip["project_id"],))
            r = rules.review(self.ctx, clip, project)
            problems = list(r["problems"])
            warnings = list(r["warnings"])
            live = db.one(f"SELECT state FROM publish_jobs WHERE clip_id = ? AND platform = ? AND state IN {_in(LIVE_STATES)}", (cid, PLATFORM))
            if live:
                problems.append("It is already being posted to YouTube.")
            before = db.one("SELECT url, channel_name FROM publish_jobs WHERE clip_id = ? AND platform = ? AND video_id IS NOT NULL ORDER BY rowid DESC LIMIT 1", (cid, PLATFORM))
            if before and not live:
                warnings.append(f"This clip was uploaded to {before['channel_name']} before ({before['url']}). Posting it again makes a second video.")
            brief = r["brief"]
            out.append({
                "clip_id": cid, "name": clip["title"] or "Untitled clip", "project_id": project["id"], "score": clip["score"], "updated_at": clip["updated_at"],
                "duration": (clip["analysis"] or {}).get("output_duration") or clip["end"] - clip["start"],
                "ok": not problems, "problems": problems, "warnings": warnings, "manual": r["manual"],
                "title": r["title"], "description": r["description"], "campaign": {"id": r["campaign"]["id"], "name": r["campaign"]["name"]} if r["campaign"] else None,
                "defaults": brief.youtube.model_dump() if brief else None, "disclosure": bool(brief and brief.disclosure.text),
            })
        return out

    def create(self, body: dict) -> list[dict]:
        """Queue a confirmed batch. All or nothing: every clip is checked before anything is stored."""
        items = body["items"]
        if len({i["clip_id"] for i in items}) != len(items):
            raise InvalidInput("The same clip is in this batch twice.")
        db = self.ctx.db
        with self.lock:
            ch = self.channel(body["channel_id"])
            if ch["status"] != "connected":
                raise InvalidInput(f"Reconnect {ch['name']} first (Settings → Posting).")
            if body["visibility"] != "public" and any(i.get("publish_at") for i in items):
                raise InvalidInput("A scheduled clip goes public at its time. Choose Public, or post it now.")
            times = [self.check_time(i.get("publish_at")) for i in items]
            self._check_cap(ch["id"], times)
            rows = []
            now = time.time()
            batch = new_id()
            for pos, (i, t) in enumerate(zip(items, times)):
                clip = db.one("SELECT * FROM clips WHERE id = ?", (i["clip_id"],))
                if clip is None:
                    raise InvalidInput("One of the clips was deleted. Close this and try again.")
                project = db.one("SELECT * FROM projects WHERE id = ?", (clip["project_id"],))
                r = rules.review(self.ctx, clip, project)
                title, desc = i["title"].strip(), i["description"].strip()
                bad = r["problems"] + rules.text_problems(title, desc) + self._missing_required(r["brief"], title, desc)
                if bad:
                    raise InvalidInput(f"“{clip['title'] or 'Untitled clip'}”: {bad[0]}")
                if db.one(f"SELECT 1 FROM publish_jobs WHERE clip_id = ? AND platform = ? AND state IN {_in(LIVE_STATES)}", (clip["id"], PLATFORM)):
                    raise InvalidInput(f"“{clip['title'] or 'Untitled clip'}” is already being posted to YouTube.")
                size, mtime = youtube.file_facts(Path(clip["render_path"]))
                rows.append({
                    "id": new_id(), "batch_id": batch, "position": pos, "mode": body["mode"], "clip_id": clip["id"], "channel_id": ch["id"], "channel_name": ch["name"],
                    "platform": PLATFORM, "title": title, "description": desc, "tags": r["tags"], "category": body["category"], "visibility": body["visibility"],
                    "made_for_kids": int(body["made_for_kids"]), "paid_promotion": int(body["paid_promotion"]), "synthetic": int(body["synthetic"]),
                    "publish_at": t, "state": "waiting", "file_path": clip["render_path"], "file_size": size, "file_mtime": mtime, "created_at": now, "updated_at": now,
                })
            try:
                with db.tx():
                    for row in rows:
                        db.insert("publish_jobs", row)
            except sqlite3.IntegrityError as e:
                raise InvalidInput("One of these clips is already being posted to YouTube.") from e
        self.wake.set()
        ids = {r["id"] for r in rows}
        return [j for j in self.jobs(limit=1000) if j["id"] in ids]

    @staticmethod
    def _missing_required(brief, title: str, description: str) -> list[str]:
        """The text can be edited while confirming: what the brand requires must still be there, and nothing it bans."""
        if brief is None:
            return []
        low = description.lower()
        need = [t for t in (*brief.required_hashtags, *brief.required_mentions) if t.lower() not in low]
        if brief.required_caption_text.strip() and brief.required_caption_text.strip() not in description:
            need.append("the required caption text")
        if brief.disclosure.text and brief.disclosure.in_caption and brief.disclosure.text not in description:
            need.append(brief.disclosure.text)
        out = [f"The description is missing what the campaign requires: {', '.join(need)}."] if need else []
        both = f"{title}\n{description}".lower()
        hits = [k for k in brief.banned_keywords if k.strip() and re.search(r"(?<!\w)" + re.escape(k.strip().lower()) + r"(?!\w)", both)]
        if hits:
            out.append(f"The title or description mentions something the campaign bans: {', '.join(hits[:4])}.")
        return out

    # ------------------------------------------------------------------ jobs: changing
    def _posted(self, j: dict, at: float | None = None) -> None:
        """It is public: record it, and mark the clip as posted with its link."""
        at = at or time.time()
        self.update(j["id"], state="posted", visibility="public", progress=1.0, finished_at=at, code=None, error=None, session_url=None)
        if self.ctx.db.one("SELECT 1 FROM clips WHERE id = ?", (j["clip_id"],)):
            posting.mark(self.ctx.db, j["clip_id"], j["platform"], j["url"] or (youtube.watch_url(j["video_id"]) if j["video_id"] else None), at=at)

    def cancel(self, jid: str) -> dict:
        with self.lock:
            j = self.job(jid)
            if j["state"] == "waiting" and not j["final_sent"]:
                self.update(jid, state="cancelled", code=None, error=None, finished_at=time.time())
                return self.job(jid)
            if j["state"] == "uploading":
                if j["final_sent"]:
                    raise InvalidInput("The upload is finishing: it's too late to cancel. Make the video private on YouTube if you don't want it.")
                ev = self.cancels.get(jid)
                if ev:
                    ev.set()
                return self.job(jid)
        if j["state"] == "scheduled":
            self._change(j, "private", None, state="uploaded", visibility="private", publish_at=None, error="Schedule cancelled: it stays private on YouTube.")
            return self.job(jid)
        if j["state"] == "waiting":
            raise InvalidInput("The upload was already finishing: it continues as soon as YouTube can be reached.")
        raise InvalidInput("There's nothing to cancel: it isn't waiting, uploading or scheduled.")

    def _change(self, j: dict, privacy: str, go_public_at: float | None, /, **vals) -> None:
        """Change a video that is already on YouTube, then record it."""
        with self.yt(j["channel_id"]) as yt:
            cur = yt.videos([j["video_id"]]).get(j["video_id"])
            if cur is None:
                self.update(j["id"], state="failed", code="gone", error="The video isn't on YouTube any more.", finished_at=time.time())
                raise InvalidInput("The video isn't on YouTube any more.")
            if cur["status"].get("privacyStatus") == "public" and j["state"] == "scheduled":
                self._posted(j, j["publish_at"])
                raise InvalidInput("It already went public.")
            yt.set_status(j["video_id"], privacy, go_public_at)
        self.update(j["id"], code=None, **({"error": None} | vals))

    def _not_expired(self, j: dict) -> None:
        if self.channel(j["channel_id"])["status"] != "connected":
            raise InvalidInput(f"Reconnect {j['channel_name']} first (Settings → Posting).")

    def make_public(self, jid: str) -> dict:
        j = self.job(jid)
        if j["state"] not in ("uploaded", "scheduled"):
            raise InvalidInput("Only a video that is on YouTube and not public yet can be made public.")
        self._not_expired(j)
        if j["code"] == "paid":
            self._recheck_paid(j)
        self._change(j, "public", None)
        self._posted(self.job(jid))
        return self.job(jid)

    def _recheck_paid(self, j: dict) -> None:
        with self.yt(j["channel_id"]) as yt:
            got = yt._json("GET", f"{youtube.API}/videos", params={"part": "paidProductPlacementDetails", "id": j["video_id"]}).get("items") or []
        if not got or not (got[0].get("paidProductPlacementDetails") or {}).get("hasPaidProductPlacement"):
            raise InvalidInput("YouTube still has no paid-promotion label on this video. Tick it in YouTube Studio (Open in Studio), then try again.")

    def reschedule(self, jid: str, publish_at: float) -> dict:
        t = self.check_time(publish_at)
        with self.lock:
            j = self.job(jid)
            self._not_expired(j)
            self._check_cap(j["channel_id"], [t], skip=jid)
            if j["state"] == "waiting":
                if j["final_sent"]:
                    raise InvalidInput("The upload was already finishing: wait for it, then change its time.")
                # a begun upload carries its old time: start it again (an unfinished one makes no video)
                self.update(jid, publish_at=t, visibility="public", error=None, code=None, session_url=None, progress=0)
                return self.job(jid)
        if j["state"] not in ("scheduled", "uploaded"):
            raise InvalidInput("Only a clip that is waiting, scheduled or private on YouTube can get a new time.")
        if j["code"] == "paid":
            self._recheck_paid(j)
        self._change(j, "private", t, state="scheduled", visibility="public", publish_at=t)
        return self.job(jid)

    def retry(self, jid: str, publish_at: float | None) -> dict:
        t = self.check_time(publish_at)
        with self.lock:
            j = self.job(jid)
            if j["state"] == "check" and j["session_url"]:  # ask YouTube again how far it got
                self._not_expired(j)
                self.update(jid, state="waiting", code=None, error=None)
                self.wake.set()
                return self.job(jid)
            if j["state"] != "failed" or j["video_id"]:
                raise InvalidInput("Only a failed upload can be tried again.")
            self._not_expired(j)
            self._check_cap(j["channel_id"], [t], skip=jid)
            # an unfinished upload keeps its file (it must continue with the same bytes) — unless the time changes:
            # the old one was sent when it began, so it starts again (an unfinished upload makes no video)
            if not j["session_url"] or t != j["publish_at"]:
                clip = self.ctx.db.one("SELECT * FROM clips WHERE id = ?", (j["clip_id"],))
                project = self.ctx.db.one("SELECT * FROM projects WHERE id = ?", (clip["project_id"],))
                bad = rules.review(self.ctx, clip, project)["problems"]
                if bad:
                    raise InvalidInput(bad[0])
                size, mtime = youtube.file_facts(Path(clip["render_path"]))
                self.update(jid, file_path=clip["render_path"], file_size=size, file_mtime=mtime, session_url=None, final_sent=0)
            try:
                self.update(jid, state="waiting", publish_at=t, visibility="public" if t else j["visibility"], code=None, error=None, finished_at=None, progress=0)
            except sqlite3.IntegrityError as e:
                raise InvalidInput("This clip is already being posted to YouTube.") from e
        self.wake.set()
        return self.job(jid)

    def resolve(self, jid: str, url: str | None) -> dict:
        """The person looked on YouTube after a lost answer: it is there (its link), or it isn't (upload again)."""
        with self.lock:
            j = self.job(jid)
            if j["state"] != "check":
                raise InvalidInput("This post doesn't need checking.")
            if url is None:
                self.update(jid, state="failed", code="lost", error="You said it isn't on YouTube. Press Retry to upload it.", session_url=None, final_sent=0)
                return self.job(jid)
        m = re.search(r"(?:youtu\.be/|/shorts/|[?&]v=|/video/)([\w-]{11})", url)
        if not m:
            raise InvalidInput("Paste the video's YouTube link.")
        vid = m.group(1)
        if self.ctx.db.one("SELECT 1 FROM publish_jobs WHERE video_id = ? AND id != ?", (vid, jid)):
            raise InvalidInput("That link belongs to another clip.")
        with self.yt(j["channel_id"]) as yt:
            v = yt.videos([vid], "status,snippet").get(vid)
        if v is None:
            raise InvalidInput("YouTube has no video with that link on this login.")
        if (v.get("snippet") or {}).get("channelId") != self.channel(j["channel_id"])["external_id"]:
            raise InvalidInput(f"That video isn't on {j['channel_name']}. Paste the link of the video from that channel.")
        self.settle(j | {"video_id": vid}, v)
        return self.job(jid)

    def dismiss(self, jid: str) -> dict:
        """Take it off the list. The video (if any) stays on YouTube as it is. On a disconnected channel nothing
        can be checked or changed any more, so a scheduled or unfinished post can be taken off too."""
        with self.lock:
            j = self.job(jid)
            gone = self.channel(j["channel_id"])["status"] == "disconnected"
            if j["state"] not in ("failed", "uploaded") and not (gone and j["state"] in ("waiting", "scheduled", "check")):
                raise InvalidInput("Only a failed post, or a video left private on YouTube, can be removed from the list.")
            self.update(jid, state="cancelled", finished_at=time.time())
        return self.job(jid)

    def settle(self, j: dict, video: dict) -> None:
        """Record where an uploaded video stands, from what YouTube says about it."""
        st = video.get("status") or {}
        vid = video.get("id") or j["video_id"]
        base = {"video_id": vid, "url": youtube.watch_url(vid), "session_url": None, "progress": 1.0, "checked_at": time.time()}
        self.update(j["id"], **base)
        j = j | base
        up = st.get("uploadStatus")
        if up in ("rejected", "failed", "deleted"):
            why = st.get("rejectionReason") or st.get("failureReason") or up
            self.update(j["id"], state="failed", code="rejected", error=f"YouTube rejected the video ({why}). Open it in YouTube Studio for details.", finished_at=time.time())
        elif st.get("privacyStatus") == "public":
            self._posted(j, j["publish_at"] if j["publish_at"] and j["publish_at"] <= time.time() else None)
        elif st.get("publishAt") and j["publish_at"]:
            self.update(j["id"], state="scheduled", finished_at=time.time(), code=None, error=None)
        else:
            note = None
            if j["publish_at"] or j["visibility"] == "public":
                note = "YouTube kept this video private. Open it in YouTube Studio to see why, or press Make public."
            self.update(j["id"], state="uploaded", finished_at=time.time(), code="private" if note else None, error=note)
