"""Logo templates: a logo campaign's setup, saved once and reused for new campaigns.

A template keeps everything that shapes the videos (the logo file and its placement, clip length,
captions, text rules, style) and leaves out what belongs to one campaign (name, link, pay, the pasted
brief, sound files). It owns a copy of the logo files in ``<campaigns>/templates/<id>/``, so deleting
the campaign it came from doesn't break it, and every campaign made from it gets its own copy.
"""

from __future__ import annotations

import shutil
import time
from pathlib import Path

from ..db import new_id
from ..errors import InvalidInput, NotFound
from .models import Brief, SoundRule

PER_CAMPAIGN = ("name", "url", "cpm", "min_views", "max_payout", "raw_brief", "brief_sources", "youtube")
PREVIEWS = ("logo_preview.png", "logo_preview_crop.png")


def _dir(c, tid: str) -> Path:
    return c.paths.campaigns / "templates" / tid


def _copy_logo(src: str, dest_dir: Path) -> str:
    """Copy a logo and its preview images into ``dest_dir``; returns the new logo path."""
    source = Path(src)
    dest_dir.mkdir(parents=True, exist_ok=True)
    for old in dest_dir.glob("logo*"):
        old.unlink(missing_ok=True)
    dest = dest_dir / source.name
    shutil.copy2(source, dest)
    for name in PREVIEWS:
        if source.with_name(name).exists():
            shutil.copy2(source.with_name(name), dest_dir / name)
    return str(dest)


def get(c, tid: str) -> dict:
    row = c.db.one("SELECT * FROM logo_templates WHERE id = ?", (tid,))
    if row is None:
        raise NotFound("Logo template not found")
    return row


def list_all(c) -> list[dict]:
    return c.db.query("SELECT * FROM logo_templates ORDER BY updated_at DESC")


def save(c, campaign: dict, name: str) -> dict:
    """Save a campaign's setup as a template. A template with the same name is replaced."""
    name = " ".join(name.split())[:100]
    if not name:
        raise InvalidInput("Give the template a name.")
    brief = Brief.model_validate(campaign["brief"])
    if brief.logo.mode == "none" or not brief.logo.file or not Path(brief.logo.file).exists():
        raise InvalidInput("Upload the logo first: a logo template is saved with its file.")
    old = c.db.one("SELECT * FROM logo_templates WHERE lower(name) = lower(?)", (name,))
    tid = old["id"] if old else new_id()
    blank = Brief()
    kept = brief.model_copy(update={k: getattr(blank, k) for k in PER_CAMPAIGN} | {"type": "logo", "sounds": [], "sound_rule": SoundRule() if brief.sound_rule.mode == "burn" else brief.sound_rule})
    kept = kept.model_copy(update={"logo": brief.logo.model_copy(update={"file": _copy_logo(brief.logo.file, _dir(c, tid))})})
    now = time.time()
    if old:
        c.db.execute("DELETE FROM logo_templates WHERE id = ?", (tid,))
    c.db.insert("logo_templates", {"id": tid, "name": name, "brief": kept.model_dump(), "created_at": old["created_at"] if old else now, "updated_at": now})
    return get(c, tid)


def brief_for(c, tid: str, campaign_id: str) -> Brief:
    """The template's brief for a new campaign, with the logo copied into that campaign's folder."""
    brief = Brief.model_validate(get(c, tid)["brief"])
    if not brief.logo.file or not Path(brief.logo.file).exists():
        raise InvalidInput("This template's logo file is missing. Save the template again from a campaign.")
    return brief.model_copy(update={"logo": brief.logo.model_copy(update={"file": _copy_logo(brief.logo.file, c.paths.campaigns / campaign_id)})})


def delete(c, tid: str) -> None:
    get(c, tid)
    c.db.execute("DELETE FROM logo_templates WHERE id = ?", (tid,))
    shutil.rmtree(_dir(c, tid), ignore_errors=True)
