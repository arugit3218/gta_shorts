"""Reason codes: what a verdict changes at once (that card), and for the rest of the job once enough
similar verdicts agree, so one opinion can't bias the whole job. Every adjustment is logged in
``director_rounds`` (auditable, and undone by clearing ``projects.extra.pick.params``)."""

from __future__ import annotations

import time
from collections import Counter

from ..analysis.lexicon import content_tokens
from ..db import Database, new_id
from .ranker import DEFAULT_WEIGHTS, MMR_LAMBDA, moment_text
from .structure import Structure
from .types import Moment

MAX_ROUNDS = 2
LOOSEN = 0.7
FEEDBACK_CARDS = 10
REASON_MIN_VERDICTS = {"needs_context": 2, "slow_start": 2, "duplicate_point": 2, "too_long": 2, "too_short": 2, "off_brief": 3, "weak": 3}
DUP_JACCARD = 0.4
UNSAFE_JACCARD = 0.5
UNSAFE_DEMOTE = 0.5
WEAK_CREDIT = 0.7
HOOK_BUMP = 0.05
LAMBDA_STEP = 0.1
LENGTH_SHIFT = 0.2
BRIEF_BOOST = 1.5


def _toks(m: Moment, st: Structure) -> set[str]:
    return set(content_tokens(moment_text(m, st)))


def _jac(a: set[str], b: set[str]) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def apply_immediate(m: Moment, verdict: dict, moments: list[Moment], st: Structure, params: dict) -> list[dict]:
    """The at-once effect of one verdict on its card (and, for two codes, on look-alikes). Returns notes."""
    code = verdict.get("code")
    notes: list[dict] = []
    if code == "needs_context":
        earlier = [o for o in m.start_opts if not o.cold_open and o.t < next((x.t for x in m.start_opts if x.id == m.meta.get("default_start", "s0")), m.t0) - 0.05]
        if earlier:
            m.meta["default_start"] = max(earlier, key=lambda o: o.t).id
            notes.append({"id": m.id, "what": f"default start moved to {m.meta['default_start']} (more lead-in)"})
    elif code == "slow_start":
        cur = next((x.t for x in m.start_opts if x.id == m.meta.get("default_start", "s0")), m.t0)
        cold = next((o for o in m.start_opts if o.cold_open), None)
        later = [o for o in m.start_opts if not o.cold_open and o.t > cur + 0.05]
        pick = min(later, key=lambda o: o.t) if later else cold
        if pick:
            m.meta["default_start"] = pick.id
            notes.append({"id": m.id, "what": f"default start moved to {pick.id}"})
    elif code == "no_payoff":
        cur = next((x for x in m.end_opts if x.id == m.meta.get("default_end", "e0")), None)
        later = [o for o in m.end_opts if cur is None or o.t > cur.t + 0.05]
        if later:
            m.meta["default_end"] = min(later, key=lambda o: o.t).id
            notes.append({"id": m.id, "what": f"end moved to {m.meta['default_end']}"})
        else:
            m.meta["weak"] = True
    elif code == "duplicate_point":
        mine = _toks(m, st)
        for o in moments:
            if o is not m and o.shown_round is None and _jac(mine, _toks(o, st)) > DUP_JACCARD:
                o.meta["excluded"] = f"near-duplicate of {m.id}"
                notes.append({"id": o.id, "what": f"dropped as a near-duplicate of {m.id}"})
    elif code in ("too_long", "too_short"):
        lo_hi = params.get("brief_range")
        if lo_hi and m.start_opts and m.end_opts:
            mid = (lo_hi[0] + lo_hi[1]) / 2
            best = min(((s, e) for s in m.start_opts for e in m.end_opts if e.t > s.t), key=lambda p: abs((p[1].t - p[0].t) - mid), default=None)
            if best:
                m.meta["default_start"], m.meta["default_end"] = best[0].id, best[1].id
                notes.append({"id": m.id, "what": f"options {best[0].id}/{best[1].id} fit the brief's length best"})
    elif code == "unsafe_for_brand":
        mine = _toks(m, st)
        tags = set(m.meta.get("lanes") or [])
        demote = dict(params.get("demote") or {})
        for o in moments:
            if o is m:
                continue
            if _jac(mine, _toks(o, st)) > UNSAFE_JACCARD or (tags and tags == set(o.meta.get("lanes") or [])):
                demote[o.id] = round(demote.get(o.id, 1.0) * UNSAFE_DEMOTE, 3)
        params["demote"] = demote
    if verdict.get("v") == "drop":
        m.meta["dropped"] = code or "not chosen"
    return notes


def aggregate_codes(db: Database, project_id: str) -> Counter:
    return Counter(r["code"] for r in db.query("SELECT code FROM judgments WHERE project_id = ? AND code IS NOT NULL", (project_id,)))


def rest_of_job(codes: Counter, moments: list[Moment], db: Database, project_id: str, brief, params: dict) -> tuple[dict, dict]:
    """Job-wide parameters from the codes so far. Returns (params, the adjustments this call made)."""
    p = dict(params)
    made: dict = {}
    w = dict(p.get("weights") or DEFAULT_WEIGHTS)

    def hit(code: str) -> bool:
        return codes.get(code, 0) >= REASON_MIN_VERDICTS[code] and code not in (p.get("applied") or [])

    applied = list(p.get("applied") or [])
    if hit("needs_context"):
        p["lead_extra"] = int(p.get("lead_extra") or 0) + 1
        made["lead_extra"] = p["lead_extra"]
        applied.append("needs_context")
    if hit("slow_start"):
        w["hook"] = w.get("hook", 0) + HOOK_BUMP
        made["hook_weight"] = round(w["hook"], 3)
        applied.append("slow_start")
    if hit("duplicate_point"):
        p["lam"] = round(max(0.3, float(p.get("lam", MMR_LAMBDA)) - LAMBDA_STEP), 2)
        made["lambda"] = p["lam"]
        applied.append("duplicate_point")
    if hit("off_brief"):
        w["brief_match"] = w.get("brief_match", 0) * BRIEF_BOOST
        made["brief_match_weight"] = round(w["brief_match"], 3)
        if brief is not None:
            q = [t for t, _ in Counter(content_tokens(" ".join([brief.content_notes or "", brief.name or "", *(brief.rules or [])]))).most_common(6)]
            p["queries"] = list(dict.fromkeys([*(p.get("queries") or []), *q]))
            made["queries"] = p["queries"]
        applied.append("off_brief")
    shift = 0.0
    if hit("too_long"):
        shift -= LENGTH_SHIFT
        applied.append("too_long")
    if hit("too_short"):
        shift += LENGTH_SHIFT
        applied.append("too_short")
    if shift:
        p["length_shift"] = round(float(p.get("length_shift") or 0) + shift, 2)
        made["length_shift"] = p["length_shift"]
    # weak: three weak drops on moments sharing one evidence family discount that family's agreement credit
    weak_ids = {r["cid"] for r in db.query("SELECT cid FROM judgments WHERE project_id = ? AND code = 'weak'", (project_id,))}
    fam = Counter(f for m in moments if m.id in weak_ids for f in m.families)
    credit = dict(p.get("family_credit") or {})
    for f, n in fam.items():
        if n >= REASON_MIN_VERDICTS["weak"] and f not in credit:
            credit[f] = WEAK_CREDIT
            made.setdefault("family_credit", {})[f] = WEAK_CREDIT
    if credit:
        p["family_credit"] = credit
    if w != (p.get("weights") or DEFAULT_WEIGHTS):
        tot = sum(w.values()) or 1
        p["weights"] = {k: v / tot for k, v in w.items()}
    p["applied"] = applied
    return p, made


def log_round(db: Database, project_id: str, round: int, codes: Counter, adjustments: dict, want_more: dict, new_cards: int) -> None:
    db.insert("director_rounds", {"id": new_id(), "project_id": project_id, "round": round, "codes": dict(codes), "adjustments": adjustments, "want_more": want_more or {}, "new_cards": new_cards, "at": time.time()})
