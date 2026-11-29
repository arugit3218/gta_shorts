"""Glue for the local stages: load a project's analysis, run stages 1–4 and 6, run the local judge.

Used by the process job (shadow logging in rules mode, the bundle in claude mode), the "Use rules
instead" route, the Director, and the evaluation harness.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from dataclasses import dataclass, field

from ..analysis import action as act
from ..analysis.audio_features import AudioProfile
from ..analysis.highlights import target_count
from ..analysis.lexicon import content_tokens
from ..config import DURATION_RANGES
from ..transcription.types import Transcript
from . import persist
from .boundaries import BoundaryContext, NeedsYou, attach, resolve
from .index import build_index, curves_from_store
from .learn import channel_for
from .proposers import ProposeContext, merge_proposals, overlap_frac, propose
from .ranker import CARDS_PER_VIDEO, EXPLORATION_CARDS, RankContext, pick_local, rank, weights_for
from .store import SignalStore
from .structure import Structure, build_structure, to_cache
from .types import Moment

log = logging.getLogger(__name__)


@dataclass
class Inputs:
    project: dict
    transcript: Transcript
    audio: AudioProfile
    curves: act.ActionCurves
    store: SignalStore
    structure: Structure
    brief: object | None
    opts: dict
    dur_range: tuple[float, float]
    duration: float
    mode: str
    heat: list[dict] | None
    chapters: list[float]
    params: dict = field(default_factory=dict)  # feedback adjustments for this job

    @property
    def target(self) -> int:
        return target_count(self.duration, int(self.opts.get("max_clips") or 12))


def pick_meta(project: dict) -> dict:
    return dict((project.get("extra") or {}).get("pick") or {})


def save_pick_meta(ctx, project_id: str, upd: dict) -> dict:
    p = ctx.db.one("SELECT extra FROM projects WHERE id = ?", (project_id,))
    extra = dict((p or {}).get("extra") or {})
    pick = dict(extra.get("pick") or {}) | upd
    extra["pick"] = pick
    ctx.db.update("projects", project_id, {"extra": extra})
    return pick


def load_inputs(ctx, project: dict, transcript: Transcript | None = None, curves: act.ActionCurves | None = None) -> Inputs:
    from ..campaigns.service import campaign_brief
    from ..jobs.pipeline import campaign_length, load_audio_profile, load_transcript, project_options, with_campaign

    settings = ctx.settings.get()
    t = transcript or load_transcript(ctx, project["id"])
    if t is None:
        from ..errors import InvalidInput

        raise InvalidInput("Process the video first: picking needs its transcript.")
    fp = project.get("fingerprint") or project["id"]
    store = SignalStore(ctx.paths.cache, fp)
    if curves is None:
        a = act.load_curves(ctx.paths.cache / f"action_audio_{fp}.json") or act.ActionCurves()
        v = act.load_curves(ctx.paths.cache / f"action_video_{fp}.json")
        curves = a.merged(v) if v is not None else a
        if not curves.n():
            curves = curves_from_store(store)
    extra = project.get("extra") or {}
    opts = project_options(settings, with_campaign(ctx, project))
    dmin, dmax = DURATION_RANGES[opts["duration_preset"]]
    dmin, dmax = campaign_length(ctx, project, dmin, dmax, opts)
    duration = float(project.get("duration") or t.duration)
    heat = extra.get("heatmap") if settings.use_heatmap else None
    aw = act.ActionWeights(**settings.action_weights.model_dump()).normalised()
    build_index(store, t, duration=duration, curves=curves if curves.n() else None, heat=heat, weights=aw)
    _, brief = campaign_brief(ctx, project)
    st = build_structure(t, store, duration)
    mode = extra.get("mode") or ("talk" if len(t.words) / max(1.0, duration / 60) >= 110 else "gameplay")
    params = dict(pick_meta(project).get("params") or {})
    if params.get("length_shift"):
        f = 1 + float(params["length_shift"])
        dmin, dmax = dmin * f, dmax * f
    return Inputs(project, t, load_audio_profile(ctx, project), curves, store, st, brief, opts, (float(dmin), float(dmax)), duration, mode, heat, [c["start"] for c in (extra.get("chapters") or [])[1:]], params)


def propose_context(ctx, inp: Inputs, **kw) -> ProposeContext:
    settings = ctx.settings.get()
    p = inp.project
    return ProposeContext(
        inp.transcript, inp.structure, inp.store, inp.brief, inp.dur_range, int(inp.opts.get("max_clips") or 12), inp.mode, settings,
        p.get("channel") or channel_for(p), duration=inp.duration, audio=inp.audio, curves=inp.curves if inp.curves.n() else None,
        heat=inp.heat, chapters=inp.chapters, source_height=p.get("height") or 1080, min_score=float(inp.opts.get("min_score") or settings.min_score),
        name=p.get("name") or "", queries=list(inp.params.get("queries") or []), **kw,
    )


def used_ranges(ctx, project: dict, *, keep_all: bool = False) -> list[tuple[float, float]]:
    """Ranges that are already clips that will survive (posted, approved, made by hand or by a judge) or exported."""
    from ..campaigns.posting import posted_ids
    from ..campaigns.service import source_key

    out = []
    posted = posted_ids(ctx.db)
    for c in ctx.db.query("SELECT id, start, \"end\", status, analysis FROM clips WHERE project_id = ?", (project["id"],)):
        origin = (c["analysis"] or {}).get("origin")
        if keep_all or c["id"] in posted or c["status"] == "approved" or origin in ("manual", "ai", "claude", "rescued"):
            out.append((c["start"], c["end"]))
    for e in ctx.db.query("SELECT start, \"end\" FROM exports WHERE source_key = ?", (source_key(project),)):
        out.append((e["start"], e["end"]))
    return out


def rank_context(ctx, inp: Inputs, pc: ProposeContext, *, used: list[tuple[float, float]] | None = None) -> RankContext:
    b = inp.brief
    kw: set[str] = set()
    if b is not None:
        kw = set(content_tokens(" ".join([b.content_notes or "", b.name or "", *(b.rules or [])]))) - {w.lower() for w in b.banned_keywords}
    channel = inp.project.get("channel") or channel_for(inp.project)
    w = dict(inp.params.get("weights") or weights_for(ctx.paths.home / "models", channel))
    return RankContext(
        inp.structure, inp.store, inp.dur_range, scorer=pc.scorer, brief_keywords=kw, banned=list(b.banned_keywords) if b else [],
        used=used if used is not None else used_ranges(ctx, inp.project), weights=w, seed=inp.project["id"],
        lam=float(inp.params.get("lam", 0.7)), family_credit=dict(inp.params.get("family_credit") or {}), demote=dict(inp.params.get("demote") or {}),
    )


def boundary_context(ctx, inp: Inputs) -> BoundaryContext:
    return BoundaryContext(inp.transcript.words, inp.structure.sentences, inp.store, inp.dur_range, inp.duration, inp.structure.norm, int(inp.params.get("lead_extra") or 0), ctx.settings.get())


def run_funnel(ctx, inp: Inputs, *, persist_moments: bool = True, round: int = 0, n_cards: int | None = None, **propose_kw) -> tuple[list[Moment], list[Moment]]:
    """Stages 2–4 and 6: propose, merge, (save), rank, boundaries. Returns (all moments, cards in rank order)."""
    s = ctx.settings.get()
    pc = propose_context(ctx, inp, **propose_kw)
    moments = merge_proposals(propose(pc), inp.duration, inp.dur_range, inp.structure, inp.store)
    if persist_moments:
        moments = persist.save_moments(ctx.db, inp.project["id"], moments, round=round)
    else:
        for i, m in enumerate(moments, 1):
            m.id = f"C{i}"
    rc = rank_context(ctx, inp, pc)
    cards = rank(moments, rc, n_cards=n_cards or s.cards_per_video, round=round, n_explore=s.exploration_cards if round == 0 else 0)
    attach(moments, boundary_context(ctx, inp))
    if persist_moments:
        for m in moments:
            persist.update_moment(ctx.db, inp.project["id"], m)
    return moments, cards


SHADOW_VERSION = 1  # raise when a funnel change should re-record videos that were already recorded


def _shadow_signature(ctx, project: dict, transcript: Transcript) -> str:
    """Everything the recorded candidates depend on, cheap to compute: when it hasn't changed, neither have they."""
    from ..campaigns.service import campaign_brief

    def digest(path) -> str | None:
        return hashlib.sha1(path.read_bytes()).hexdigest() if path.exists() else None

    extra = project.get("extra") or {}
    fp = project.get("fingerprint") or project["id"]
    _, brief = campaign_brief(ctx, project)
    data = {
        "v": SHADOW_VERSION,
        "words": [(w.w, w.s, w.e) for w in transcript.words],
        # the saved files, not the arrays in memory: a fresh analysis is unrounded, a cached one isn't
        "signals": [digest(ctx.paths.cache / f"{name}_{fp}.json") for name in ("audio", "action_audio", "action_video")],
        "video": [project.get("fingerprint"), project.get("duration"), project.get("height"), project.get("name")],
        "source": {k: extra.get(k) for k in ("mode", "heatmap", "chapters")},
        "params": pick_meta(project).get("params"),
        "options": project.get("options"),
        "settings": ctx.settings.get().model_dump(mode="json"),
        "brief": brief.model_dump(mode="json") if brief is not None else None,
        "weights": weights_for(ctx.paths.home / "models", project.get("channel") or channel_for(project)),
    }
    return hashlib.sha1(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()


def shadow(ctx, project: dict, transcript: Transcript, curves: act.ActionCurves | None, chosen: list) -> None:
    """Rules mode: record every moment with its features (and which ones today's rules chose). Never raises.
    Re-processing a video whose inputs haven't changed only ties the new clips to the recorded candidates."""
    try:
        sig = _shadow_signature(ctx, project, transcript)
        if pick_meta(project).get("shadow_sig") == sig and persist.load_moments(ctx.db, project["id"]):
            link_clips(ctx, project["id"], chosen)
            return
        inp = load_inputs(ctx, project, transcript, curves)
        _check_transcript(ctx, project, inp)
        moments, _ = run_funnel(ctx, inp, n_cards=max(1, len(chosen) or inp.target))
        link_clips(ctx, project["id"], chosen)
        save_pick_meta(ctx, project["id"], {"shadow_at": time.time(), "moments": len(moments), "shadow_sig": sig})
    except Exception:
        log.exception("Shadow candidates failed for %s (rules output is unaffected)", project["id"])


def link_clips(ctx, project_id: str, clip_ids: list[str]) -> None:
    """Tie clips made by today's rules to the candidate covering them (labels for learning)."""
    moments = persist.load_moments(ctx.db, project_id)
    for cid in clip_ids:
        c = ctx.db.one("SELECT id, start, \"end\" FROM clips WHERE id = ?", (cid,))
        if not c or not moments:
            continue
        best = max(moments, key=lambda m: overlap_frac(m.t0, m.t1, c["start"], c["end"]))
        if overlap_frac(best.t0, best.t1, c["start"], c["end"]) >= 0.5:
            ctx.db.update("clips", cid, {"candidate_id": best.id})
            persist.link_clip(ctx.db, project_id, best.id, cid)


def _check_transcript(ctx, project: dict, inp: Inputs) -> None:
    """If the transcript changed since the candidates were made, forget them (ids are never reused)."""
    h = inp.structure.sentences_hash
    old = ((project.get("extra") or {}).get("index") or {}).get("sentences_hash")
    if old and old != h:
        persist.clear(ctx.db, project["id"])
    p = ctx.db.one("SELECT extra FROM projects WHERE id = ?", (project["id"],))
    extra = dict((p or {}).get("extra") or {})
    idx = dict(extra.get("index") or {})
    idx.update({"version": 1, "lanes": sorted(inp.store.lanes()), "sentences_hash": h, "built_at": time.time(), "tags": 0, "embeddings": False, "chat": inp.store.has("chat")})
    extra["index"] = idx
    ctx.db.update("projects", project["id"], {"extra": extra})
    try:
        (ctx.paths.project_dir(project["id"]) / "structure.json").write_text(json.dumps(to_cache(inp.structure)))
    except Exception:
        pass


def prepare_for_claude(ctx, project: dict, transcript: Transcript, curves: act.ActionCurves | None) -> dict:
    """Claude mode: build the first bundle of cards and leave the video waiting for Claude."""
    from .director import choose_mode

    inp = load_inputs(ctx, project, transcript, curves)
    _check_transcript(ctx, project, inp)
    persist_ids = {m.id for m in persist.load_moments(ctx.db, project["id"])}
    moments, cards = run_funnel(ctx, inp)
    mode = choose_mode(ctx, project, inp)
    pick = save_pick_meta(ctx, project["id"], {"cards": [m.id for m in cards], "round": 0, "params": {}, "prepared_at": time.time(), "new_moments": len({m.id for m in moments} - persist_ids)})
    ctx.db.update("projects", project["id"], {"pick_state": "waiting", "pick_mode": mode, "pick_round": 0, "lease_session": None, "lease_until": None})
    return pick


def ranges_from_moments(ctx, inp: Inputs, moments: list[Moment], *, origin_picker: str = "local") -> tuple[list[dict], list[dict]]:
    """(ranges for create_clips, needs-you notes) using each moment's default options s0/e0."""
    bc = boundary_context(ctx, inp)
    out, notes = [], []
    for k, m in enumerate(moments, 1):
        r = resolve(m, "s0", "e0", bc)
        if isinstance(r, NeedsYou):
            notes.append({"id": m.id, "reason": r.reason, "suggest": r.suggest})
            t0, t1 = m.t0, m.t1
        else:
            t0, t1 = r
        cold = any(o.cold_open and o.id == "s0" for o in m.start_opts)
        out.append({"start": t0, "end": t1, "snap": False, "candidate_id": m.id, "analysis": {"picker": origin_picker, "found_by": m.found_by, "families": m.families, **({"needs_you": {"reason": notes[-1]["reason"], "suggest": notes[-1]["suggest"]}} if isinstance(r, NeedsYou) else {}), **({"cold_open": True} if cold else {})}})
    return out, notes


def local_pick(ctx, project: dict, *, enqueue=None) -> dict:
    """"Use rules instead": the local judge from stage 4 through stages 6–7, then clips (and renders)."""
    from ..jobs.pipeline import create_clips
    from .verify import verify

    inp = load_inputs(ctx, project)
    moments = persist.load_moments(ctx.db, project["id"])
    pc = propose_context(ctx, inp)
    if not moments:
        moments, _ = run_funnel(ctx, inp)
    rc = rank_context(ctx, inp, pc)
    free = [m for m in moments if not m.meta.get("clip_id")]
    chosen = pick_local(free, rc, inp.target)
    for m in moments:
        persist.update_moment(ctx.db, project["id"], m)
    ranges, notes = ranges_from_moments(ctx, inp, chosen)
    ids = create_clips(ctx, project, ranges, origin="auto", transcript=inp.transcript)
    for m, cid in zip(chosen, ids):
        persist.link_clip(ctx.db, project["id"], m.id, cid)
    rows = [ctx.db.one("SELECT * FROM clips WHERE id = ?", (i,)) for i in ids]
    res = verify(ctx, ctx.db.one("SELECT * FROM projects WHERE id = ?", (project["id"],)), rows, transcript=inp.transcript, dur_range=inp.dur_range)
    ctx.db.update("projects", project["id"], {"pick_state": "local", "lease_session": None, "lease_until": None, "status": "ready", "error": None})
    rendering = 0
    if enqueue is not None and inp.opts.get("auto_render", True):
        blocked = {n["id"] for n in res.needs_you}
        for cid in ids:
            row = ctx.db.one("SELECT candidate_id FROM clips WHERE id = ?", (cid,))
            if row and (row["candidate_id"] or cid) not in blocked:
                enqueue(project["id"], "render", {"clip_id": cid})
                rendering += 1
    return {"created": len([1 for i in ids if ctx.db.one("SELECT 1 FROM clips WHERE id = ?", (i,))]), "verify": res.as_dict(), "rendering": rendering, "boundary_notes": notes}


def local_ranges(ctx, project: dict) -> list[tuple[float, float]]:
    """The local judge's picks, in rank order, computed now without writing anything (evaluation)."""
    inp = load_inputs(ctx, project)
    moments, _ = run_funnel(ctx, inp, persist_moments=False)
    rc = rank_context(ctx, inp, propose_context(ctx, inp), used=[])
    chosen = pick_local(moments, rc, max(8, inp.target))
    ranges, _ = ranges_from_moments(ctx, inp, chosen)
    return [(r["start"], r["end"]) for r in ranges]


def overlapping_clip(ctx, project_id: str, t0: float, t1: float, frac: float = 0.5) -> dict | None:
    for c in ctx.db.query("SELECT id, start, \"end\" FROM clips WHERE project_id = ?", (project_id,)):
        if overlap_frac(t0, t1, c["start"], c["end"]) > frac:
            return c
    return None
