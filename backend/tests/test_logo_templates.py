"""Logo templates: save a logo campaign's setup once, start new campaigns from it."""

import io
from pathlib import Path

from PIL import Image, ImageDraw

from tests.test_api import app_ctx, client  # noqa: F401


def logo_png() -> bytes:
    img = Image.new("RGBA", (400, 120), (0, 0, 0, 0))
    ImageDraw.Draw(img).rectangle((20, 20, 380, 100), fill=(255, 0, 0, 255))
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _saved_campaign(client):  # noqa: F811
    c = client.post("/api/campaigns", json={"type": "logo", "name": "Viral clips", "brief": {"min_duration": 8, "max_duration": 30, "caption_position": 0.76, "cpm": 2, "logo": {"mode": "free", "zone": "top_half", "x": 0.5, "y": 0.16, "width": 0.9}}}).json()
    r = client.post(f"/api/campaigns/{c['id']}/logo?filename=brand.png", content=logo_png())
    assert r.status_code == 200, r.text
    return c


def test_template_needs_a_logo_file(client):  # noqa: F811
    c = client.post("/api/campaigns", json={"type": "logo"}).json()
    r = client.post(f"/api/campaigns/{c['id']}/save-template", json={"name": "Empty"})
    assert r.status_code == 422 and "Upload the logo first" in r.text


def test_new_campaign_from_template_keeps_setup_and_own_logo(client, app_ctx):  # noqa: F811
    c = _saved_campaign(client)
    t = client.post(f"/api/campaigns/{c['id']}/save-template", json={"name": "Brand top"}).json()
    assert t["name"] == "Brand top" and t["brief"]["logo"]["has_file"] and "file" not in t["brief"]["logo"]
    assert t["brief"]["cpm"] is None  # pay belongs to one campaign
    assert client.post(f"/api/campaigns/{c['id']}/save-template", json={"name": "brand TOP"}).json()["id"] == t["id"]  # same name: replaced
    assert len(client.get("/api/logo-templates").json()) == 1
    assert client.get(f"/api/logo-templates/{t['id']}/preview").status_code == 200
    client.delete(f"/api/campaigns/{c['id']}")  # the template keeps its own copy of the logo

    new = client.post("/api/campaigns", json={"template": t["id"]}).json()
    b = new["brief"]
    assert new["name"] == "brand TOP campaign" and b["type"] == "logo" and b["logo"]["has_file"]
    assert (b["min_duration"], b["max_duration"], b["caption_position"]) == (8, 30, 0.76)
    assert (b["logo"]["zone"], b["logo"]["y"], b["logo"]["width"]) == ("top_half", 0.16, 0.9)
    stored = app_ctx.db.one("SELECT brief FROM campaigns WHERE id = ?", (new["id"],))["brief"]
    assert Path(stored["logo"]["file"]).parent.name == new["id"] and Path(stored["logo"]["file"]).exists()

    # a pasted brief changes what it names, and never the saved logo placement
    text = "Summer push\nVideos must be 15-60 seconds. Place the logo using the LOGO_PRE_PLACED template at the bottom."
    pasted = client.post("/api/campaigns", json={"template": t["id"], "text": text}).json()
    pb = pasted["brief"]
    assert pasted["name"] == "Summer push" and (pb["min_duration"], pb["max_duration"]) == (15, 60)
    assert (pb["logo"]["mode"], pb["logo"]["y"]) == ("free", 0.16)

    assert client.delete(f"/api/logo-templates/{t['id']}").status_code == 200
    assert client.get("/api/logo-templates").json() == []
    assert client.post("/api/campaigns", json={"template": t["id"]}).status_code == 404
    assert Path(stored["logo"]["file"]).exists()  # campaigns made from it are untouched
