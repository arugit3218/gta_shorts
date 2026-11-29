"""The funnel inside the process job: rules output unchanged with shadow logging; Claude mode waits."""

from pathlib import Path

from tests.test_api import app_ctx, client, sample_video, seed_transcript, upload, wait_job  # noqa: F401


def _process(client, app_ctx, sample_video, **settings):
    client.put("/api/settings", json={"auto_render": False, **settings})
    p = upload(client, sample_video).json()
    seed_transcript(app_ctx, Path(app_ctx.db.one("SELECT source_path FROM projects WHERE id=?", (p["id"],))["source_path"]))
    j = wait_job(client, client.post(f"/api/projects/{p['id']}/process", json={}).json()["job_id"])
    assert j["status"] == "done", j
    return p["id"], j


def _clips(app_ctx, pid):
    return [(c["start"], c["end"], c["score"], c["title"]) for c in app_ctx.db.query("SELECT * FROM clips WHERE project_id = ? ORDER BY rank", (pid,))]


def test_rules_output_unchanged_by_shadow_logging(client, app_ctx, sample_video):  # noqa: F811
    a, ja = _process(client, app_ctx, sample_video, shadow_candidates=False)
    b, jb = _process(client, app_ctx, sample_video, shadow_candidates=True)
    assert _clips(app_ctx, a) == _clips(app_ctx, b) and _clips(app_ctx, a)
    assert app_ctx.db.one("SELECT COUNT(*) AS n FROM candidates WHERE project_id = ?", (a,))["n"] == 0
    assert app_ctx.db.one("SELECT COUNT(*) AS n FROM candidates WHERE project_id = ?", (b,))["n"] > 0
    assert jb["stages"]["index"]["status"] == "done" and ja["stages"]["index"]["status"] == "skipped"
    assert jb["progress"] == 1.0
    linked = app_ctx.db.query("SELECT candidate_id FROM clips WHERE project_id = ?", (b,))
    assert any(r["candidate_id"] for r in linked)  # rules clips tied to their candidates (learning labels)
    proj = app_ctx.db.one("SELECT pick_state, extra FROM projects WHERE id = ?", (b,))
    assert proj["pick_state"] == "none" and proj["extra"]["index"]["sentences_hash"]


def test_claude_picker_leaves_the_video_waiting(client, app_ctx, sample_video):  # noqa: F811
    pid, job = _process(client, app_ctx, sample_video, picker="claude")
    p = app_ctx.db.one("SELECT * FROM projects WHERE id = ?", (pid,))
    assert p["pick_state"] == "waiting" and p["pick_mode"] in ("cards", "full") and p["status"] == "ready"
    assert app_ctx.db.one("SELECT COUNT(*) AS n FROM clips WHERE project_id = ?", (pid,))["n"] == 0
    assert (p["extra"]["pick"]["cards"]) and job["stages"]["render"]["message"] == "Waiting for Claude"
    pick = client.get(f"/api/projects/{pid}/pick").json()
    assert pick["state"] == "waiting" and pick["cards"] >= 1 and pick["est_tokens"] > 0
    r = client.post(f"/api/projects/{pid}/pick/local").json()  # "Use rules instead"
    assert r["created"] >= 1 and client.get(f"/api/projects/{pid}/pick").json()["state"] == "local"


def test_reprocessing_an_unchanged_video_records_candidates_once(client, app_ctx, sample_video, monkeypatch):  # noqa: F811
    from clipstudio.picking import funnel

    runs = []
    real = funnel.run_funnel
    monkeypatch.setattr(funnel, "run_funnel", lambda *a, **k: runs.append(1) or real(*a, **k))
    pid, _ = _process(client, app_ctx, sample_video, shadow_candidates=True)
    j = wait_job(client, client.post(f"/api/projects/{pid}/process", json={}).json()["job_id"])
    assert j["status"] == "done" and len(runs) == 1
    assert any(r["candidate_id"] for r in app_ctx.db.query("SELECT candidate_id FROM clips WHERE project_id = ?", (pid,)))
    j = wait_job(client, client.post(f"/api/projects/{pid}/pick/reindex").json()["job_id"])
    assert j["status"] == "done" and len(runs) == 2  # asking for a rebuild still rebuilds
