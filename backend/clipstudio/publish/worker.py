"""The upload threads (network work, so separate from the one-at-a-time render worker) and the went-live check."""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path

from ..campaigns import posting
from . import rules, youtube
from .service import CHANGED, Publisher
from .youtube import LoginExpired, NetworkError, SessionGone, YouTubeError

log = logging.getLogger(__name__)
TICK = 2.0
CHECK_EVERY = 60.0
LATE = 15 * 60  # still not public this long after its time: say so
MISSED = 60  # fewer than this many seconds to its time: too late to begin
BACKOFF = (2, 5, 15, 30, 60)  # quick retries inside one try
RETRY_AFTER = (60, 120, 300)  # then, while YouTube stays unreachable, the whole queue waits this long
SERVER_TRIES = 5  # an upload Google keeps answering with its own error is given up after this many rounds


class Stopped(Exception):
    """The app is closing: the job goes back to waiting and continues next time."""


class CancelledByUser(Exception):
    pass


class PublishWorker:
    def __init__(self, pub: Publisher) -> None:
        self.pub = pub
        self.stop_event = threading.Event()
        self._threads: dict[str, threading.Thread] = {}
        self._rounds: dict[str, int] = {}  # job → rounds lost to network trouble
        self._main: threading.Thread | None = None
        self._checker: threading.Thread | None = None

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        self.recover()
        self._main = threading.Thread(target=self._loop, name="clipstudio-publish", daemon=True)
        self._checker = threading.Thread(target=self._check_loop, name="clipstudio-publish-check", daemon=True)
        self._main.start()
        self._checker.start()

    def stop(self, timeout: float = 6.0) -> None:
        self.stop_event.set()
        self.pub.wake.set()
        end = time.time() + timeout
        for t in [self._main, self._checker, *self._threads.values()]:
            if t:
                t.join(max(0.1, end - time.time()))

    def recover(self) -> None:
        self.pub.ctx.db.execute("UPDATE publish_jobs SET state = 'waiting', updated_at = ? WHERE state = 'uploading'", (time.time(),))

    # ------------------------------------------------------------------ choosing
    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                while self._start_one():
                    pass
            except Exception:
                if not self.stop_event.is_set():
                    log.exception("Posting queue failed")
            self.pub.wake.wait(TICK)
            self.pub.wake.clear()

    def next_job(self) -> dict | None:
        """The next job to upload. Jobs whose channel needs reconnecting wait; a "one after another" job waits
        for the ones before it in its batch (a failed one doesn't hold up the rest)."""
        return self.pub.ctx.db.one(
            "SELECT j.* FROM publish_jobs j JOIN channels ch ON ch.id = j.channel_id AND ch.status = 'connected' WHERE j.state = 'waiting' "
            "AND NOT (j.mode = 'sequence' AND EXISTS (SELECT 1 FROM publish_jobs b WHERE b.batch_id = j.batch_id AND b.position < j.position AND b.state IN ('waiting','uploading'))) "
            "ORDER BY COALESCE(j.publish_at, 0), j.created_at, j.position LIMIT 1"
        )

    def _start_one(self) -> bool:
        pub = self.pub
        with pub.lock:
            self._threads = {k: t for k, t in self._threads.items() if t.is_alive()}
            if self.stop_event.is_set() or pub.paused or pub.held() or len(self._threads) >= pub.ctx.settings.get().publish_parallel:
                return False
            job = self.next_job()
            if job is None or job["id"] in self._threads:
                return False
            pub.update(job["id"], state="uploading", started_at=time.time(), code=None, error=None)
            pub.cancels[job["id"]] = threading.Event()
            t = threading.Thread(target=self._run, args=(job["id"],), name=f"publish-{job['id']}", daemon=True)
            self._threads[job["id"]] = t
            t.start()
        return True

    # ------------------------------------------------------------------ one job
    def _run(self, jid: str) -> None:
        pub = self.pub
        try:
            self.run_job(jid)
        except Stopped:
            self._set(jid, state="waiting")
        except LoginExpired as e:
            # the channel is marked expired: the job waits for the reconnect and then continues
            pub.ctx.db.execute("UPDATE channels SET status = 'expired', error = ?, updated_at = ? WHERE id = (SELECT channel_id FROM publish_jobs WHERE id = ?) AND status = 'connected'", (str(e), time.time(), jid))
            self._set(jid, state="waiting", code="login", error=str(e))
        except YouTubeError as e:
            if isinstance(e, NetworkError):
                self._network_trouble(jid, e)
            elif e.code == "quota":  # every other upload would hit the same limit: all of them wait
                pub.pause(f"{e} Posting is paused; press Resume when you want to continue.")
                self._set(jid, state="waiting", code="quota", error=str(e), session_url=None, final_sent=0, progress=0)
            else:  # a clear refusal: no video was made, and the upload session is spent
                self._set(jid, state="failed", code=e.code, error=str(e), session_url=None, final_sent=0, finished_at=time.time())
        except Exception as e:
            if self.stop_event.is_set():
                return  # closing: the job is picked up again at the next start
            log.exception("Posting job %s crashed", jid)
            self._give_up(jid, "crash", f"Unexpected error: {e.__class__.__name__}: {e}"[:300])
        finally:
            pub.cancels.pop(jid, None)
            pub.wake.set()

    def _set(self, jid: str, **vals) -> None:
        try:
            self.pub.update(jid, **vals)
        except Exception:  # the database is closed while shutting down
            if not self.stop_event.is_set():
                raise

    def _network_trouble(self, jid: str, e: NetworkError) -> None:
        """The job keeps its place (and its unfinished upload) and the queue tries again later, so being offline
        doesn't fail everything. Only an upload Google itself keeps refusing is given up."""
        j = self.pub.job(jid)
        rounds = self._rounds.get(jid, 0) + 1
        if j["video_id"] or (e.server and rounds >= SERVER_TRIES):
            self._rounds.pop(jid, None)
            self._give_up(jid, "network", str(e))
            return
        self._rounds[jid] = rounds
        self.pub.hold(RETRY_AFTER[min(rounds, len(RETRY_AFTER)) - 1], str(e))
        self._set(jid, state="waiting", code="network", error=f"{e} It keeps its place and is tried again by itself.")

    def _reached(self, jid: str) -> None:
        """An upload is getting through again: no need to wait any longer."""
        if self._rounds.pop(jid, None):
            self.pub.release_hold()

    def _give_up(self, jid: str, code: str, msg: str) -> None:
        """Stop trying. If the last bytes already went out the video may exist, so it isn't simply "failed"."""
        j = self.pub.job(jid)
        if j["final_sent"] and not j["video_id"]:
            self._set(jid, state="check", code="check", error=f"{msg} The last part had been sent, so the video may be on YouTube. Press Check again.", finished_at=time.time())
        elif j["video_id"]:  # it is on YouTube: only a later step failed
            self._set(jid, state="uploaded", code="private", error=f"Uploaded, but: {msg}", finished_at=time.time())
        else:
            self._fail(jid, code, msg)

    def _fail(self, jid: str, code: str, msg: str) -> None:
        self._set(jid, state="failed", code=code, error=msg, finished_at=time.time())

    def run_job(self, jid: str) -> None:
        try:
            self._post(jid)
        except CancelledByUser:  # pressed while checking, waiting for the network or sending
            self._cancelled(jid)

    def _cancelled(self, jid: str) -> None:
        j = self.pub.job(jid)
        if j["session_url"]:
            try:
                with self.pub.yt(j["channel_id"]) as yt:
                    yt.drop_upload(j["session_url"])
            except YouTubeError:  # it expires by itself, and an unfinished upload makes no video
                pass
        self._rounds.pop(jid, None)
        self._set(jid, state="cancelled", error=None, code=None, session_url=None, progress=0, finished_at=time.time())

    def _post(self, jid: str) -> None:
        pub = self.pub
        db = pub.ctx.db
        j = pub.job(jid)
        size = j["file_size"]
        with pub.yt(j["channel_id"]) as yt:
            offset = 0
            if j["session_url"]:  # an earlier attempt: first find out how far it got (it may even be finished)
                try:
                    offset, video = self._retry(jid, lambda: yt.upload_status(j["session_url"], size))
                    if video is not None:
                        self._finish(jid, yt, video)
                        return
                except SessionGone:
                    if j["final_sent"]:
                        self._set(jid, state="check", code="check", error="The connection dropped right at the end, so it's unclear whether YouTube got this video. Look on your channel before uploading it again.", session_url=None)
                        return
                    self._set(jid, session_url=None)
                    j["session_url"], offset = None, 0

            # everything is checked again now: hours may have passed since it was queued
            clip = db.one("SELECT * FROM clips WHERE id = ?", (j["clip_id"],))
            if clip is None:
                return
            if "shorts" in posting.posted_map(db, [clip["id"]]).get(clip["id"], {}):
                self._drop(yt, jid, j)
                self._set(jid, state="cancelled", error="You marked it as posted.", finished_at=time.time())
                return
            project = db.one("SELECT * FROM projects WHERE id = ?", (clip["project_id"],))
            problems = rules.review(pub.ctx, clip, project)["problems"]
            path = Path(j["file_path"])
            if not problems and (not path.exists() or youtube.file_facts(path) != (j["file_size"], j["file_mtime"])):
                problems = ["its video was rendered again. Press Retry to post the new one."]
            if problems:
                self._drop(yt, jid, j)
                self._fail(jid, "changed", CHANGED + problems[0])
                return
            if j["publish_at"] and j["publish_at"] - time.time() < MISSED:
                self._drop(yt, jid, j)
                self._fail(jid, "missed", "Its time passed before it could be uploaded. Pick a new time or post it now.")
                return

            hold = bool(j["paid_promotion"]) and not j["publish_at"] and j["visibility"] != "private"
            with path.open("rb") as f:  # stays readable (same bytes) even if a new render replaces the file
                session = j["session_url"]
                restarts = 0
                while True:
                    self._check_stop(jid)
                    if session is None:
                        session = self._retry(jid, lambda: yt.start_upload(youtube.video_meta(j, hold_private=hold), size))
                        self._set(jid, session_url=session, final_sent=0)
                        offset = 0
                    try:
                        video = self._send_file(jid, yt, session, f, offset, size)
                        break
                    except SessionGone:
                        if pub.job(jid)["final_sent"]:
                            self._set(jid, state="check", code="check", error="The connection dropped right at the end, so it's unclear whether YouTube got this video. Look on your channel before uploading it again.", session_url=None)
                            return
                        restarts += 1
                        if restarts > 2:
                            raise YouTubeError("YouTube kept dropping the upload. Try again later.", "network") from None
                        session = None
                        self._set(jid, session_url=None, progress=0)
            self._finish(jid, yt, video)

    def _drop(self, yt, jid: str, j: dict) -> None:
        if j["session_url"]:
            yt.drop_upload(j["session_url"])
            self._set(jid, session_url=None, progress=0)

    def _send_file(self, jid: str, yt, session: str, f, offset: int, size: int) -> dict:
        stalls = 0  # failures in a row that moved nothing
        while True:
            self._check_stop(jid)
            if size - offset <= youtube.CHUNK:
                with self.pub.lock:  # from here a cancel comes too late (and is told so)
                    self._check_stop(jid)
                    self._set(jid, final_sent=1)
            before = offset
            try:
                offset, video = yt.upload_chunk(session, f, offset, size)
            except NetworkError as e:
                # unknown how much arrived: ask, then continue from there
                offset, video = self._retry(jid, lambda: yt.upload_status(session, size), wait_first=True)
                if video is None and offset <= before:
                    stalls += 1
                    if stalls > len(BACKOFF):
                        raise e
            if video is not None:
                return video
            if offset > before:
                stalls = 0
                self._reached(jid)
            self._set(jid, progress=min(0.99, offset / max(1, size)))

    def _check_stop(self, jid: str) -> None:
        if self.stop_event.is_set():
            raise Stopped()
        ev = self.pub.cancels.get(jid)
        if ev and ev.is_set() and not self.pub.job(jid)["final_sent"]:
            raise CancelledByUser()

    def _retry(self, jid: str, fn, wait_first: bool = False):
        """Run ``fn`` through short network problems. Safe to repeat: it never creates a second video."""
        for k in range(len(BACKOFF) + 1):
            if wait_first or k:
                self._wait(jid, BACKOFF[min(k, len(BACKOFF) - 1)])
            try:
                return fn()
            except NetworkError:
                if k == len(BACKOFF):
                    raise
        raise NetworkError()

    def _wait(self, jid: str, seconds: float) -> None:
        """Sleep that ends at once when the app closes or the person presses Cancel."""
        end = time.monotonic() + seconds
        while True:
            self._check_stop(jid)
            left = end - time.monotonic()
            if left <= 0:
                return
            self.stop_event.wait(min(0.5, left))

    def _finish(self, jid: str, yt, video: dict) -> None:
        self._reached(jid)
        pub = self.pub
        vid = video["id"]
        # first of all remember that it exists: whatever happens next, it is never uploaded again
        self._set(jid, video_id=vid, url=youtube.watch_url(vid), session_url=None, progress=1.0)
        j = pub.job(jid)
        if j["paid_promotion"]:
            confirmed = bool((video.get("paidProductPlacementDetails") or {}).get("hasPaidProductPlacement"))
            if not confirmed:
                note = "YouTube didn't record the paid-promotion label, so the video stays private. Tick it in YouTube Studio, then press Make public."
                try:
                    if j["publish_at"]:
                        yt.set_status(vid, "private")
                except YouTubeError as e:
                    log.warning("Couldn't unschedule %s: %s", vid, e)
                    note = "YouTube didn't record the paid-promotion label and the schedule couldn't be cancelled. Fix it in YouTube Studio before it goes public."
                    self._set(jid, state="scheduled", code="paid", error=note, finished_at=time.time())
                    return
                self._set(jid, state="uploaded", visibility="private", publish_at=None, code="paid", error=note, finished_at=time.time())
                return
            if not j["publish_at"] and j["visibility"] != "private":
                try:
                    video["status"] = yt.set_status(vid, j["visibility"])
                except YouTubeError as e:
                    self._set(jid, state="uploaded", code="private", error=f"Uploaded, but it is still private: {e}", finished_at=time.time())
                    return
        if j["publish_at"] and not (video.get("status") or {}).get("publishAt"):
            try:  # make sure before saying it isn't scheduled
                video = yt.videos([vid]).get(vid) or video
            except YouTubeError:
                pass
        pub.settle(j, video)

    # ------------------------------------------------------------------ did it go live?
    def _check_loop(self) -> None:
        while not self.stop_event.wait(CHECK_EVERY):
            try:
                self.check_live()
            except Exception:
                if not self.stop_event.is_set():
                    log.exception("Posting check failed")

    def due_checks(self) -> list[dict]:
        now = time.time()
        return self.pub.ctx.db.query(
            "SELECT j.* FROM publish_jobs j JOIN channels ch ON ch.id = j.channel_id AND ch.status = 'connected' WHERE j.video_id IS NOT NULL AND ("
            "(j.state = 'scheduled' AND j.publish_at <= ? AND COALESCE(j.checked_at, 0) < ?) "  # its time has come
            "OR (j.state IN ('scheduled','uploaded') AND COALESCE(j.checked_at, 0) < ?) "  # changed in YouTube Studio?
            "OR (j.state = 'posted' AND j.finished_at > ? AND COALESCE(j.checked_at, 0) < ?)) LIMIT 200",  # rejected afterwards?
            (now - 45, now - 50, now - 1800, now - 2 * 86400, now - 3600),
        )

    def check_live(self) -> None:
        by_channel: dict[str, list[dict]] = {}
        for j in self.due_checks():
            by_channel.setdefault(j["channel_id"], []).append(j)
        for cid, jobs in by_channel.items():
            try:
                with self.pub.yt(cid) as yt:
                    found = yt.videos([j["video_id"] for j in jobs])
            except YouTubeError as e:
                log.info("Posting check for %s skipped: %s", cid, e)
                continue
            for j in jobs:
                self._apply_check(j, found.get(j["video_id"]))

    def _apply_check(self, j: dict, v: dict | None) -> None:
        pub = self.pub
        with pub.lock:
            cur = pub.ctx.db.one("SELECT * FROM publish_jobs WHERE id = ?", (j["id"],))
            if cur is None or cur["state"] != j["state"] or cur["publish_at"] != j["publish_at"]:
                return  # changed meanwhile
            now = time.time()
            pub.update(j["id"], checked_at=now)
            st = (v or {}).get("status") or {}
            if j["state"] == "posted":
                if v is None or st.get("uploadStatus") in ("rejected", "failed", "deleted"):
                    pub.update(j["id"], code="removed", error="YouTube removed or rejected this video after it was posted." if v else "This video isn't on YouTube any more.")
                return
            if v is None:
                pub.update(j["id"], state="failed", code="gone", error="The video isn't on YouTube any more.", finished_at=now)
            elif st.get("uploadStatus") in ("rejected", "failed", "deleted") or st.get("privacyStatus") == "public":
                pub.settle(j, v)
            elif j["state"] == "scheduled":
                if not st.get("publishAt") and now < (j["publish_at"] or 0):
                    pub.update(j["id"], state="uploaded", publish_at=None, visibility="private", code="private", error="The schedule was removed on YouTube: it stays private.")
                elif now > (j["publish_at"] or 0) + LATE:
                    pub.update(j["id"], state="uploaded", publish_at=None, code="late", error="YouTube didn't make it public at its time. Open it in YouTube Studio to see why, or press Make public.")
            elif st.get("publishAt"):  # scheduled by hand in YouTube Studio: leave it, it's picked up when it goes public
                return
