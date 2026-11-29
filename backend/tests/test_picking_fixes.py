"""Leases per chat, card ids per video, learning labels, frames, duplicates, feedback rounds, lease
side effects and repeat shadow logging."""

import threading
import time
from types import SimpleNamespace as NS

from clipstudio.jobs import pipeline
from clipstudio.jobs.worker import Worker
from clipstudio.picking import funnel, persist
from clipstudio.picking.director import release, sweep_leases
from clipstudio.picking.learn import events, memory_block, record
from clipstudio.picking.verify import verify
from tests.director_setup import call, dclient, dctx, make_project  # noqa: F401


def _shown(ctx, pid="p_test"):
    return [m.id for m in persist.load_moments(ctx.db, pid) if m.shown_round is not None]


def _keep(cid, **kw):
    return {"card": cid, "v": "keep", "title": "A great moment", "hook": "Watch this", "why": "clean setup and payoff"} | kw


def _project(ctx, pid="p_test"):
    return ctx.db.one("SELECT * FROM projects WHERE id = ?", (pid,))


def _renders(ctx):
    return ctx.db.one("SELECT COUNT(*) AS n FROM jobs WHERE kind = 'render'")["n"]


def _clip(ctx, cid, start, end, rank=1, candidate=None, status="candidate", pid="p_test"):
    now = time.time()
    ctx.db.insert("clips", {"id": cid, "project_id": pid, "rank": rank, "start": start, "end": end, "score": 50, "title": "t", "hook": "h", "analysis": {"origin": "claude"},
                            "edit": {"aspect_ratio": "9:16", "captions": True}, "meta": {}, "status": status, "candidate_id": candidate, "created_at": now, "updated_at": now})
    return ctx.db.one("SELECT * FROM clips WHERE id = ?", (cid,))


# ---- leases belong to a chat --------------------------------------------------------------------
def test_second_chat_is_refused_even_with_the_same_session(dclient, dctx):  # noqa: F811
    make_project(dctx)
    one = call(dclient, "open_video", {"video": "p_test"}, session="desktop", chat="a")
    key = one["data"]["key"]
    assert one["text"].startswith(f"KEY {key}:")
    for tool, args in (("open_video", {}), ("get_window", {"sentences": [0, 2]}), ("save_verdicts", {"done": True}), ("save_verdicts", {"key": "nope00", "done": True})):
        out = call(dclient, tool, {"video": "p_test"} | args, session="desktop", chat="b")
        assert "Held by another chat" in out["text"], tool
    listed = call(dclient, "list_work", session="desktop", chat="b")
    assert listed["data"]["videos"] == [] and "held by a chat" in listed["text"]
    assert _project(dctx)["pick_state"] == "judging"  # chat b's done=true did not finish chat a's video
    assert "S0 " in call(dclient, "get_window", {"video": "p_test", "sentences": [0, 2]}, session="desktop", chat="a")["text"]
    # after the lease runs out another chat takes over, and the first chat's key no longer works
    dctx.db.update("projects", "p_test", {"lease_until": time.time() - 1})
    two = call(dclient, "open_video", {"video": "p_test"}, session="desktop", chat="b")
    assert two["data"]["key"] != key
    assert "Held by another chat" in call(dclient, "save_verdicts", {"video": "p_test", "done": True}, session="desktop", chat="a")["text"]


def test_same_key_works_after_the_connector_restarts(dclient, dctx):  # noqa: F811
    make_project(dctx)
    call(dclient, "open_video", {"video": "p_test"}, session="before", chat="a")
    out = call(dclient, "save_verdicts", {"video": "p_test", "done": True}, session="after", chat="a")
    assert "Done:" in out["text"]


def test_a_new_key_is_reported_even_when_the_call_fails(dclient, dctx):  # noqa: F811
    make_project(dctx)
    out = call(dclient, "get_window", {"video": "p_test", "segment": "M99"}, chat="a")
    assert "Unknown segment" in out["text"] and out["data"]["key"] in out["text"]
    assert "S0 " in call(dclient, "get_window", {"video": "p_test", "sentences": [0, 2]}, chat="a")["text"]


# ---- edit_clip ----------------------------------------------------------------------------------
def test_card_ids_are_looked_up_inside_their_video(dclient, dctx):  # noqa: F811
    make_project(dctx, pid="p_one")
    make_project(dctx, pid="p_two")
    for pid in ("p_one", "p_two"):
        call(dclient, "open_video", {"video": pid})
    cid = sorted(set(_shown(dctx, "p_one")) & set(_shown(dctx, "p_two")))[0]
    for pid in ("p_one", "p_two"):  # p_two's clip is the newer one, which the old lookup always picked
        call(dclient, "save_verdicts", {"video": pid, "verdicts": [_keep(cid)]})
    titles = lambda: [r["title"] for r in dctx.db.query("SELECT title FROM clips ORDER BY project_id")]  # noqa: E731
    assert "send video=" in call(dclient, "edit_clip", {"clip": cid, "change": {"title": "Changed"}})["text"]
    assert titles() == ["A great moment", "A great moment"]
    call(dclient, "edit_clip", {"clip": cid, "video": "p_one", "change": {"title": "Changed"}})
    assert titles() == ["Changed", "A great moment"]
    other = dctx.db.one("SELECT id FROM clips WHERE project_id = 'p_two'")["id"]
    assert "Unknown clip" in call(dclient, "edit_clip", {"clip": other, "video": "p_one", "change": {"title": "No"}})["text"]
    assert "Unknown clip C999" in call(dclient, "edit_clip", {"clip": "C999", "video": "p_one", "change": {"title": "No"}})["text"]
    assert titles() == ["Changed", "A great moment"]


# ---- learning -------------------------------------------------------------------------------------
def test_users_deletes_count_but_system_deletes_do_not(dctx):  # noqa: F811
    for i in range(12):
        record(dctx.db, f"c{i}", "created", after={"start": 0, "end": 20 if i < 4 else 90}, channel="ch", project_id="p")
        if i < 4:
            record(dctx.db, f"c{i}", "approved", channel="ch", project_id="p")
        else:
            record(dctx.db, f"c{i}", "deleted", actor="system", channel="ch", project_id="p")
    assert "Rejected median" not in memory_block(dctx.db, "ch")
    for i in range(4, 7):
        record(dctx.db, f"c{i}", "rejected", channel="ch", project_id="p")
    assert "Rejected median 90 s" in memory_block(dctx.db, "ch")
    # deleting a project or replacing its clips is the user's own action, so it counts
    for i in range(3):
        record(dctx.db, f"u{i}", "created", after={"start": 0, "end": 50}, channel="mine", project_id="p")
        record(dctx.db, f"a{i}", "created", after={"start": 0, "end": 20}, channel="mine", project_id="p")
        record(dctx.db, f"a{i}", "approved", channel="mine", project_id="p")
        record(dctx.db, f"u{i}", "deleted", channel="mine", project_id="p")
    assert "Rejected median 50 s" in memory_block(dctx.db, "mine")


# ---- frames ---------------------------------------------------------------------------------------
def test_frames_say_so_when_there_is_no_picture(dclient, dctx):  # noqa: F811
    make_project(dctx)  # its source path does not exist
    call(dclient, "open_video", {"video": "p_test"})
    out = call(dclient, "get_frames", {"video": "p_test", "cards": _shown(dctx)[:2]})
    assert not out.get("images") and "No picture of this video" in out["text"]


def test_preview_downloaded_only_for_links_without_video(dctx, monkeypatch, tmp_path):  # noqa: F811
    calls = []

    def fake(url, dest, cancel=None):
        calls.append(url)
        dest.write_bytes(b"x")
        return dest

    monkeypatch.setattr(pipeline.dl, "download_proxy", fake)
    prog = NS(update=lambda *a, **k: None)
    s = dctx.settings.get()
    local = tmp_path / "v.mp4"
    local.write_bytes(b"x")
    base = {"id": "p_link", "duration": 600.0}
    for p in (base | {"source_type": "path", "source_path": str(local), "source_url": None}, base | {"source_type": "url", "source_path": str(local), "source_url": "https://example.com/v"}):
        pipeline._preview_for_claude(dctx, p, prog, s, None)
    assert calls == []
    link = base | {"source_type": "url", "source_path": None, "source_url": "https://example.com/v"}
    pipeline._preview_for_claude(dctx, link, prog, s, None)
    pipeline._preview_for_claude(dctx, link, prog, s, None)  # already there: not fetched again
    assert calls == ["https://example.com/v"]

    def boom(*a, **k):
        raise RuntimeError("no preview")

    monkeypatch.setattr(pipeline.dl, "download_proxy", boom)
    pipeline._preview_for_claude(dctx, link | {"id": "p_other"}, prog, s, None)  # failure never fails the job


# ---- duplicates -------------------------------------------------------------------------------------
def test_dropped_duplicate_leaves_an_event_and_stays_listed(dclient, dctx):  # noqa: F811
    p = make_project(dctx)
    a, b = persist.load_moments(dctx.db, "p_test")[:2]
    first = _clip(dctx, "first", 20.0, 40.0, rank=1, candidate=a.id)
    second = _clip(dctx, "second", 21.0, 40.0, rank=2, candidate=b.id)
    persist.link_clip(dctx.db, "p_test", a.id, "first")
    persist.link_clip(dctx.db, "p_test", b.id, "second")
    res = verify(dctx, p, [first, second])
    assert [f["id"] for f in res.fixed] == [b.id]
    ev = events(dctx.db, "second")
    assert [(e["kind"], e["actor"]) for e in ev] == [("deleted", "system")] and ev[0]["candidate_id"] == b.id and "overlaps" in ev[0]["after"]["reason"]
    sk = dclient.get("/api/projects/p_test/skipped").json()["skipped"]
    assert [x["id"] for x in sk] == [b.id] and sk[0]["code"] == "duplicate_point" and a.id in sk[0]["note"]
    assert dclient.post(f"/api/projects/p_test/candidates/{b.id}/restore").status_code == 200
    assert dclient.get("/api/projects/p_test/skipped").json()["skipped"] == []


def test_duplicate_of_the_same_candidate_keeps_the_surviving_clip(dclient, dctx):  # noqa: F811
    p = make_project(dctx)
    cid = persist.load_moments(dctx.db, "p_test")[0].id
    rows = [_clip(dctx, "first", 20.0, 40.0, rank=1, candidate=cid), _clip(dctx, "second", 21.0, 40.0, rank=2, candidate=cid)]
    persist.link_clip(dctx.db, "p_test", cid, "second")
    verify(dctx, p, rows)
    assert dctx.db.one("SELECT clip_id FROM candidates WHERE project_id = 'p_test' AND cid = ?", (cid,))["clip_id"] == "first"
    assert dclient.get("/api/projects/p_test/skipped").json()["skipped"] == []


def test_approved_clips_are_never_dropped_as_duplicates(dctx):  # noqa: F811
    p = make_project(dctx)
    rows = [_clip(dctx, "new", 20.0, 40.0, rank=1), _clip(dctx, "mine", 21.0, 40.0, rank=2, status="approved")]
    assert verify(dctx, p, rows).fixed == []
    assert dctx.db.one("SELECT COUNT(*) AS n FROM clips")["n"] == 2


# ---- feedback rounds ----------------------------------------------------------------------------------
def test_no_automatic_round_until_every_card_is_judged(dclient, dctx):  # noqa: F811
    dctx.settings.update({"max_clips": 30})
    make_project(dctx, minutes=40)
    call(dclient, "open_video", {"video": "p_test"})
    cards = _shown(dctx)
    r = call(dclient, "save_verdicts", {"video": "p_test", "verdicts": [{"card": cards[0], "v": "drop", "code": "weak"}]})["data"]
    assert r["round"] == 0 and not r["new_cards"] and set(r["to_judge"]) == set(cards[1:])
    # a refused verdict leaves its card to be judged
    rest = [{"card": c, "v": "drop", "code": "weak"} for c in cards[1:-1]] + [{"card": cards[-1], "v": "drop"}]
    r = call(dclient, "save_verdicts", {"video": "p_test", "verdicts": rest})["data"]
    assert r["round"] == 0 and r["to_judge"] == [cards[-1]]
    r = call(dclient, "save_verdicts", {"video": "p_test", "verdicts": [{"card": cards[-1], "v": "drop", "code": "weak"}]})["data"]
    assert r["round"] == 1 and r["new_cards"] and "to_judge" not in r


# ---- lease side effects ---------------------------------------------------------------------------
def _held_with_a_clip(dclient, dctx):
    make_project(dctx)
    call(dclient, "open_video", {"video": "p_test"})
    call(dclient, "save_verdicts", {"video": "p_test", "verdicts": [_keep(_shown(dctx)[0])]})
    assert _renders(dctx) == 0


def test_reading_the_pick_state_changes_nothing(dclient, dctx):  # noqa: F811
    _held_with_a_clip(dclient, dctx)
    dctx.db.update("projects", "p_test", {"lease_until": time.time() - 1})
    for _ in range(2):
        got = dclient.get("/api/projects/p_test/pick").json()
        assert got["state"] == "judging" and got["lease_until"] is None
    assert _renders(dctx) == 0 and _project(dctx)["lease_session"]
    assert sweep_leases(dctx) == 1
    assert _renders(dctx) == 1 and _project(dctx)["pick_state"] == "partly_picked"


def test_release_queues_the_saved_clips(dclient, dctx):  # noqa: F811
    _held_with_a_clip(dclient, dctx)
    got = dclient.post("/api/projects/p_test/pick/release").json()
    assert got["state"] == "partly_picked" and _renders(dctx) == 1
    assert dctx.db.one("SELECT outcome FROM director_sessions WHERE id = 'chat1'")["outcome"] == "partly_picked"
    release(dctx, _project(dctx))  # releasing again does nothing more
    assert _renders(dctx) == 1


def test_release_with_nothing_decided_leaves_it_waiting(dclient, dctx):  # noqa: F811
    make_project(dctx)
    call(dclient, "open_video", {"video": "p_test"})
    assert dclient.post("/api/projects/p_test/pick/release").json()["state"] == "waiting"
    assert _renders(dctx) == 0


def test_use_rules_instead_renders_what_the_chat_saved(dclient, dctx):  # noqa: F811
    _held_with_a_clip(dclient, dctx)
    saved = dctx.db.one("SELECT id FROM clips")["id"]
    assert dclient.post("/api/projects/p_test/pick/local").status_code == 200
    assert dctx.db.one("SELECT COUNT(*) AS n FROM jobs WHERE kind = 'render' AND json_extract(payload, '$.clip_id') = ?", (saved,))["n"] == 1
    assert _project(dctx)["pick_state"] == "local"


def test_the_workers_timer_ends_expired_leases(dclient, dctx, monkeypatch):  # noqa: F811
    _held_with_a_clip(dclient, dctx)
    dctx.db.update("projects", "p_test", {"lease_until": time.time() - 1})
    monkeypatch.setattr("clipstudio.jobs.worker.LEASE_CHECK_SECONDS", 0.05)
    w = Worker(dctx)
    th = threading.Thread(target=w._watch_leases, daemon=True)
    th.start()
    for _ in range(100):
        if _project(dctx)["pick_state"] == "partly_picked":
            break
        time.sleep(0.05)
    w._stop.set()
    th.join(2)
    assert _project(dctx)["pick_state"] == "partly_picked" and _renders(dctx) == 1 and not th.is_alive()


# ---- shadow logging --------------------------------------------------------------------------------
def test_shadow_skips_the_funnel_when_nothing_changed(dctx, monkeypatch):  # noqa: F811
    make_project(dctx)
    from clipstudio.analysis import action as act
    from clipstudio.jobs.pipeline import load_transcript

    runs = []
    real = funnel.run_funnel
    monkeypatch.setattr(funnel, "run_funnel", lambda *a, **k: runs.append(1) or real(*a, **k))
    t = load_transcript(dctx, "p_test")
    cur = act.load_curves(dctx.paths.cache / "action_audio_fp_p_test.json")
    go = lambda chosen=(): funnel.shadow(dctx, _project(dctx), t, cur, list(chosen))  # noqa: E731
    go()
    go()
    assert len(runs) == 1
    m = persist.load_moments(dctx.db, "p_test")[0]
    _clip(dctx, "again", m.t0, m.t1)
    go(["again"])  # a new clip is still tied to its candidate
    assert len(runs) == 1 and dctx.db.one("SELECT candidate_id FROM clips WHERE id = 'again'")["candidate_id"] == m.id
    dctx.settings.update({"max_clips": 5})
    go()
    assert len(runs) == 2
    saved = dctx.paths.cache / "action_audio_fp_p_test.json"
    cur.loud = cur.loud + 1.0  # the signals themselves changed
    act.save_curves(cur, saved)
    go()
    assert len(runs) == 3
