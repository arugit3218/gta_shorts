"""Clipping by hand (logo campaigns): no picking, the user's own times, a designed hook and removed logos."""

import io
import json

import numpy as np
from PIL import Image

from clipstudio.campaigns.models import Brief
from clipstudio.media import ffmpeg as ff
from clipstudio.media import hooks
from clipstudio.media.render import RenderSpec, erase_filters
from tests.test_api import app_ctx, client, sample_video, seed_transcript, upload, wait_job  # noqa: F401
from tests.test_logo_templates import logo_png


def test_logo_campaigns_are_by_hand_unless_set_otherwise():
    assert Brief(type="logo").by_hand() and not Brief(type="clipping").by_hand()
    assert not Brief(type="logo", clip_choice="auto").by_hand()
    assert Brief(type="clipping", clip_choice="hand").by_hand()


def test_every_hook_preset_draws_and_highlights():
    for key in hooks.PRESETS:
        design = hooks.preset_design(key)
        img = hooks.render("He *never* saw this coming 😳", design, 720, 1280)
        assert img is not None and img.width == 720 and img.getbbox(), key
        a = np.asarray(img)
        accent = np.array([int(design.accent[i : i + 2], 16) for i in (1, 3, 5)])
        close = (np.abs(a[..., :3].astype(int) - accent).sum(-1) < 24) & (a[..., 3] > 200)
        assert close.sum() > 50, f"{key}: highlighted word not drawn in the accent colour"
    assert hooks.render("  ", hooks.HookDesign(), 720, 1280) is None
    assert hooks.plain("a *big* one") == "a big one"


def test_long_hooks_shrink_to_four_lines():
    d = hooks.preset_design("creator_bold")
    long = "this is a very long hook that keeps going and going well past what anyone would ever read on a phone screen today"
    assert hooks.block_height(long, d) < 0.25


def _spec(**kw):
    return RenderSpec(src=None, start=10.0, end=20.0, src_w=640, src_h=360, src_fps=25, has_audio=True, **kw)


def test_erase_filters_stay_inside_the_frame_and_follow_their_times():
    boxes = [
        {"x": 0.0, "y": 0.0, "w": 1.0, "h": 0.2, "mode": "fill"},  # touches the edges: delogo needs a margin
        {"x": 0.4, "y": 0.4, "w": 0.2, "h": 0.2, "mode": "blur", "t0": 12.0, "t1": 15.0},
        {"x": 0.1, "y": 0.1, "w": 0.1, "h": 0.1, "mode": "fill", "t0": 30.0},  # after the clip: skipped
    ]
    chains, out = erase_filters(_spec(erase=boxes), "0:v")
    assert len(chains) == 2 and out == "er1"
    assert "delogo=x=1:y=1:w=638:h=72" in chains[0] and "enable" not in chains[0]
    assert "enable='between(t,2.000,5.000)'" in chains[1]


def _frame(path, t) -> np.ndarray:
    import subprocess

    raw = subprocess.run([ff.FFMPEG, "-v", "error", "-ss", f"{t}", "-i", str(path), "-frames:v", "1", "-f", "image2pipe", "-vcodec", "png", "pipe:1"], capture_output=True, check=True).stdout
    return np.asarray(Image.open(io.BytesIO(raw)).convert("RGB")).astype(int)


def test_hand_campaign_waits_then_makes_exactly_the_chosen_clip(client, app_ctx, sample_video):  # noqa: F811
    camp = client.post("/api/campaigns", json={"type": "logo", "name": "Long form viral", "brief": {"hook_overlay": {"enabled": True, "design": hooks.preset_design("yellow_tape").model_dump()}}}).json()
    assert client.post(f"/api/campaigns/{camp['id']}/logo?filename=brand.png", content=logo_png()).status_code == 200
    seed_transcript(app_ctx, sample_video)
    p = upload(client, sample_video).json()
    p = client.patch(f"/api/projects/{p['id']}", json={"campaign_id": camp["id"]}).json()
    assert p["by_hand"] is True
    app_ctx.settings.update({"picker": "claude"})

    job = client.post(f"/api/projects/{p['id']}/process", json={"options": {}}).json()["job_id"]
    assert wait_job(client, job, timeout=240)["status"] == "done"
    p = client.get(f"/api/projects/{p['id']}").json()
    assert (p["status"], p["clip_count"], p["pick_state"]) == ("ready", 0, "none")  # nothing picked, nothing for Claude

    body = {"start": 3.2, "end": 11.7, "snap": False, "hook": "He *never* saw this", "erase": [{"x": 0.3, "y": 0.3, "w": 0.4, "h": 0.4}]}
    shot = client.post(f"/api/projects/{p['id']}/preview-clip", json=body | {"t": 5.0})
    assert shot.status_code == 200 and shot.headers["content-type"] == "image/jpeg", shot.text
    assert client.get(f"/api/projects/{p['id']}").json()["clip_count"] == 0  # a preview makes nothing

    r = client.post(f"/api/projects/{p['id']}/clips", json=body)
    assert r.status_code == 200, r.text
    clip = r.json()
    assert (clip["start"], clip["end"], clip["title"]) == (3.2, 11.7, "He never saw this")
    for j in app_ctx.db.query("SELECT id FROM jobs WHERE kind = 'render'"):
        assert wait_job(client, j["id"], timeout=240)["status"] == "done"
    done = client.get(f"/api/clips/{clip['id']}").json()
    assert done["render_status"] == "done"
    assert done["analysis"]["output_duration"] == 8.5  # the chosen length: no dead-air cuts
    f = done["features"]
    assert (f["sfx"], f["music"], f["polish"]["jumpcut"], f["polish"]["zoom"], f["polish"]["progress"]) == ("off", "none", "off", "off", "off")
    assert f["captions"] and f["logo"] and f["hook_overlay"]["design"]["preset"] == "yellow_tape"
    assert f["hook_overlay"]["text"] == "He *never* saw this"

    path = app_ctx.db.one("SELECT render_path FROM clips WHERE id = ?", (clip["id"],))["render_path"]
    yellow = np.array([255, 214, 10])
    early = (np.abs(_frame(path, 1.0) - yellow).sum(-1) < 40).sum()
    late = (np.abs(_frame(path, 7.5) - yellow).sum(-1) < 40).sum()
    assert early > 3000 and early > 3 * late  # the hook's yellow box is there at the start and gone later

    # the editor can change the hook's look and take the boxes away again
    edit = {"erase": [], "hook_overlay": {"design": hooks.preset_design("comic").model_dump()}}
    changed = client.patch(f"/api/clips/{clip['id']}", json={"edit": edit}).json()
    assert changed["render_status"] == "stale" and changed["edit"]["erase"] == []
    assert changed["features"]["hook_overlay"]["design"]["preset"] == "comic" and changed["features"]["hook_overlay"]["text"] == "He *never* saw this"

    # processing again keeps the hand-made clip
    job = client.post(f"/api/projects/{p['id']}/process", json={"options": {}}).json()["job_id"]
    assert wait_job(client, job, timeout=240)["status"] == "done"
    assert [c["id"] for c in client.get(f"/api/projects/{p['id']}/clips").json()] == [clip["id"]]


def test_hook_preview_endpoints(client):  # noqa: F811
    s = client.get("/api/hook-styles").json()
    assert len(s["presets"]) == len(hooks.PRESETS) and {f["key"] for f in s["fonts"]} == set(hooks.FONTS)
    r = client.get("/api/hook-preview", params={"text": "Watch *this*", "design": json.dumps(s["presets"][3]["design"])})
    assert r.status_code == 200 and Image.open(io.BytesIO(r.content)).width == 720
    assert client.get("/api/hook-preview", params={"design": '{"font": "nope"}'}).status_code == 422


def test_render_downloads_the_full_video_when_a_section_fails(client, app_ctx, sample_video, monkeypatch):  # noqa: F811
    import shutil

    from clipstudio.cancel import NEVER
    from clipstudio.errors import MediaError
    from clipstudio.jobs import pipeline

    p = upload(client, sample_video).json()
    app_ctx.db.update("projects", p["id"], {"source_type": "url", "source_url": "https://example.com/v", "source_path": None})

    def refuse(*a, **k):
        raise MediaError("Couldn't access this video: ffmpeg exited with code 251")

    def fetch(url, dest_dir, **k):
        return shutil.copy(sample_video, dest_dir / "full.mp4") and dest_dir / "full.mp4"

    monkeypatch.setattr(pipeline.dl, "download_section", refuse)
    monkeypatch.setattr(pipeline.dl, "inspect", lambda *a, **k: {"duration": 60, "estimated_bytes": 1000})
    monkeypatch.setattr(pipeline.dl, "download", fetch)
    row = app_ctx.db.one("SELECT * FROM projects WHERE id = ?", (p["id"],))
    path, offset, width, height, _ = pipeline.media_for_clip(app_ctx, row, 1.0, 8.0, cancel=NEVER)
    assert path.name == "full.mp4" and offset == 0.0 and width > 0 and height > 0
    assert row["source_path"] == str(path)
    assert app_ctx.db.one("SELECT source_path FROM projects WHERE id = ?", (p["id"],))["source_path"] == str(path)
