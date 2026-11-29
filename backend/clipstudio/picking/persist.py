"""Candidates in the database: ids ("C12") are sequential per project and never reused."""

from __future__ import annotations

import time

from ..db import Database
from .proposers import RESUME_IOU, iou
from .types import Moment, Option


def load_moments(db: Database, project_id: str) -> list[Moment]:
    out = []
    for r in db.query("SELECT * FROM candidates WHERE project_id = ? AND kind != 'tombstone' ORDER BY n", (project_id,)):
        f = dict(r["features"] or {})
        meta = f.pop("_meta", {}) if isinstance(f.get("_meta"), dict) else {}
        b = r["boundary"] or {}
        m = Moment(r["cid"], r["t0"], r["t1"], r["s0"], r["s1"], r["kind"], list(r["found_by"] or []), list(r["families"] or []), f, r["score"], r["rank"] or 0, r["shown_round"],
                   [Option.from_dict(o) for o in b.get("start", [])], [Option.from_dict(o) for o in b.get("end", [])], bool(r["exploration"]), meta=meta)
        m.meta["clip_id"] = r["clip_id"]
        m.meta["created_round"] = r["created_round"]
        out.append(m)
    return out


def _row(m: Moment) -> dict:
    meta = {k: v for k, v in m.meta.items() if k not in ("clip_id", "created_round")}
    return {
        "t0": m.t0, "t1": m.t1, "s0": m.s0, "s1": m.s1, "kind": m.kind,
        "found_by": m.found_by, "families": m.families,
        "features": {**m.features, "_meta": meta},
        "score": m.score, "rank": m.rank or None, "shown_round": m.shown_round, "exploration": int(m.exploration),
        "boundary": {"start": [o.as_dict() for o in m.start_opts], "end": [o.as_dict() for o in m.end_opts]},
    }


def save_moments(db: Database, project_id: str, moments: list[Moment], *, round: int = 0) -> list[Moment]:
    """Insert new moments (merging into an existing candidate when their IoU is ≥ RESUME_IOU, never
    duplicating one) and give each its id. Returns the moments with ids, merged ones carrying the old id."""
    existing = load_moments(db, project_id)
    n = (db.one("SELECT MAX(n) AS n FROM candidates WHERE project_id = ?", (project_id,)) or {}).get("n") or 0
    now = time.time()
    out = []
    for m in moments:
        if m.id:
            out.append(m)
            continue
        twin = next((e for e in existing if iou(m.t0, m.t1, e.t0, e.t1) >= RESUME_IOU), None)
        if twin is not None:
            twin.found_by = list(dict.fromkeys([*twin.found_by, *m.found_by]))
            twin.families = list(dict.fromkeys([*twin.families, *m.families]))
            twin.features["proposer_count"] = float(len(twin.found_by))
            twin.features["family_count"] = float(len(twin.families))
            twin.features["peak"] = max(twin.features.get("peak", 0.0), m.features.get("peak", 0.0))
            for k, v in m.meta.items():
                twin.meta.setdefault(k, v)
            db.execute("UPDATE candidates SET found_by = ?, families = ?, features = ? WHERE project_id = ? AND cid = ?", (*[__import__("json").dumps(x) for x in (twin.found_by, twin.families, {**twin.features, "_meta": {k: v for k, v in twin.meta.items() if k not in ("clip_id", "created_round")}})], project_id, twin.id))
            out.append(twin)
            continue
        n += 1
        m.id = f"C{n}"
        db.insert("candidates", {"project_id": project_id, "cid": m.id, "n": n, **_row(m), "created_round": round, "created_at": now})
        existing.append(m)
        out.append(m)
    return list({m.id: m for m in out}.values())


def update_moment(db: Database, project_id: str, m: Moment) -> None:
    import json

    r = _row(m)
    cols = ", ".join(f'"{k}" = ?' for k in r)
    vals = [json.dumps(v) if isinstance(v, (dict, list)) else v for v in r.values()]
    db.execute(f"UPDATE candidates SET {cols} WHERE project_id = ? AND cid = ?", (*vals, project_id, m.id))


def link_clip(db: Database, project_id: str, cid: str, clip_id: str) -> None:
    db.execute("UPDATE candidates SET clip_id = ? WHERE project_id = ? AND cid = ?", (clip_id, project_id, cid))


def drop_clip(db: Database, project_id: str, cid: str, clip_id: str, why: str) -> None:
    """The app removed a candidate's clip. Point the candidate at another clip of its own if it has one;
    otherwise remember why, so the moment is listed with the skipped ones."""
    other = db.one("SELECT id FROM clips WHERE project_id = ? AND candidate_id = ? AND id != ? ORDER BY rank LIMIT 1", (project_id, cid, clip_id))
    m = next((x for x in load_moments(db, project_id) if x.id == cid), None)
    if m is None:
        return
    if other:
        link_clip(db, project_id, cid, other["id"])
        return
    m.meta["app_dropped"] = why
    update_moment(db, project_id, m)
    db.execute("UPDATE candidates SET clip_id = NULL WHERE project_id = ? AND cid = ?", (project_id, cid))


def clear(db: Database, project_id: str) -> None:
    """Forget a project's candidates (the transcript changed). Numbering continues from the old maximum."""
    n = (db.one("SELECT MAX(n) AS n FROM candidates WHERE project_id = ?", (project_id,)) or {}).get("n") or 0
    db.execute("DELETE FROM candidates WHERE project_id = ?", (project_id,))
    if n:  # keep a tombstone so ids are never reused
        db.insert("candidates", {"project_id": project_id, "cid": f"_n{n}", "n": n, "t0": 0, "t1": 0, "kind": "tombstone", "created_at": time.time()})
