"""Gaming framing (character tracking, 4:3), title-line looks and where the title's words come from."""

import cv2
import numpy as np
import pytest
from PIL import ImageColor

from clipstudio.media import gametrack, hooks
from clipstudio.media.gametrack import Box, GameScan, plan_view
from clipstudio.media.render import RenderSpec, game_panels, render_clip
from tests.test_api import app_ctx, client, sample_video, seed_transcript, upload, wait_job  # noqa: F401

SRC_W, SRC_H, CROP_W = 1920, 1080, 1440
CAM = [0.0, 0.0, 0.2, 0.3]
FPS = gametrack.SAMPLE_FPS


def person(cx: float, *, w: float = 0.08, h: float = 0.4, y1: float = 0.85) -> Box:
    return Box(gametrack.PERSON, 0.9, cx - w / 2, y1 - h, cx + w / 2, y1)


def webcam_face() -> Box:
    return Box(gametrack.PERSON, 0.9, 0.04, 0.05, 0.14, 0.28)


def scan_of(frames: list[list[Box]]) -> GameScan:
    return GameScan([i / FPS for i in range(len(frames))], frames, [[None] * len(f) for f in frames], [])


def plan(frames, *, cam=None, **kw):
    return plan_view(scan_of(frames), src_w=SRC_W, src_h=SRC_H, crop_w=CROP_W, crop_h=SRC_H, cam=cam, duration=len(frames) / FPS, out_fps=30, **kw)


def inside_at(view, t: float, box: Box) -> bool:
    x = view.crop.xs[min(len(view.crop.xs) - 1, int(t * 30))]
    return x <= box.x0 * SRC_W + 2 and box.x1 * SRC_W <= x + CROP_W + 2


def test_the_camera_keeps_the_whole_character_inside_the_crop():
    # walks from the far left to the far right: farther than a 4:3 crop can hold in one place
    frames = [[person(0.08 + 0.84 * i / 63)] for i in range(64)]
    view = plan(frames)
    assert all(inside_at(view, i / FPS, f[0]) for i, f in enumerate(frames))
    assert view.stats["followed"] == 1.0 and view.stats["cut_off"] == 0.0 and not view.full
    assert np.abs(np.diff(view.crop.xs)).max() < 60  # it pans, it doesn't jump


def test_a_short_loss_is_bridged_and_a_long_one_shows_the_whole_frame():
    here = [person(0.7)]
    view = plan([here] * 16 + [[]] * 4 + [here] * 16)
    assert not view.full and view.stats["followed"] == 1.0
    view = plan([here] * 16 + [[]] * 32 + [here] * 16)  # a map or phone screen for four seconds
    assert len(view.full) == 1
    a, b = view.full[0]
    assert a == pytest.approx(2.0, abs=0.15) and b == pytest.approx(6.0, abs=0.15)


def test_driving_follows_the_car_not_the_passers_by():
    car = Box(2, 0.9, 0.5, 0.55, 0.78, 0.9)
    pedestrian = person(0.45, w=0.02, h=0.15, y1=0.6)  # near the middle, but small beside the car
    far = person(0.03, w=0.02, h=0.14, y1=0.6)
    view = plan([[car, pedestrian, far]] * 32)
    assert all(inside_at(view, i / FPS, car) for i in range(32)) and view.crop.xs.min() > (SRC_W - CROP_W) / 2
    view = plan([[far]] * 32)  # nobody but a passer-by out at the side: stay in the middle
    assert view.stats["followed"] == 0 and view.crop.xs[0] == (SRC_W - CROP_W) // 2


def test_the_webcam_face_is_never_followed():
    me, other = webcam_face(), person(0.75)
    view = plan([[me, other]] * 32, cam=CAM)
    assert all(inside_at(view, i / FPS, other) for i in range(32))
    assert view.crop.xs[0] > (SRC_W - CROP_W) / 2


def test_the_video_cutting_away_from_the_webcam_takes_over_the_screen():
    game = [webcam_face(), person(0.5)]
    close_up = [Box(gametrack.PERSON, 0.9, 0.05, 0.0, 0.95, 1.0)]  # a full-screen face
    view = plan([game] * 40 + [close_up] * 24, cam=CAM)
    assert view.takeover and view.takeover[0][0] == pytest.approx(5.0, abs=0.15)
    assert not view.full


def test_marked_moments_show_the_whole_frame():
    view = plan([[person(0.5)]] * 48, forced_full=[(1.0, 3.0)])
    assert view.full and view.full[0][0] == pytest.approx(1.0, abs=0.15) and view.full[0][1] == pytest.approx(3.0, abs=0.15)


def test_gaming_panels_keep_the_stream_webcam_size_above_a_4_3_picture():
    stream = {"cam": CAM, "cam_height": 0.38}
    p, s = game_panels("game43", 1080, 1920, stream), game_panels("stream", 1080, 1920, stream)
    assert (p.cam_y, p.cam_h, p.game_y, p.game_h) == (0, 730, 730, 810) and p.cam_h == s.cam_h
    assert game_panels("game43", 1080, 1920, {"cam": CAM, "cam_height": 0.7}).cam_h == 1110  # the picture always fits
    p = game_panels("game43", 1080, 1920, None)  # no webcam: the picture sits in the middle
    assert p.cam_h == 0 and p.game_y == (1920 - 810) // 2


@pytest.mark.parametrize("cam", [None, CAM])
def test_gaming_4_3_render_follows_the_character(cam, sample_video, tmp_path, monkeypatch):  # noqa: F811
    seen = []

    class FakeDetector:
        def __init__(self, model):
            pass

        def __call__(self, frame):
            seen.append(1)
            n = len(seen)
            found = [person(0.8)] if n < 12 else []  # the character, then a "map"
            return found + ([webcam_face()] if cam else [])

    monkeypatch.setattr(gametrack, "ensure_model", lambda folder, **k: folder / "fake.onnx")
    monkeypatch.setattr(gametrack, "Detector", FakeDetector)
    spec = RenderSpec(
        src=sample_video, start=1.0, end=5.0, src_w=640, src_h=360, src_fps=25, has_audio=True, height=720, layout="game43",
        stream={"cam": cam, "cam_height": 0.38} if cam else None, detector_dir=tmp_path, captions=False, encoder="x264", x264_preset="ultrafast",
    )
    out = tmp_path / "game.mp4"
    res = render_clip(spec, out)
    video = cv2.VideoCapture(str(out))
    size = (video.get(cv2.CAP_PROP_FRAME_WIDTH), video.get(cv2.CAP_PROP_FRAME_HEIGHT))
    video.release()
    assert res.layout_used == "game43" and size == (720, 1280)
    assert res.game and res.game["samples"] > 20 and 0 < res.game["followed"] < 1 and res.game["full"] > 0 and res.game["cut_off"] == 0.0


# ----------------------------------------------------------------------------- title lines
@pytest.mark.parametrize("box", ["none", "lines", "card", "bar", "marker"])
@pytest.mark.parametrize("key", list(hooks.PRESETS))
def test_no_look_hides_its_letters_in_its_box(key, box):
    """Adding a box to a white-text look once gave a blank white label."""
    d = hooks.preset_design(key).model_copy(update={"box": box, "box_opacity": 1.0})
    for i in range(hooks.MAX_LINES):
        text, hot, behind = hooks._line_colours(d, i)
        if behind is None:
            continue
        for colour in (text, hot):
            edged = d.outline >= 0.04 and hooks.contrast(colour, d.outline_color) >= hooks.CLASH
            assert edged or hooks.contrast(colour, behind) >= hooks.CLASH, f"{key} / {box}: {colour} on {behind}"
    assert hooks.render("He *never* saw|this coming", d, 720, 1280) is not None


def test_white_text_given_a_white_box_is_still_drawn():
    d = hooks.HookDesign(color="#FFFFFF", accent="#FFFFFF", box="lines", box_color="#FFFFFF")
    a = np.asarray(hooks.render("Wait for it", d, 720, 1280))
    solid = a[a[..., 3] > 240][:, :3].astype(int)
    dark = (solid.sum(1) < 200).sum()
    white = (np.abs(solid - np.array(ImageColor.getrgb("#FFFFFF"))).sum(1) < 12).sum()
    assert white > 1000 and dark > 300


def test_title_lines_break_where_asked_and_stay_readable_in_landscape():
    d = hooks.preset_design("two_tone")
    assert d.whole_clip
    assert hooks.block_height("Top line|Bottom line", d) > hooks.block_height("Top", d.model_copy(update={"line_colors": []})) * 1.5
    assert hooks.plain("Top|*Bottom*") == "Top Bottom"
    portrait = hooks.block_height("Big heist", d, 1080, 1920) * 1920
    landscape = hooks.block_height("Big heist", d, 1920, 1080) * 1080
    assert landscape == pytest.approx(portrait, rel=0.05)  # same letters, not shrunk with the frame's height


# ----------------------------------------------------------------------------- what the title says
def test_title_source_defaults_to_the_clip_title_and_can_be_changed_in_bulk(client, app_ctx, sample_video):  # noqa: F811
    camp = client.post("/api/campaigns", json={"name": "Gaming", "brief": {"hook_overlay": {"enabled": True}}}).json()
    seed_transcript(app_ctx, sample_video)
    p = upload(client, sample_video).json()
    job = client.post(f"/api/projects/{p['id']}/process", json={"options": {"auto_render": False}}).json()["job_id"]
    assert wait_job(client, job, timeout=240)["status"] == "done"
    clips = client.get(f"/api/projects/{p['id']}/clips").json()
    cid = clips[0]["id"]
    app_ctx.db.update("clips", cid, {"title": "The wall jump", "hook": "He almost made it"})
    client.patch(f"/api/projects/{p['id']}", json={"campaign_id": camp["id"]})

    def hook():
        return client.get(f"/api/clips/{cid}").json()["features"]["hook_overlay"]

    def brief(**over):
        body = client.get(f"/api/campaigns/{camp['id']}").json()["brief"]
        body["hook_overlay"] |= over
        r = client.patch(f"/api/campaigns/{camp['id']}", json={"brief": body})
        assert r.status_code == 200, r.text

    def bulk(source):
        r = client.post(f"/api/projects/{p['id']}/clips/bulk", json={"hook_source": source, "scope": "all", "render": False})
        assert r.status_code == 200 and r.json()["updated"] == len(clips), r.text

    assert (hook()["source"], hook()["text"]) == ("title", "The wall jump")  # the default
    brief(text="Wait for it")  # an older campaign with its own words keeps them
    assert (hook()["source"], hook()["text"]) == ("custom", "Wait for it")
    brief(source="title")  # choosing the title wins over the stored words
    assert hook()["text"] == "The wall jump"
    brief(source="hook")
    assert hook()["text"] == "He almost made it"

    client.patch(f"/api/clips/{cid}", json={"edit": {"hook_overlay": {"text": "My *own* words"}}})
    assert hook()["source"] == "custom" and "own" in hook()["text"]
    bulk("title")
    assert hook()["text"] == "The wall jump"
    bulk("campaign")
    assert (hook()["source"], hook()["text"]) == ("hook", "He almost made it")
    bulk("none")
    assert hook()["enabled"] is False

    marked = client.patch(f"/api/clips/{cid}", json={"edit": {"layout": "game43", "full_frame": [{"t0": 3.0, "t1": 5.0}]}}).json()
    assert marked["edit"]["layout"] == "game43" and marked["edit"]["full_frame"] == [{"t0": 3.0, "t1": 5.0}]
    cleared = client.patch(f"/api/clips/{cid}", json={"edit": {"full_frame": []}}).json()
    assert cleared["edit"]["full_frame"] == []

    # 4:3 gaming adds no title by itself; turning it on for the clip brings the clip's title
    bulk("campaign")
    assert hook()["enabled"] is False
    # a title placed by hand on the clip counts as asking for it
    placed = hooks.preset_design("two_tone").model_copy(update={"y": 0.56}).model_dump()
    client.patch(f"/api/clips/{cid}", json={"edit": {"hook_overlay": {"design": placed}}})
    assert hook()["enabled"] is True and hook()["text"] == "He almost made it" and hook()["design"]["y"] == 0.56  # the campaign says: hook line
