"""Evaluation harness: how well do picks match a hand-labelled test set?

    python -m clipstudio.picking.eval <testset-dir> [--home DATA_DIR] [--from clips|candidates|local] [--k 8] [--json]

The test set is one folder per video, ``<testset-dir>/<video_id>/labels.json``::

    {"video": "<fingerprint or file name>", "campaign_notes": "...",
     "moments": [{"id": "m1", "start_window": [1828.0, 1834.0], "payoff_t": 1861.5, "note": "...", "must_include_payoff": true}]}

A pick *finds* a moment when its range overlaps the moment's start window and contains ``payoff_t``.
Boundary accuracy is the share of found moments whose pick starts inside ``start_window`` (and contains
the payoff). Picks come from the project's clips (what was made), its candidates (the ranked shortlist),
or ``local``: the funnel's local judge run now on the cached analysis (no clips are created).
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

K_DEFAULT = 8


@dataclass
class LabelMoment:
    id: str
    start_window: tuple[float, float]
    payoff_t: float
    must_include_payoff: bool = True
    note: str = ""


@dataclass
class LabelSet:
    video_id: str
    video: str
    moments: list[LabelMoment]
    campaign_notes: str = ""


@dataclass
class VideoResult:
    video_id: str
    n_moments: int
    found: list[str] = field(default_factory=list)
    boundary_ok: list[str] = field(default_factory=list)
    picks: int = 0
    approval: float | None = None
    trim_seconds: float | None = None
    compliance_fail: float | None = None
    error: str | None = None

    @property
    def recall(self) -> float:
        return len(self.found) / self.n_moments if self.n_moments else 0.0

    @property
    def boundary(self) -> float:
        return len(self.boundary_ok) / len(self.found) if self.found else 0.0


def load_testset(root: Path) -> list[LabelSet]:
    out = []
    for f in sorted(Path(root).glob("*/labels.json")):
        d = json.loads(f.read_text())
        ms = [LabelMoment(m["id"], (float(m["start_window"][0]), float(m["start_window"][1])), float(m["payoff_t"]), bool(m.get("must_include_payoff", True)), m.get("note", "")) for m in d.get("moments", [])]
        out.append(LabelSet(f.parent.name, str(d.get("video") or f.parent.name), ms, d.get("campaign_notes", "")))
    return out


def finds(pick: tuple[float, float], m: LabelMoment) -> bool:
    t0, t1 = pick
    overlaps_window = t0 <= m.start_window[1] and t1 >= m.start_window[0]
    has_payoff = t0 <= m.payoff_t <= t1 if m.must_include_payoff else True
    return overlaps_window and has_payoff


def evaluate(labels: LabelSet, picks: list[tuple[float, float]], k: int = K_DEFAULT) -> VideoResult:
    """Recall at k and boundary accuracy for one video. ``picks`` are in rank order."""
    top = picks[:k]
    r = VideoResult(labels.video_id, len(labels.moments), picks=len(top))
    for m in labels.moments:
        hit = [p for p in top if finds(p, m)]
        if not hit:
            continue
        r.found.append(m.id)
        if any(m.start_window[0] <= p[0] <= m.start_window[1] and p[0] <= m.payoff_t <= p[1] for p in hit):
            r.boundary_ok.append(m.id)
    return r


def approval_stats(db, clip_ids: list[str]) -> tuple[float | None, float | None]:
    """(share approved or posted without a trim, mean seconds trimmed per trimmed clip)."""
    if not clip_ids:
        return None, None
    approved = clean = 0
    trims: list[float] = []
    for cid in clip_ids:
        ev = db.query("SELECT kind, before, after FROM clip_events WHERE clip_id = ? ORDER BY at", (cid,))
        kinds = [e["kind"] for e in ev]
        if "approved" in kinds or "posted" in kinds:
            approved += 1
            if "trimmed" not in kinds:
                clean += 1
        for e in ev:
            if e["kind"] == "trimmed":
                b, a = e["before"] or {}, e["after"] or {}
                trims.append(abs((a.get("start") or 0) - (b.get("start") or 0)) + abs((a.get("end") or 0) - (b.get("end") or 0)))
    return (clean / len(clip_ids)), (sum(trims) / len(trims) if trims else 0.0)


def summary(results: list[VideoResult]) -> dict:
    ok = [r for r in results if r.error is None]
    n_m = sum(r.n_moments for r in ok)
    n_f = sum(len(r.found) for r in ok)
    n_b = sum(len(r.boundary_ok) for r in ok)
    appr = [r.approval for r in ok if r.approval is not None]
    comp = [r.compliance_fail for r in ok if r.compliance_fail is not None]
    return {
        "videos": len(ok),
        "moments": n_m,
        "recall_at_k": round(n_f / n_m, 4) if n_m else 0.0,
        "boundary_accuracy": round(n_b / n_f, 4) if n_f else 0.0,
        "first_pass_approval": round(sum(appr) / len(appr), 4) if appr else None,
        "compliance_fail_rate": round(sum(comp) / len(comp), 4) if comp else None,
        "errors": [{"video": r.video_id, "error": r.error} for r in results if r.error],
        "per_video": [{"video": r.video_id, "recall": round(r.recall, 4), "boundary": round(r.boundary, 4), "found": r.found, "picks": r.picks} for r in ok],
    }


def table(s: dict, k: int) -> str:
    lines = [f"{'video':<28} {'recall@' + str(k):>9} {'boundary':>9} {'picks':>6}"]
    for v in s["per_video"]:
        lines.append(f"{v['video'][:28]:<28} {v['recall']:>9.2f} {v['boundary']:>9.2f} {v['picks']:>6}")
    lines.append(f"{'ALL (' + str(s['videos']) + ' videos)':<28} {s['recall_at_k']:>9.2f} {s['boundary_accuracy']:>9.2f}")
    if s["first_pass_approval"] is not None:
        lines.append(f"first-pass approval: {s['first_pass_approval']:.2f}")
    if s["compliance_fail_rate"] is not None:
        lines.append(f"clips failing the brief: {s['compliance_fail_rate']:.2f}")
    for e in s["errors"]:
        lines.append(f"! {e['video']}: {e['error']}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------- picks from the app
def find_project(db, video: str) -> dict | None:
    for p in db.query("SELECT * FROM projects WHERE source_type != 'montage' ORDER BY created_at DESC"):
        names = {p.get("fingerprint") or "", Path(p.get("source_path") or "").name, p.get("name") or "", p.get("id")}
        if video in names:
            return p
    return None


def picks_for(ctx, project: dict, source: str) -> tuple[list[tuple[float, float]], list[str]]:
    """(ranges in rank order, clip ids) from clips, candidates, or a fresh local-judge run."""
    db = ctx.db
    if source == "clips":
        rows = db.query("SELECT id, start, \"end\" FROM clips WHERE project_id = ? ORDER BY rank", (project["id"],))
        return [(r["start"], r["end"]) for r in rows], [r["id"] for r in rows]
    if source == "candidates":
        rows = db.query("SELECT t0, t1 FROM candidates WHERE project_id = ? AND rank IS NOT NULL ORDER BY rank", (project["id"],))
        return [(r["t0"], r["t1"]) for r in rows], []
    if source == "local":
        from .funnel import local_ranges

        return local_ranges(ctx, project), []
    raise ValueError(source)


def run(ctx, testset: Path, source: str = "clips", k: int = K_DEFAULT, compliance: bool = False) -> dict:
    results: list[VideoResult] = []
    for ls in load_testset(testset):
        p = find_project(ctx.db, ls.video)
        if p is None:
            results.append(VideoResult(ls.video_id, len(ls.moments), error=f"no project for {ls.video!r}"))
            continue
        try:
            picks, ids = picks_for(ctx, p, source)
        except Exception as e:  # one broken video never stops the run
            results.append(VideoResult(ls.video_id, len(ls.moments), error=f"{e.__class__.__name__}: {e}"))
            continue
        r = evaluate(ls, picks, k)
        r.approval, r.trim_seconds = approval_stats(ctx.db, ids)
        if compliance and ids:
            from ..campaigns.service import compliance as comp

            fails = 0
            for cid in ids:
                clip = ctx.db.one("SELECT * FROM clips WHERE id = ?", (cid,))
                fails += comp(ctx, p, clip).get("status") == "fail"
            r.compliance_fail = fails / len(ids)
        results.append(r)
    return summary(results)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("testset", type=Path)
    ap.add_argument("--home", type=Path, default=None, help="app data folder (default: the app's)")
    ap.add_argument("--from", dest="source", choices=("clips", "candidates", "local"), default="clips")
    ap.add_argument("--k", type=int, default=K_DEFAULT)
    ap.add_argument("--compliance", action="store_true", help="also run the campaign check on every clip (slower)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    from ..config import Env
    from ..context import AppContext

    ctx = AppContext.create(Env(home=a.home) if a.home else None)
    s = run(ctx, a.testset, a.source, a.k, a.compliance)
    print(json.dumps(s, indent=1) if a.json else table(s, a.k))
    return 0


if __name__ == "__main__":
    sys.exit(main())
