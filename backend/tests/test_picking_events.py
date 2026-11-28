"""Phase 0: settings defaults, token estimates, and one learning event per user action (stage 8 capture)."""

import json
from pathlib import Path

from clipstudio.config import UserSettings, SettingsStore
from clipstudio.picking.learn import channel_for, events
from clipstudio.picking.tokens import estimate_image, estimate_text
from tests.test_api import app_ctx, client, sample_video, seed_transcript, upload, wait_job  # noqa: F401


def test_old_settings_file_loads_with_defaults(tmp_path):
    p = tmp_path / "settings.json"
    p.write_text(json.dumps({"mode": "low", "max_clips": 7}))  # written before the funnel existed
    s = SettingsStore(p).get()
    assert s.max_clips == 7 and s.picker == "rules" and s.director_mode == "auto"
    assert (s.cards_per_video, s.exploration_cards, s.max_feedback_rounds, s.lease_minutes) == (25, 2, 2, 30)
    assert s.shadow_candidates and s.learn and not (s.index_text or s.index_audio_events or s.index_embeddings or s.index_chat)
    assert UserSettings().picker == "rules"


def test_token_estimates_are_deterministic():
    assert estimate_text("x" * 36) == 10 and estimate_text("") == 0
    assert estimate_image(1536, 648) == 1328 == estimate_image(1536, 648)


def test_channel():
    assert channel_for({"source_type": "url", "extra": {"uploader": "StreamerX"}, "campaign_id": "c1"}) == "StreamerX"
    assert channel_for({"source_type": "upload", "extra": {}, "campaign_id": "c1"}) == "campaign:c1"
    assert channel_for({"source_type": "path", "extra": {}}) == "local"


def test_each_action_writes_one_event(client, app_ctx, sample_video):  # noqa: F811
    p = upload(client, sample_video).json()
    seed_transcript(app_ctx, Path(app_ctx.db.one("SELECT source_path FROM projects WHERE id=?", (p["id"],))["source_path"]))
    client.put("/api/settings", json={"auto_render": False})
    job = client.post(f"/api/projects/{p['id']}/process", json={}).json()["job_id"]
    assert wait_job(client, job)["status"] == "done"
    assert app_ctx.db.one("SELECT channel FROM projects WHERE id = ?", (p["id"],))["channel"] == "local"
    clips = client.get(f"/api/projects/{p['id']}/clips").json()
    assert clips
    cid = clips[0]["id"]
    kinds = lambda: [e["kind"] for e in events(app_ctx.db, cid)]  # noqa: E731
    assert kinds() == ["created"]
    before = client.get(f"/api/clips/{cid}").json()
    r = client.patch(f"/api/clips/{cid}", json={"status": "approved"})
    assert r.status_code == 200
    assert {k: v for k, v in r.json().items() if k not in ("updated_at", "version", "status", "features")} == {k: v for k, v in before.items() if k not in ("updated_at", "version", "status", "features")}
    client.patch(f"/api/clips/{cid}", json={"start": before["start"] + 0.5})
    client.patch(f"/api/clips/{cid}", json={"title": "A new title"})
    client.patch(f"/api/clips/{cid}", json={"title": "A new title"})  # unchanged: no event
    client.post(f"/api/projects/{p['id']}/clips/actions", json={"ids": [cid], "action": "reject"})
    client.put(f"/api/clips/{cid}/posts/reels", json={"url": "https://www.instagram.com/reel/x/"})
    assert kinds() == ["created", "approved", "trimmed", "retitled", "rejected", "posted"]
    ev = events(app_ctx.db, cid)
    assert ev[2]["before"]["start"] == before["start"] and ev[2]["after"]["start"] == before["start"] + 0.5
    assert ev[3]["after"] == {"title": "A new title"}
    client.delete(f"/api/projects/{p['id']}")
    assert kinds()[-1] == "deleted"  # history outlives the clip and the project
    assert app_ctx.db.one("SELECT COUNT(*) AS n FROM clips WHERE id = ?", (cid,))["n"] == 0


def test_learn_off_records_nothing(client, app_ctx, sample_video):  # noqa: F811
    client.put("/api/settings", json={"learn": False, "auto_render": False})
    p = upload(client, sample_video).json()
    seed_transcript(app_ctx, Path(app_ctx.db.one("SELECT source_path FROM projects WHERE id=?", (p["id"],))["source_path"]))
    assert wait_job(client, client.post(f"/api/projects/{p['id']}/process", json={}).json()["job_id"])["status"] == "done"
    assert app_ctx.db.one("SELECT COUNT(*) AS n FROM clip_events")["n"] == 0
