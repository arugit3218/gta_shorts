"""Automatic posting, against a fake YouTube (no network, no real video)."""

import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi.testclient import TestClient

from clipstudio.api.app import create_app
from clipstudio.campaigns import posting
from clipstudio.config import Env
from clipstudio.context import AppContext
from clipstudio.errors import InvalidInput
from clipstudio.publish import rules, worker, youtube
from clipstudio.publish.secrets import FileStore
from clipstudio.publish.service import Publisher
from clipstudio.publish.worker import PublishWorker

CID = "123-abc.apps.googleusercontent.com"


class FakeYouTube:
    """The upload protocol and the few video calls the app uses."""

    def __init__(self):
        self.videos: dict[str, dict] = {}
        self.sessions: dict[str, dict] = {}
        self.fail: list = []  # one entry per next PUT chunk: "drop" | "drop_after" | httpx.Response
        self.ignore_paid = False
        self.gone = False
        self.on_chunk = None
        self.inserts = 0

    def __call__(self, req: httpx.Request) -> httpx.Response:
        u = urlparse(str(req.url))
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        assert req.headers["authorization"] == "Bearer tok"
        if u.path == "/upload/youtube/v3/videos" and req.method == "POST":
            sid = f"s{len(self.sessions)}"
            self.sessions[sid] = {"meta": json.loads(req.content), "size": int(req.headers["x-upload-content-length"]), "data": b"", "video": None}
            return httpx.Response(200, headers={"location": f"https://www.googleapis.com/session/{sid}"})
        if u.path.startswith("/session/"):
            s = self.sessions.get(u.path.rsplit("/", 1)[1])
            if self.gone or s is None:
                return httpx.Response(404)
            if req.method == "DELETE":
                return httpx.Response(204)
            rng = req.headers["content-range"]
            if not rng.startswith("bytes */"):
                a = int(re.match(r"bytes (\d+)-", rng).group(1))
                act = self.fail.pop(0) if self.fail else None
                if self.on_chunk:
                    self.on_chunk()
                if isinstance(act, httpx.Response):
                    return act
                if act == "drop":
                    raise httpx.ReadError("lost")
                assert a == len(s["data"])
                s["data"] += req.content
                if len(s["data"]) == s["size"] and s["video"] is None:
                    self.inserts += 1
                    vid = f"vid{self.inserts:08d}"
                    m = s["meta"]
                    self.videos[vid] = {"id": vid, "snippet": m["snippet"] | {"channelId": "UC1"}, "status": {"uploadStatus": "uploaded"} | m["status"], "paidProductPlacementDetails": {} if self.ignore_paid else m["paidProductPlacementDetails"]}
                    s["video"] = vid
                if act == "drop_after":
                    raise httpx.ReadError("lost")
            if s["video"]:
                return httpx.Response(201, json=self.videos[s["video"]])
            return httpx.Response(308, headers={"range": f"bytes=0-{len(s['data']) - 1}"} if s["data"] else {})
        if u.path.endswith("/videos") and req.method == "GET":
            return httpx.Response(200, json={"items": [self.videos[i] for i in q["id"].split(",") if i in self.videos]})
        if u.path.endswith("/videos") and req.method == "PUT":
            b = json.loads(req.content)
            v = self.videos[b["id"]]
            v["status"] = {"uploadStatus": v["status"]["uploadStatus"]} | b["status"]
            return httpx.Response(200, json=v)
        if u.path.endswith("/channels"):
            return httpx.Response(200, json={"items": [{"id": "UC1", "snippet": {"title": "My Channel", "customUrl": "@mine"}}]})
        raise AssertionError(req.url)


@pytest.fixture
def env(tmp_path, monkeypatch):
    ctx = AppContext.create(Env(home=tmp_path / "home", frontend_dist=tmp_path / "nodist", secret_store="file"))
    pub = Publisher(ctx, FileStore(tmp_path / "s.json"))
    fake = FakeYouTube()
    monkeypatch.setattr(pub, "yt", lambda cid: youtube.YouTube(lambda force: "tok", httpx.Client(transport=httpx.MockTransport(fake))))
    monkeypatch.setattr(worker, "BACKOFF", (0, 0))
    monkeypatch.setattr("clipstudio.campaigns.service.compliance", lambda *a: {"checks": []})
    now = time.time()
    ctx.db.insert("projects", {"id": "p", "name": "P", "source_type": "upload", "created_at": now, "updated_at": now})
    ctx.db.insert("channels", {"id": "ch", "platform": "youtube", "external_id": "UC1", "name": "My Channel", "status": "connected", "created_at": now, "updated_at": now})
    for k in range(4):
        f = tmp_path / f"c{k}.mp4"
        f.write_bytes(bytes([k]) * 1000)
        ctx.db.insert("clips", {"id": f"c{k}", "project_id": "p", "rank": k, "start": 0, "end": 20, "score": 50, "title": f"Title {k}", "hook": "h", "status": "approved", "render_status": "done", "render_path": str(f), "created_at": now, "updated_at": now})
    yield ctx, pub, PublishWorker(pub), fake
    ctx.db.close()


def make(pub, clips=("c0",), mode="all", visibility="public", times=None, **kw):
    body = {"channel_id": "ch", "mode": mode, "visibility": visibility, "made_for_kids": False, "paid_promotion": False, "synthetic": False, "category": "20"} | kw
    body["items"] = [{"clip_id": c, "title": f"T {c}", "description": "d", "publish_at": times[i] if times else None} for i, c in enumerate(clips)]
    return pub.create(body)


def run(w, jid):
    w.pub.update(jid, state="uploading")
    w.pub.cancels[jid] = threading.Event()
    w._run(jid)
    return w.pub.job(jid)


def test_public_upload_marks_posted(env):
    ctx, pub, w, fake = env
    j = run(w, make(pub)[0]["id"])
    assert j["state"] == "posted" and j["session_url"] is None
    assert posting.posted_map(ctx.db, ["c0"])["c0"]["shorts"]["url"] == j["url"]
    assert fake.sessions["s0"]["data"] == b"\x00" * 1000
    assert fake.videos[j["video_id"]]["status"]["privacyStatus"] == "public"


def test_private_then_public(env):
    ctx, pub, w, fake = env
    j = run(w, make(pub, visibility="private")[0]["id"])
    assert j["state"] == "uploaded" and j["error"] is None
    assert "c0" in posting.posted_ids(ctx.db)  # protected from re-processing
    assert posting.posted_map(ctx.db, ["c0"]) == {}  # but not "posted"
    assert pub.make_public(j["id"])["state"] == "posted"
    assert fake.videos[j["video_id"]]["status"]["selfDeclaredMadeForKids"] is False  # kept by the update


def test_never_twice(env):
    ctx, pub, w, fake = env
    make(pub)
    with pytest.raises(InvalidInput):
        make(pub)
    with pytest.raises(InvalidInput):
        make(pub, clips=("c1", "c1"))
    # all or nothing: c1 isn't queued when c0 can't be
    with pytest.raises(InvalidInput):
        make(pub, clips=("c1", "c0"))
    assert not [j for j in pub.jobs() if j["clip_id"] == "c1"]


@pytest.mark.parametrize("how", ["drop", "drop_after"])
def test_lost_connection_resumes_without_a_second_video(env, how):
    _, pub, w, fake = env
    fake.fail = [how]
    j = run(w, make(pub)[0]["id"])
    assert j["state"] == "posted" and fake.inserts == 1


def test_many_chunks_and_restart_midway(env, monkeypatch):
    ctx, pub, w, fake = env
    monkeypatch.setattr(youtube, "CHUNK", 300)
    jid = make(pub)[0]["id"]
    n = []

    def stop():
        n.append(1)
        if len(n) == 2:
            w.stop_event.set()

    fake.on_chunk = stop
    j = run(w, jid)
    assert j["state"] == "waiting" and j["session_url"] and j["final_sent"] == 0
    fake.on_chunk = None
    w2 = PublishWorker(pub)
    w2.recover()
    j = run(w2, jid)
    assert j["state"] == "posted" and fake.inserts == 1 and len(fake.sessions) == 1


def test_killed_after_last_byte_finds_the_video(env, monkeypatch):
    _, pub, w, fake = env
    monkeypatch.setattr(worker, "SERVER_TRIES", 1)
    jid = make(pub)[0]["id"]
    fake.fail = ["drop_after"]
    orig = youtube.YouTube.upload_status
    try:
        youtube.YouTube.upload_status = lambda *a: (_ for _ in ()).throw(youtube.NetworkError(server=True))
        j = run(w, jid)
    finally:
        youtube.YouTube.upload_status = orig
    assert j["state"] == "check" and j["session_url"]  # unsure: never simply "failed"
    with pytest.raises(InvalidInput):
        make(pub)
    pub.retry(jid, None)
    j = run(w, jid)
    assert j["state"] == "posted" and fake.inserts == 1


def test_session_gone_after_last_byte_asks(env):
    _, pub, w, fake = env
    jid = make(pub)[0]["id"]
    fake.fail = ["drop"]
    fake.on_chunk = lambda: setattr(fake, "gone", True)
    j = run(w, jid)
    assert j["state"] == "check" and not pub.public(j)["can_check"]
    assert pub.resolve(jid, None)["state"] == "failed"
    fake.gone, fake.on_chunk = False, None
    pub.retry(jid, None)
    assert run(w, jid)["state"] == "posted" and fake.inserts == 1


def test_offline_keeps_the_job_and_holds_the_queue(env, monkeypatch):
    _, pub, w, fake = env
    jid = make(pub)[0]["id"]
    good = pub.yt

    def offline(req):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(pub, "yt", lambda cid: youtube.YouTube(lambda force: "tok", httpx.Client(transport=httpx.MockTransport(offline))))
    for _ in range(worker.SERVER_TRIES + 2):  # however long it lasts
        j = run(w, jid)
        assert j["state"] == "waiting" and j["code"] == "network"
    assert pub.held() and not w._start_one()
    monkeypatch.setattr(pub, "yt", good)
    pub.resume()  # "Try now"
    assert not pub.held() and run(w, jid)["state"] == "posted"


def test_cancel_while_waiting_for_the_network(env, monkeypatch):
    _, pub, w, fake = env
    jid = make(pub)[0]["id"]

    def offline(req):
        pub.cancel(jid)
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(pub, "yt", lambda cid: youtube.YouTube(lambda force: "tok", httpx.Client(transport=httpx.MockTransport(offline))))
    assert run(w, jid)["state"] == "cancelled"


def test_disconnected_channel_posts_can_be_taken_off_the_list(env):
    _, pub, w, _f = env
    j = run(w, make(pub, times=[time.time() + 7200], mode="spaced")[0]["id"])
    with pytest.raises(InvalidInput):
        pub.dismiss(j["id"])
    pub.disconnect("ch")
    assert pub.dismiss(j["id"])["state"] == "cancelled"


def test_refusal_is_final_and_quota_pauses(env):
    _, pub, w, fake = env
    jid = make(pub)[0]["id"]
    fake.fail = [httpx.Response(403, json={"error": {"errors": [{"reason": "quotaExceeded"}]}})]
    j = run(w, jid)
    assert j["state"] == "waiting" and j["code"] == "quota" and not j["session_url"] and not j["final_sent"]
    assert pub.paused and not w._start_one()
    pub.resume()
    assert run(w, jid)["state"] == "posted"


def test_schedule_cancel_reschedule_and_live_check(env):
    ctx, pub, w, fake = env
    t = time.time() + 7200
    j = run(w, make(pub, times=[t], mode="spaced")[0]["id"])
    assert j["state"] == "scheduled"
    st = fake.videos[j["video_id"]]["status"]
    assert st["privacyStatus"] == "private" and st["publishAt"] == youtube.rfc3339(t)
    assert posting.posted_map(ctx.db, ["c0"]) == {} and ("c0", "shorts") in posting.on_the_way(ctx.db)
    c = pub.cancel(j["id"])
    assert c["state"] == "uploaded" and "publishAt" not in fake.videos[j["video_id"]]["status"]
    r = pub.reschedule(j["id"], t + 3600)
    assert r["state"] == "scheduled" and fake.videos[j["video_id"]]["status"]["publishAt"] == youtube.rfc3339(t + 3600)
    # its time comes, YouTube publishes it
    past = time.time() - 120
    pub.update(j["id"], publish_at=past, checked_at=0)
    fake.videos[j["video_id"]]["status"] = {"uploadStatus": "processed", "privacyStatus": "public"}
    w.check_live()
    assert pub.job(j["id"])["state"] == "posted"
    assert posting.posted_map(ctx.db, ["c0"])["c0"]["shorts"]["at"] == pytest.approx(past)


def test_not_public_at_its_time_is_flagged(env):
    _, pub, w, fake = env
    j = run(w, make(pub, times=[time.time() + 7200], mode="spaced")[0]["id"])
    pub.update(j["id"], publish_at=time.time() - 100, checked_at=0)
    w.check_live()
    assert pub.job(j["id"])["state"] == "scheduled"  # a few minutes' grace
    pub.update(j["id"], publish_at=time.time() - 3600, checked_at=0)
    w.check_live()
    assert pub.job(j["id"])["code"] == "late"


def test_missed_time_is_not_posted_late(env):
    _, pub, w, fake = env
    jid = make(pub, times=[time.time() + 7200], mode="spaced")[0]["id"]
    pub.update(jid, publish_at=time.time() - 5)
    j = run(w, jid)
    assert j["state"] == "failed" and j["code"] == "missed" and not fake.sessions


def test_paid_promotion_must_be_confirmed(env):
    _, pub, w, fake = env
    j = run(w, make(pub, paid_promotion=True)[0]["id"])
    assert j["state"] == "posted" and fake.sessions["s0"]["meta"]["status"]["privacyStatus"] == "private"  # held until confirmed
    fake.ignore_paid = True
    j = run(w, make(pub, clips=("c1",), paid_promotion=True)[0]["id"])
    assert j["state"] == "uploaded" and j["code"] == "paid" and fake.videos[j["video_id"]]["status"]["privacyStatus"] == "private"
    with pytest.raises(InvalidInput):
        pub.make_public(j["id"])
    j = run(w, make(pub, clips=("c2",), paid_promotion=True, times=[time.time() + 7200], mode="spaced")[0]["id"])
    assert j["code"] == "paid" and "publishAt" not in fake.videos[j["video_id"]]["status"]


def test_changed_clip_is_not_posted(env):
    ctx, pub, w, fake = env
    jid = make(pub)[0]["id"]
    ctx.db.update("clips", "c0", {"render_status": "stale"})
    assert run(w, jid)["code"] == "changed" and not fake.sessions
    ctx.db.update("clips", "c0", {"render_status": "done"})
    Path(ctx.db.one("SELECT render_path FROM clips WHERE id='c0'")["render_path"]).write_bytes(b"new render")
    pub.retry(jid, None)
    assert run(w, jid)["state"] == "posted" and fake.sessions["s0"]["data"] == b"new render"


def test_marked_by_hand_meanwhile(env):
    ctx, pub, w, fake = env
    jid = make(pub)[0]["id"]
    posting.mark(ctx.db, "c0", "shorts", "https://youtu.be/x")
    assert run(w, jid)["state"] == "cancelled" and not fake.sessions


def test_cancel_waiting_and_uploading(env, monkeypatch):
    _, pub, w, fake = env
    jid = make(pub)[0]["id"]
    assert pub.cancel(jid)["state"] == "cancelled"
    monkeypatch.setattr(youtube, "CHUNK", 300)
    jid = make(pub)[0]["id"]
    fake.on_chunk = lambda: pub.cancel(jid)
    assert run(w, jid)["state"] == "cancelled" and fake.inserts == 0


def test_expired_login_waits_and_continues(env, monkeypatch):
    ctx, pub, w, fake = env
    jid = make(pub)[0]["id"]
    good = pub.yt
    monkeypatch.setattr(pub, "yt", lambda cid: (_ for _ in ()).throw(youtube.LoginExpired()))
    j = run(w, jid)
    assert j["state"] == "waiting" and pub.channel("ch")["status"] == "expired" and w.next_job() is None
    monkeypatch.setattr(pub, "yt", good)
    ctx.db.update("channels", "ch", {"status": "connected"})
    assert w.next_job()["id"] == jid and run(w, jid)["state"] == "posted"


def test_one_after_another_and_failure_does_not_stop_the_rest(env):
    _, pub, w, _f = env
    a, b = sorted(make(pub, clips=("c0", "c1"), mode="sequence"), key=lambda j: j["position"])
    assert w.next_job()["id"] == a["id"]
    pub.update(a["id"], state="uploading")
    assert w.next_job() is None
    pub.update(a["id"], state="failed")
    assert w.next_job()["id"] == b["id"]


def test_worker_threads_end_to_end(env):
    _, pub, w, fake = env
    make(pub, clips=("c0", "c1", "c2"), mode="all")
    w.start()
    try:
        end = time.time() + 10
        while time.time() < end and any(j["state"] != "posted" for j in pub.jobs()):
            time.sleep(0.05)
    finally:
        w.stop()
    assert [j["state"] for j in pub.jobs()] == ["posted"] * 3 and fake.inserts == 3


def test_daily_cap_and_bad_times(env):
    ctx, pub, _w, _f = env
    ctx.settings.update({"publish_daily_cap": 2})
    with pytest.raises(InvalidInput, match="daily limit"):
        make(pub, clips=("c0", "c1", "c2"))
    with pytest.raises(InvalidInput):
        make(pub, times=[time.time() - 60])
    with pytest.raises(InvalidInput):
        make(pub, times=[time.time() + 7200], visibility="private")


def test_plan_times_window_gap_cap():
    at = lambda *a: datetime(*a).timestamp()  # noqa: E731
    now = at(2026, 12, 8, 20, 0)
    ts = rules.plan_times(5, start=now, gap=7200, window=(9, 22), daily_cap=2, taken=[], now=now)
    assert [datetime.fromtimestamp(t).strftime("%d %H:%M") for t in ts] == ["08 20:00", "09 09:00", "09 11:00", "10 09:00", "10 11:00"]
    # keeps clear of what the channel already has, and counts it
    ts = rules.plan_times(2, start=now, gap=3600, window=None, daily_cap=9, taken=[now + 1800], now=now)
    assert ts == [now + 5400, now + 9000]
    ts = rules.plan_times(1, start=at(2026, 12, 8, 3), gap=3600, window=(22, 2), daily_cap=9, taken=[], now=at(2026, 12, 8, 3))
    assert datetime.fromtimestamp(ts[0]).hour == 22


def test_text_rules():
    assert rules.text_problems("ok", "fine") == []
    assert rules.text_problems("x" * 101, "") and rules.text_problems("a<b", "") and rules.text_problems("", "") and rules.text_problems("a", "é" * 2501)
    assert sum(len(t) + 1 for t in rules.tags_for(["#" + "a" * 60 + str(k) for k in range(20)])) <= 501


def test_sign_in_flow_and_secrets(env, monkeypatch, tmp_path):
    ctx, pub, _w, _f = env
    with pytest.raises(InvalidInput):
        pub.set_client("nope", "secretsecret")
    pub.set_client(CID, "secretsecret")
    url = pub.start_login()
    q = parse_qs(urlparse(url).query)
    assert q["code_challenge_method"] == ["S256"] and q["redirect_uri"] == ["http://127.0.0.1:8765/api/posting/youtube/callback"] and "secret" not in url
    seen = {}

    def post(u, data, timeout):
        seen.update(data)
        return httpx.Response(200, json={"access_token": "tok", "refresh_token": "r1", "expires_in": 3600, "scope": youtube.SCOPE})

    monkeypatch.setattr(youtube.httpx, "post", post)
    real = youtube.YouTube.__init__
    monkeypatch.setattr(youtube.YouTube, "__init__", lambda self, token, client=None: real(self, token, httpx.Client(transport=httpx.MockTransport(FakeYouTube()))))
    ch = pub.finish_login(q["state"][0], "code")
    assert ch["id"] == "ch" and seen["code_verifier"]  # the same channel keeps its row
    with pytest.raises(InvalidInput):
        pub.finish_login(q["state"][0], "code")  # one time only
    assert (tmp_path / "s.json").stat().st_mode & 0o077 == 0
    assert "r1" not in json.dumps(pub.status()) and "secretsecret" not in json.dumps(pub.status())
    pub.set_client("999-other.apps.googleusercontent.com", "secretsecret")
    assert pub.channel("ch")["status"] == "expired"


def test_api_guards(env):
    ctx, _pub, _w, _f = env
    with TestClient(create_app(ctx, start_worker=False)) as c:
        assert c.post("/api/posting/pause", headers={"Origin": "https://evil.example"}).status_code == 403
        assert c.post("/api/posting/pause", headers={"Origin": "http://127.0.0.1:8765"}).status_code == 200
        assert c.get("/api/posting/youtube/callback?state=x&code=y").status_code == 400
        r = c.get("/api/posting/youtube/callback?error=<script>&state=s")
        assert "<script>" not in r.text
        assert c.post("/api/posting/prepare", json={"clip_ids": ["c0"]}).json()["clips"][0]["ok"]
        body = {"channel_id": "ch", "mode": "all", "visibility": "private", "made_for_kids": False, "paid_promotion": False, "synthetic": False, "category": "20", "items": [{"clip_id": "c0", "title": "T", "description": ""}]}
        r = c.post("/api/posting/publish", json=body)
        assert r.status_code == 200 and r.json()["jobs"][0]["state"] == "waiting"
        assert c.get("/api/posting/jobs?clip_id=c0").json()["jobs"][0]["clip_id"] == "c0"
        assert c.get("/api/projects/p/clips").json()[0]["publish"]["state"] == "waiting"
        assert c.delete("/api/projects/p").status_code == 422  # would still go out
        assert c.get("/api/dashboard").json()["todo"]["posting"] == []
        assert c.post("/api/posting/plan", json={"channel_id": "ch", "count": 3}).status_code == 200
        assert c.delete("/api/posting/channels/ch").status_code == 200


def test_campaign_queue_groups(env):
    ctx, pub, w, _f = env
    with TestClient(create_app(ctx, start_worker=False)) as c:
        camp = c.post("/api/campaigns", json={"type": "clipping", "name": "C", "brief": {"platforms": ["shorts"]}}).json()
        assert camp["brief"]["youtube"]["visibility"] == "private"
        ctx.db.update("projects", "p", {"campaign_id": camp["id"]})
        jid = make(pub, times=[time.time() + 7200], mode="spaced")[0]["id"]
        d = c.get(f"/api/campaigns/{camp['id']}").json()
        assert d["going_total"] == 1 and d["ready_total"] == 3
        assert next(t for t in c.get("/api/dashboard").json()["todo"]["ready"] if t["campaign_id"] == camp["id"])["n"] == 3
        run(w, jid)
        d = c.get(f"/api/campaigns/{camp['id']}").json()
        assert d["going_total"] == 1 and d["posted_total"] == 0
