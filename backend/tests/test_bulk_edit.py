"""Editing many clips at once: only what is sent changes, on top of each clip's own settings."""

from clipstudio.media import hooks
from tests.test_api import app_ctx, client, sample_video, seed_transcript, upload, wait_job  # noqa: F401


def test_bulk_edit_changes_only_what_is_sent(client, app_ctx, sample_video):  # noqa: F811
    seed_transcript(app_ctx, sample_video)
    p = upload(client, sample_video).json()
    job = client.post(f"/api/projects/{p['id']}/process", json={"options": {"auto_render": False}}).json()["job_id"]
    assert wait_job(client, job, timeout=240)["status"] == "done"
    made = client.post(f"/api/projects/{p['id']}/clips", json={"start": 2.0, "end": 14.0, "title": "A second clip", "render": False})
    assert made.status_code == 200, made.text
    one, two = client.get(f"/api/projects/{p['id']}/clips").json()[0]["id"], made.json()["id"]
    assert one != two
    own = hooks.preset_design("two_tone").model_dump()
    client.patch(f"/api/clips/{one}", json={"edit": {"hook_overlay": {"enabled": True, "design": own}, "caption_style": {"position": 0.9, "color": "#FF0000"}, "polish": {"emoji": True}}})
    client.patch(f"/api/clips/{two}", json={"edit": {"hook_overlay": {"enabled": False}}})

    def bulk(**body):
        r = client.post(f"/api/projects/{p['id']}/clips/bulk", json={"ids": [one, two], "render": False, **body})
        assert r.status_code == 200, r.text
        return r.json()["updated"]

    def clip(cid):
        return client.get(f"/api/clips/{cid}").json()

    # title size and place: each clip keeps its own look, a hidden title isn't switched on
    assert bulk(design_patch={"size": 0.05, "y": 0.8}) == 1
    design = clip(one)["features"]["hook_overlay"]["design"]
    assert (design["preset"], design["size"], design["y"], design["line_colors"]) == ("two_tone", 0.05, 0.8, own["line_colors"])
    assert clip(two)["features"]["hook_overlay"]["enabled"] is False
    assert bulk(design_patch={"y": None}) == 1 and clip(one)["features"]["hook_overlay"]["design"]["y"] is None
    assert bulk(design_patch={"y": None}) == 0  # already so
    assert client.post(f"/api/projects/{p['id']}/clips/bulk", json={"design_patch": {"size": 3}}).status_code == 422
    assert client.post(f"/api/projects/{p['id']}/clips/bulk", json={"design_patch": {"colour": "#fff"}}).status_code == 422

    # duration, captions, editing and end text stack on what each clip already has
    assert bulk(edit={"hook_overlay": {"duration": 6}, "caption_style": {"size": 0.07}, "polish": {"zoom": "off"}, "end_text": {"enabled": True, "text": "Follow for part 2", "duration": 3}}) == 2
    a, b = clip(one), clip(two)
    assert a["edit"]["caption_style"] == {"position": 0.9, "color": "#FF0000", "size": 0.07} and b["edit"]["caption_style"] == {"size": 0.07}
    assert a["features"]["hook_overlay"]["duration"] == 6 and a["features"]["hook_overlay"]["design"]["preset"] == "two_tone"
    assert a["features"]["polish"]["emoji"] is True and a["features"]["polish"]["zoom"] == "off"
    assert b["features"]["end_text"]["enabled"] and b["features"]["end_text"]["duration"] == 3 and b["features"]["hook_overlay"]["enabled"] is False

    # a new caption look drops the old customising but leaves captions where each clip had them
    assert bulk(edit={"caption_preset": "beast"}) == 2
    assert clip(one)["edit"]["caption_preset"] == "beast" and clip(one)["edit"]["caption_style"] == {"position": 0.9}
    assert not clip(two)["edit"].get("caption_style")

    # settings that belong to one clip are refused
    r = client.post(f"/api/projects/{p['id']}/clips/bulk", json={"edit": {"full_frame": [{"t0": 1, "t1": 2}]}})
    assert r.status_code in (400, 422) and "one clip" in r.json()["error"]
