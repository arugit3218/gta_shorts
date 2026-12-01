"""Regressions found while sweeping the app: working folder, render cancel, captions after a trim, settings."""

import time

from fastapi.testclient import TestClient

from clipstudio.api.app import create_app
from clipstudio.config import Env
from clipstudio.context import AppContext
from clipstudio.jobs.pipeline import clip_words
from clipstudio.jobs.worker import Worker


def _ctx(tmp_path):
    return AppContext.create(Env(home=tmp_path / "home", frontend_dist=tmp_path / "nodist", secret_store="file"))


def _clip(ctx, render_path=None, **kw):
    now = time.time()
    ctx.db.insert("projects", {"id": "p", "name": "P", "source_type": "upload", "created_at": now, "updated_at": now})
    ctx.db.insert("clips", {"id": "c", "project_id": "p", "rank": 1, "start": 10, "end": 20, "score": 50, "title": "T", "render_path": render_path, "created_at": now, "updated_at": now} | kw)


def test_project_files_are_found_after_the_working_folder_changes(tmp_path):
    ctx = _ctx(tmp_path)
    old = ctx.paths.project_dir("p")
    (old / "transcript.json").write_text("{}")
    ctx.settings.update({"work_dir": str(tmp_path / "ssd"), "past_work_dirs": [str(ctx.paths.work)]})
    assert ctx.paths.project_dir("p") == old
    assert ctx.paths.project_dir("new") == tmp_path / "ssd" / "projects" / "new"


def test_cancelled_render_never_makes_an_outdated_video_look_finished(tmp_path):
    ctx = _ctx(tmp_path)
    video = tmp_path / "c.mp4"
    video.write_bytes(b"x")
    _clip(ctx, str(video), render_status="done")
    w = Worker(ctx)
    w.cancel(w.enqueue("p", "render", {"clip_id": "c"}))
    assert ctx.db.one("SELECT render_status FROM clips")["render_status"] == "done"
    ctx.db.update("clips", "c", {"render_status": "stale"})
    w.cancel(w.enqueue("p", "render", {"clip_id": "c"}))
    assert ctx.db.one("SELECT render_status FROM clips")["render_status"] == "stale"
    ctx.db.update("clips", "c", {"render_status": "done"})
    job = w.enqueue("p", "render", {"clip_id": "c"})
    ctx.db.update("clips", "c", {"title": "changed while waiting"})
    w.cancel(job)
    assert ctx.db.one("SELECT render_status FROM clips")["render_status"] == "stale"


def test_fixed_captions_still_cover_a_longer_trim(tmp_path):
    ctx = _ctx(tmp_path)
    _clip(ctx, edit={})
    words = [{"w": f"w{k}", "s": float(k), "e": k + 0.5} for k in range(5, 30)]
    (ctx.paths.project_dir("p") / "transcript.json").write_text(__import__("json").dumps({"model": "m", "language": "en", "duration": 60, "words": words, "sentences": []}))
    with TestClient(create_app(ctx, start_worker=False)) as c:
        c.patch("/api/clips/c", json={"caption_words": [{"w": "fixed", "s": 12, "e": 13}]})
        c.patch("/api/clips/c", json={"end": 24})
        clip = ctx.db.one("SELECT * FROM clips")
        got = [w.w for w in clip_words(ctx, ctx.db.one("SELECT * FROM projects"), clip)]
        assert got == ["fixed", "w20", "w21", "w22", "w23"]


def test_rejected_setting_says_what_is_wrong(tmp_path):
    ctx = _ctx(tmp_path)
    with TestClient(create_app(ctx, start_worker=False)) as c:
        r = c.put("/api/settings", json={"min_free_gb": 0.1})
        assert r.status_code == 422 and "Min free gb" in r.json()["error"] and "pydantic" not in r.json()["error"]
