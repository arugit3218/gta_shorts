"""Stage 3: Propose. Several independent routes nominate moments, so no single detector decides what
Claude (or the local judge) can see. Recall first; stage 4 narrows.

Proposers: ``signals`` (peaks of each lane and of the combined excitement curve), ``story`` (payoff
sentences walked back to their setup), ``rules`` (today's pipeline, loosened), ``query`` (BM25 over the
transcript for the brief's words and per-genre defaults), ``taste`` (nearest to this channel's approved
clips; needs 50 approved clips, phase 5). Claude's own picks enter later as ``claude`` proposals.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from functools import cached_property

import numpy as np

from ..analysis import action as act
from ..analysis.audio_features import AudioProfile
from ..analysis.highlights import find_highlights
from ..analysis.lexicon import LAUGHTER, PAYOFF_PHRASES, content_tokens
from ..analysis.scoring import Scorer
from ..analysis.segmentation import topic_boundaries
from ..transcription.types import Transcript
from .index import LANE_FAMILY
from .store import STEP, SignalStore
from .structure import Structure
from .types import Moment, Proposal

MERGE_IOU = 0.4
RESUME_IOU = 0.5
MAX_MOMENTS = 60
PER_PROPOSER_CAP = 30
RULES_LOOSEN = 15.0  # min_score lowered by this for the rules proposer
RULES_MAX_CLIPS = 30
SIGNAL_LANES = ("excite", "flux", "voice", "hud", "motion", "heat", "chat", "laugh", "shout", "gunfire", "applause")
PEAKS_PER_LANE = 12
QUERY_TOP = 10
TASTE_MIN = 50
DEFAULT_QUERIES = {
    "gameplay": ["chase", "crash", "explosion", "kill", "fail"],
    "casino": ["big win", "jackpot", "bonus", "multiplier"],
    "talk": [],
}
CASINO_WORDS = ("casino", "slot", "gambl", "jackpot", "stake", "roulette", "blackjack", "poker", "bet ")
NUMBER_WORDS = {"zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "twenty", "thirty", "forty", "fifty", "hundred", "thousand", "million", "billion", "percent", "half", "double", "triple"}
SUPERLATIVE = re.compile(r"\b(best|worst|biggest|craziest|most|least|fastest|first|last|ever|never|highest|lowest|\w+est)\b")


def iou(a0: float, a1: float, b0: float, b1: float) -> float:
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    union = max(a1, b1) - min(a0, b0)
    return inter / union if union > 0 else 0.0


def overlap_frac(a0: float, a1: float, b0: float, b1: float) -> float:
    """Share of the shorter range covered by the other."""
    inter = max(0.0, min(a1, b1) - max(a0, b0))
    return inter / max(1e-6, min(a1 - a0, b1 - b0))


@dataclass
class ProposeContext:
    transcript: Transcript
    structure: Structure
    store: SignalStore
    brief: object | None  # campaigns.models.Brief
    dur_range: tuple[float, float]
    max_clips: int
    content_mode: str  # "talk" | "gameplay" (projects.extra.mode)
    settings: object  # UserSettings
    channel: str | None
    queries: list[str] = field(default_factory=list)
    loosen: float = 1.0  # feedback rounds lower thresholds by this factor (0.7)
    regions: list[tuple[float, float]] | None = None  # restrict to these time ranges
    kinds: list[str] | None = None  # restrict to these proposer kinds
    # inputs the proposers need beyond the contract
    duration: float = 0.0
    audio: AudioProfile | None = None
    curves: act.ActionCurves | None = None
    heat: list[dict] | None = None
    chapters: list[float] | None = None
    source_height: int = 1080
    min_score: float = 45.0
    name: str = ""
    approved: list[dict] = field(default_factory=list)  # this channel's approved moments (taste)

    @cached_property
    def scorer(self) -> Scorer | None:
        s = self.structure.sentences
        if not s:
            return None
        w = self.settings.weights.normalised() if hasattr(self.settings, "weights") else {}
        return Scorer(s, self.transcript.words, topic_boundaries(s), self.audio or AudioProfile.empty(), source_height=self.source_height, weights=w, target=self.dur_range)

    @property
    def total(self) -> float:
        return self.duration or self.transcript.duration


# ----------------------------------------------------------------------------- helpers
def _window(tp: float, length: float, lead: float, duration: float) -> tuple[float, float]:
    s0 = max(0.0, tp - lead * length)
    e0 = min(duration, s0 + length)
    return round(max(0.0, e0 - length), 3), round(e0, 3)


def _in_regions(p: Proposal, regions: list[tuple[float, float]] | None) -> bool:
    if not regions:
        return True
    return any(p.t0 < b and p.t1 > a for a, b in regions)


def _cap(props: list[Proposal], n: int = PER_PROPOSER_CAP) -> list[Proposal]:
    return sorted(props, key=lambda p: -p.strength)[:n]


def _family_at(norm: dict[str, np.ndarray], i: int) -> str:
    best, fam = -1.0, "audio"
    for lane in ("flux", "loud", "voice", "motion", "hud", "reaction", "heat", "chat"):
        a = norm.get(lane)
        if a is None or i >= a.size:
            continue
        v = float(a[max(0, i - 2) : i + 3].max())
        if v > best:
            best, fam = v, LANE_FAMILY.get(lane, "audio")
    return fam


# ----------------------------------------------------------------------------- signals
def propose_signals(ctx: ProposeContext) -> list[Proposal]:
    from .structure import peak_label

    norm = ctx.structure.norm
    lo, hi = ctx.dur_range
    mid = (lo + hi) / 2
    out: list[Proposal] = []
    for lane in SIGNAL_LANES:
        a = norm.get(lane)
        if a is None or a.size < 4 or float(a.max()) <= 0:
            continue
        base = 0.18 if lane == "excite" else 0.3
        floor = max(base, float(np.percentile(a, 80))) * ctx.loosen
        peaks = act._peaks(a, radius=int(6 / STEP), floor=max(0.05, floor))
        for i in sorted(peaks, key=lambda i: -a[i])[:PEAKS_PER_LANE]:
            tp = i * STEP
            if lane == "excite":
                best = None
                for L in sorted({lo, mid, hi}):
                    for lead in (0.55, 0.7):
                        t0, t1 = _window(tp, L, lead, ctx.total)
                        seg = a[int(t0 / STEP) : max(int(t0 / STEP) + 1, int(t1 / STEP))]
                        sc = float(seg.mean()) if seg.size else 0.0
                        if best is None or sc > best[0]:
                            best = (sc, t0, t1)
                _, t0, t1 = best
                fam = _family_at(norm, i)
            else:
                t0, t1 = _window(tp, mid, 0.55, ctx.total)
                fam = LANE_FAMILY.get(lane, "audio")
            out.append(Proposal(t0, t1, "signals", fam, round(float(a[i]), 4), f"{lane} peak ({peak_label(norm, i)})", peak_t=round(tp, 2), meta={"lane": lane}))
    return _cap(out)


# ----------------------------------------------------------------------------- story
def _is_payoff(text: str) -> str | None:
    low = text.lower()
    if any(p in low for p in act.REACTION_PHRASES) or any(l in low for l in LAUGHTER) or text.rstrip().endswith("!"):
        return "reaction"
    if any(p in low for p in PAYOFF_PHRASES):
        return "payoff phrase"
    toks = re.findall(r"[a-z0-9$%,.]+", low)
    if any(re.search(r"\d", w) for w in toks) or any(w.strip(",.") in NUMBER_WORDS for w in toks):
        if SUPERLATIVE.search(low) or any(w.strip(",.") in NUMBER_WORDS or re.search(r"\d", w) for w in toks):
            return "number"
    if SUPERLATIVE.search(low):
        return "superlative"
    return None


def propose_story(ctx: ProposeContext) -> list[Proposal]:
    st = ctx.structure
    sents = st.sentences
    if not sents or ctx.scorer is None:
        return []
    lo, hi = ctx.dur_range
    voice = st.norm.get("voice")
    words = ctx.transcript.words
    seg_starts = {s.s0 for s in st.segments if s.s0 > 0}
    out: list[Proposal] = []
    for k, s in enumerate(sents):
        why = _is_payoff(s.text)
        if why is None and voice is not None and voice.size:
            a, b = int(s.end / STEP), int((s.end + 3.0) / STEP) + 1
            if a < voice.size and float(voice[a:b].max()) >= 0.6:
                why = "voice burst"
        if why is None:
            # an answer: the sentence after a question within 6 sentences
            q = next((j for j in range(k - 1, max(-1, k - 7), -1) if sents[j].text.rstrip().endswith("?")), None)
            if q is None or k - q not in (1, 2):
                continue
            why = "answer"
        # walk back to the setup: nearest question, topic boundary, or a sentence after a pause > 1.2 s
        start_k = k
        for j in range(k, -1, -1):
            if sents[k].end - sents[j].start > hi:
                break
            start_k = j
            pause = j > 0 and sents[j].start - sents[j - 1].end > 1.2
            if j < k and (sents[j].text.rstrip().endswith("?") or j in seg_starts or pause) and sents[k].end - sents[j].start >= lo * 0.8:
                break
        end_k = k
        while sents[end_k].end - sents[start_k].start < lo and end_k + 1 < len(sents) and sents[end_k + 1].end - sents[start_k].start <= hi:
            end_k += 1
        t0, t1 = sents[start_k].start, sents[end_k].end
        if t1 - t0 < lo * 0.8 or t1 - t0 > hi:
            continue
        sc = ctx.scorer.score(start_k, end_k + 1, t0, t1)
        strength = (sc.scores.get("hook", 0) + sc.scores.get("story", 0) + sc.scores.get("emotion", 0)) / 300
        out.append(Proposal(round(t0, 3), round(t1, 3), "story", "text", round(strength, 4), f"{why}: S{k}", peak_t=round(s.end, 2), meta={"payoff": k, "setup": start_k}))
    return _cap(out)


# ----------------------------------------------------------------------------- rules
def propose_rules(ctx: ProposeContext) -> list[Proposal]:
    from ..jobs.pipeline import merge_candidates

    lo, hi = ctx.dur_range
    min_score = max(0.0, (ctx.min_score - RULES_LOOSEN) * min(1.0, ctx.loosen))
    w = ctx.settings.weights.normalised()
    speech = []
    if len(ctx.transcript.words) >= 10:
        speech, _ = find_highlights(ctx.transcript, ctx.audio or AudioProfile.empty(), source_height=ctx.source_height, weights=w, min_dur=lo, max_dur=hi, max_clips=RULES_MAX_CLIPS, min_score=min_score, heat=ctx.heat, chapters=ctx.chapters)
    cands = speech
    if ctx.content_mode == "gameplay" and ctx.curves is not None and ctx.curves.n():
        aw = act.ActionWeights(**ctx.settings.action_weights.model_dump())
        action, _ = act.find_action_highlights(ctx.curves, ctx.transcript, duration=ctx.total, min_dur=lo, max_dur=hi, max_clips=RULES_MAX_CLIPS, min_score=min_score, weights=aw, heat=ctx.heat)
        cands = merge_candidates(speech, action, ctx.total, RULES_MAX_CLIPS, min_score)
    out = []
    for c in cands:
        if c.extras.get("mode") == "action":
            sc = c.score.scores
            comp = {"audio": sc.get("audio", 0), "visual": sc.get("visual", 0), "text": sc.get("emotion", 0), "audience": sc.get("value", 0)}
            fam = max(comp, key=comp.get)
        else:
            fam = "text"
        out.append(Proposal(c.start, c.end, "rules", fam, round(c.score.total / 100, 4), (c.score.reasons or ["rules pick"])[0][:80], peak_t=c.extras.get("peak_t"), meta={"rules_score": c.score.total, "mode": c.extras.get("mode", "speech")}))
    return _cap(out)


# ----------------------------------------------------------------------------- query (BM25)
def build_queries(ctx: ProposeContext) -> list[str]:
    qs: list[str] = list(ctx.queries)
    b = ctx.brief
    banned = {w.lower() for w in (getattr(b, "banned_keywords", None) or [])}
    if b is not None:
        text = " ".join([getattr(b, "content_notes", "") or "", getattr(b, "name", "") or "", *(getattr(b, "rules", None) or [])])
        toks = [t for t in content_tokens(text) if t not in banned]
        qs += [t for t, _ in Counter(toks).most_common(8)]
    qs += DEFAULT_QUERIES.get("gameplay" if ctx.content_mode == "gameplay" else "talk", [])
    blob = " ".join([ctx.name, getattr(b, "name", "") if b else "", getattr(b, "content_notes", "") if b else ""]).lower()
    if any(w in blob for w in CASINO_WORDS):
        qs += DEFAULT_QUERIES["casino"]
    return [q for q in dict.fromkeys(q.strip().lower() for q in qs) if q and q not in banned]


def bm25_windows(sentences, query_tokens: list[str], k1: float = 1.5, b: float = 0.75, width: int = 3) -> list[tuple[float, int]]:
    """(score, first sentence) for every ``width``-sentence window, best first."""
    if not sentences or not query_tokens:
        return []
    docs = [Counter(t for s in sentences[i : i + width] for t in content_tokens(s.text)) for i in range(max(1, len(sentences) - width + 1))]
    N = len(docs)
    avg = sum(sum(d.values()) for d in docs) / max(1, N)
    out = []
    df = {q: sum(1 for d in docs if q in d) for q in set(query_tokens)}
    for i, d in enumerate(docs):
        L = sum(d.values()) or 1
        s = 0.0
        for q in query_tokens:
            f = d.get(q, 0)
            if not f:
                continue
            idf = math.log(1 + (N - df[q] + 0.5) / (df[q] + 0.5))
            s += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * L / avg))
        if s > 0:
            out.append((s, i))
    out.sort(key=lambda x: -x[0])
    return out


def propose_query(ctx: ProposeContext) -> list[Proposal]:
    sents = ctx.structure.sentences
    lo, hi = ctx.dur_range
    out: list[Proposal] = []
    for q in build_queries(ctx):
        toks = content_tokens(q) or q.split()
        hits = bm25_windows(sents, toks)
        if not hits:
            continue
        top = hits[0][0]
        for score, i in hits[:QUERY_TOP]:
            a, b = i, min(len(sents), i + 3)
            while sents[b - 1].end - sents[a].start < lo:  # grow symmetrically to the length range
                grew = False
                if b < len(sents) and sents[b].end - sents[a].start <= hi:
                    b += 1
                    grew = True
                if sents[b - 1].end - sents[a].start < lo and a > 0 and sents[b - 1].end - sents[a - 1].start <= hi:
                    a -= 1
                    grew = True
                if not grew:
                    break
            t0, t1 = sents[a].start, sents[b - 1].end
            if t1 - t0 > hi:
                continue
            out.append(Proposal(round(t0, 3), round(t1, 3), "query", "text", round(score / top, 4), f'matches "{q}"', meta={"query": q}))
    return _cap(out)


# ----------------------------------------------------------------------------- taste
def propose_taste(ctx: ProposeContext) -> list[Proposal]:
    """Nearest windows to this channel's approved clips. Off until TASTE_MIN approved clips exist (phase 5)."""
    if len(ctx.approved) < TASTE_MIN:
        return []
    from .learn import taste_proposals

    return _cap(taste_proposals(ctx))


PROPOSERS = {"signals": propose_signals, "story": propose_story, "rules": propose_rules, "query": propose_query, "taste": propose_taste}


def propose(ctx: ProposeContext) -> list[Proposal]:
    kinds = [k for k in (ctx.kinds or PROPOSERS) if k in PROPOSERS]
    extra_q = [k for k in (ctx.kinds or []) if k not in PROPOSERS]  # e.g. "chase": treat as a search
    if extra_q:
        ctx.queries = [*ctx.queries, *extra_q]
        if "query" not in kinds:
            kinds.append("query")
    out: list[Proposal] = []
    for k in kinds:
        out += [p for p in PROPOSERS[k](ctx) if _in_regions(p, ctx.regions)]
    return out


# ----------------------------------------------------------------------------- merge
def merge_proposals(props: list[Proposal], duration: float, dur_range: tuple[float, float] | None = None, structure: Structure | None = None, store: SignalStore | None = None) -> list[Moment]:
    """Cluster nominations whose time IoU is at least MERGE_IOU into moments (ids are assigned on save)."""
    clusters: list[list[Proposal]] = []
    reps: list[tuple[float, float]] = []
    for p in sorted(props, key=lambda p: (-p.strength, p.t0)):
        for k, (a, b) in enumerate(reps):
            if iou(p.t0, p.t1, a, b) >= MERGE_IOU:
                clusters[k].append(p)
                break
        else:
            clusters.append([p])
            reps.append((p.t0, p.t1))
    moments = [_moment(c, duration, dur_range, structure, store) for c in clusters]
    moments.sort(key=lambda m: (-m.features["family_count"], -m.features["peak"], m.t0))
    return sorted(moments[:MAX_MOMENTS], key=lambda m: m.t0)


def _moment(c: list[Proposal], duration: float, dur_range, structure: Structure | None, store: SignalStore | None) -> Moment:
    strongest = max(c, key=lambda p: p.strength)
    t0, t1 = strongest.t0, strongest.t1
    u0, u1 = min(p.t0 for p in c), max(p.t1 for p in c)
    if dur_range and dur_range[0] <= u1 - u0 <= dur_range[1]:
        t0, t1 = u0, u1
    t0, t1 = max(0.0, t0), min(duration, t1) if duration else t1
    found = list(dict.fromkeys(p.proposer for p in c))
    fams = list(dict.fromkeys(p.family for p in c))
    s0, s1 = structure.sentence_range(t0, t1) if structure else (-1, -1)
    density = 0.0
    if store is not None:
        sp = store.window("speech", t0, t1)
        density = float(sp.mean()) if sp.size else 0.0
    if "text" in fams and density >= 0.8:
        kind = "speech" if all(f == "text" for f in fams) or density >= 1.6 else "mixed"
    else:
        kind = "action" if density < 0.8 else "mixed"
    peak_t = next((p.peak_t for p in sorted(c, key=lambda p: -p.strength) if p.peak_t is not None), None)
    meta = {"peak_t": peak_t, "reasons": [f"{p.proposer}: {p.reason}" for p in sorted(c, key=lambda p: -p.strength)[:4]]}
    rs = [p.meta["rules_score"] for p in c if "rules_score" in p.meta]
    if rs:
        meta["rules_score"] = max(rs)
    pay = [p.meta["payoff"] for p in c if "payoff" in p.meta and s0 <= p.meta["payoff"] < s1]
    if pay:
        meta["payoff"] = max(pay)
    lanes = sorted({p.meta["lane"] for p in c if "lane" in p.meta})
    if lanes:
        meta["lanes"] = lanes
    q = sorted({p.meta["query"] for p in c if "query" in p.meta})
    if q:
        meta["queries"] = q
    feats = {"proposer_count": float(len(found)), "family_count": float(len(fams)), "peak": round(strongest.strength, 4)}
    return Moment("", round(t0, 3), round(t1, 3), s0, s1, kind, found, fams, feats, proposals=c, meta=meta)
