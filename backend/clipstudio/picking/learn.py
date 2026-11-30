"""Stage 8: learning. Records what happens to every clip, so later stages can learn from it.

``record`` never raises: a failed log line must not break approving, trimming or posting a clip. The
``clip_events`` table has no foreign key to clips, so a deleted clip or project keeps its history.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from ..db import Database, new_id

log = logging.getLogger(__name__)

KINDS = ("created", "approved", "rejected", "trimmed", "retitled", "deleted", "posted", "stats", "rescued")


def channel_for(project: dict) -> str:
    """Where learning is pooled: the uploader for link sources, else the campaign, else ``local``."""
    up = ((project.get("extra") or {}).get("uploader") or "").strip()
    if project.get("source_type") == "url" and up:
        return up[:120]
    if project.get("campaign_id"):
        return f"campaign:{project['campaign_id']}"
    return "local"


def record(db: Database, clip_id: str, kind: str, before: dict | None = None, after: dict | None = None, actor: str = "user", *, project_id: str | None = None, candidate_id: str | None = None, channel: str | None = None, enabled: bool = True) -> None:
    if not enabled:
        return
    try:
        if project_id is None or candidate_id is None or channel is None:
            row = db.one("SELECT c.project_id, c.candidate_id, p.channel, p.extra, p.source_type, p.campaign_id FROM clips c LEFT JOIN projects p ON p.id = c.project_id WHERE c.id = ?", (clip_id,))
            if row:
                project_id = project_id or row["project_id"]
                candidate_id = candidate_id if candidate_id is not None else row.get("candidate_id")
                channel = channel or row.get("channel") or channel_for(row)
        db.insert("clip_events", {"id": new_id(), "clip_id": clip_id, "project_id": project_id, "candidate_id": candidate_id, "channel": channel, "kind": kind, "actor": actor, "before": before or {}, "after": after or {}, "at": time.time()})
    except Exception:  # logging must never break the action it records
        log.exception("Could not record clip event %s for %s", kind, clip_id)


def record_ctx(ctx: Any, clip_id: str, kind: str, before: dict | None = None, after: dict | None = None, actor: str = "user", **kw) -> None:
    """``record`` gated by the ``learn`` setting."""
    try:
        enabled = ctx.settings.get().learn
    except Exception:
        enabled = True
    record(ctx.db, clip_id, kind, before, after, actor, enabled=enabled, **kw)


def clip_snapshot(clip: dict) -> dict:
    return {k: clip.get(k) for k in ("start", "end", "status", "title", "hook", "score", "rank")} | {"origin": (clip.get("analysis") or {}).get("origin")}


def events(db: Database, clip_id: str) -> list[dict]:
    return db.query("SELECT * FROM clip_events WHERE clip_id = ? ORDER BY at", (clip_id,))


def _json(v: Any) -> str:
    return json.dumps(v, default=str)


# ----------------------------------------------------------------------------- memory block (stage 8)
def _clip_ranges(db: Database, channel: str) -> dict[str, tuple[float, float]]:
    """Last known (start, end) of every clip seen on a channel, from its created/trimmed events."""
    out: dict[str, tuple[float, float]] = {}
    for e in db.query("SELECT clip_id, kind, after FROM clip_events WHERE channel = ? AND kind IN ('created', 'trimmed') ORDER BY at", (channel,)):
        a = e["after"] or {}
        if "start" in a and "end" in a:
            out[e["clip_id"]] = (float(a["start"]), float(a["end"]))
    return out


def memory_block(db: Database, channel: str | None, campaign_id: str | None = None) -> str:
    """About 120 tokens on what this channel's user approves, trims and drops; empty when there's no history."""
    import numpy as np
    from collections import Counter

    if not channel:
        return ""
    ev = db.query("SELECT clip_id, kind, actor, before, after FROM clip_events WHERE channel = ? ORDER BY at", (channel,))
    if not ev:
        return ""
    ranges = _clip_ranges(db, channel)
    approved = {e["clip_id"] for e in ev if e["kind"] in ("approved", "posted")}
    # only the user's own deletes judge a clip; "system" (re-processing, verify, project deleted) and "claude" (its own drops) do not
    rejected = {e["clip_id"] for e in ev if e["kind"] == "rejected" or (e["kind"] == "deleted" and e["actor"] == "user")} - approved
    n_camp = 0
    if campaign_id:
        n_camp = (db.one("SELECT COUNT(DISTINCT e.clip_id) AS n FROM clip_events e JOIN projects p ON p.id = e.project_id WHERE p.campaign_id = ? AND e.kind IN ('approved','posted')", (campaign_id,)) or {}).get("n") or 0
    head = f"[MEMORY channel={channel[:40]} n={len(approved)}" + (f" | campaign n={n_camp}" if campaign_id else "") + "]"
    lines = [head]
    al = [ranges[c][1] - ranges[c][0] for c in approved if c in ranges]
    rl = [ranges[c][1] - ranges[c][0] for c in rejected if c in ranges]
    if len(al) >= 3:
        lo, med, hi = np.percentile(al, [10, 50, 90])
        s = f"- Approved length {lo:.0f}-{hi:.0f} s (median {med:.0f})."
        if len(rl) >= 3:
            s += f" Rejected median {np.median(rl):.0f} s."
        lines.append(s)
    trims = [e for e in ev if e["kind"] == "trimmed"]
    if trims:
        earlier = [e for e in trims if (e["after"] or {}).get("start", 0) < (e["before"] or {}).get("start", 0) - 0.05]
        if earlier:
            secs = np.median([(e["before"]["start"] - e["after"]["start"]) for e in earlier])
            lines.append(f"- You move starts earlier by about {secs:.0f} s on {len(earlier)} of {len(trims)} trims.")
        else:
            lines.append(f"- {len(trims)} trims, none moving the start earlier.")
    codes = Counter(r["code"] for r in db.query("SELECT j.code FROM judgments j JOIN projects p ON p.id = j.project_id WHERE p.channel = ? AND j.code IS NOT NULL ORDER BY j.created_at DESC LIMIT 60", (channel,)))
    if codes:
        lines.append("- Recent drop reasons on this channel: " + ", ".join(f"{c} x{n}" for c, n in codes.most_common(3)) + ".")
    rescued = sum(1 for e in ev if e["kind"] == "rescued")
    if rescued:
        lines.append(f"- Rescued from skipped: {rescued}.")
    return "\n".join(lines) if len(lines) > 1 else ""


def taste_proposals(ctx) -> list:
    """Phase 5: windows nearest this channel's approved clips. Not built yet; the proposer stays silent."""
    return []
