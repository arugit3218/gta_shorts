"""Stage 4: Rank. Score every moment locally, drop what can't be used, keep variety, choose the cards.

The hand-set weights below are what the spec lists. They add up to 1.04, not the 1.0 the spec states,
so ``weights()`` scales them to sum to 1 (the order and ratios are unchanged).
"""

from __future__ import annotations

import builtins
import hashlib
import json
import random
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from ..analysis.lexicon import content_tokens
from .proposers import overlap_frac
from .store import SignalStore
from .structure import Structure
from .types import FAMILIES, Moment

RAW_WEIGHTS = {
    "family_count": 0.18, "excite_peak": 0.14, "hook": 0.12, "story": 0.12, "brief_match": 0.10, "peak": 0.08,
    "len_fit": 0.08, "rules_score": 0.08, "emotion": 0.06, "speech_density": 0.04, "proposer_count": 0.04, "similar_approved": 0.0,
}
DEFAULT_WEIGHTS = {k: v / sum(RAW_WEIGHTS.values()) for k, v in RAW_WEIGHTS.items()}
FEATURES = tuple(RAW_WEIGHTS) + ("used_overlap", "dead_frac")
CARDS_PER_VIDEO = 25
EXPLORATION_CARDS = 2
FEEDBACK_CARDS = 10
MMR_LAMBDA = 0.7
USED_OVERLAP_EXCLUDE = 0.5
DEAD_FRAC_EXCLUDE = 0.5
NO_OVERLAP = 0.5  # cards overlapping a chosen card by more than this only fill in when nothing else is left
EXPLORE_SPAN = 20  # exploration cards come from the next 20 ranks after the bundle
ALPHA_CAP, ALPHA_N0, WEIGHT_CAP = 0.7, 200, 0.25
TOP15_UP, TOP15_DOWN = 0.9, 0.8


def weights(learned: dict[str, float] | None = None, n: int = 0, taste: bool = False) -> dict[str, float]:
    """Hand-set weights, blended toward learned ones as decisions accumulate (each move capped)."""
    base = dict(DEFAULT_WEIGHTS)
    if taste:
        base = {k: v * 0.9 for k, v in base.items()}
        base["similar_approved"] = 0.10
    if not learned or n <= 0:
        return base
    alpha = min(ALPHA_CAP, n / (n + ALPHA_N0))
    out = {}
    for k, v in base.items():
        w = (1 - alpha) * v + alpha * learned.get(k, v)
        cap = WEIGHT_CAP * max(v, 1e-3)
        out[k] = min(v + cap, max(v - cap, w))
    tot = sum(out.values()) or 1.0
    return {k: v / tot for k, v in out.items()}


@dataclass
class RankContext:
    structure: Structure
    store: SignalStore
    dur_range: tuple[float, float]
    scorer: object | None = None  # analysis.scoring.Scorer over structure.sentences
    brief_keywords: set[str] = field(default_factory=set)
    banned: list[str] = field(default_factory=list)
    used: list[tuple[float, float]] = field(default_factory=list)  # ranges already clipped or exported
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    seed: str = ""  # project id: makes exploration and display order repeatable
    lam: float = MMR_LAMBDA
    family_credit: dict[str, float] = field(default_factory=dict)  # feedback: family -> agreement factor
    demote: dict[str, float] = field(default_factory=dict)  # feedback: candidate id -> score factor
    approved_vecs: list[list[float]] = field(default_factory=list)  # phase 5 taste

    def __post_init__(self) -> None:
        ex = self.store.get("excite")
        self._excite_sorted = np.sort(ex) if ex is not None and ex.size else None


def moment_text(m: Moment, st: Structure) -> str:
    if m.s0 < 0 or m.s1 <= m.s0:
        return ""
    return " ".join(s.text for s in st.sentences[m.s0 : m.s1])


def featurise(m: Moment, rc: RankContext) -> dict[str, float]:
    f = dict(m.features)
    lo, hi = rc.dur_range
    d = m.t1 - m.t0
    credit = sum(rc.family_credit.get(fam, 1.0) for fam in m.families)
    f["family_count"] = min(1.0, credit / len(FAMILIES))
    f["proposer_count"] = min(1.0, len(m.found_by) / 5)
    f["peak"] = float(min(1.0, max(0.0, m.features.get("peak", 0.0))))
    ex_val, _ = rc.store.peak("excite", m.t0, m.t1)
    f["excite_peak"] = float(np.searchsorted(rc._excite_sorted, ex_val, side="right") / rc._excite_sorted.size) if rc._excite_sorted is not None else 0.0
    sp = rc.store.window("speech", m.t0, m.t1)
    f["speech_density"] = float(min(1.0, (sp.mean() if sp.size else 0.0) / 3.5))
    hook = story = emotion = total = 0.0
    if rc.scorer is not None and m.s0 >= 0 and m.s1 > m.s0:
        sc = rc.scorer.score(m.s0, m.s1, m.t0, m.t1)
        hook, story, emotion, total = (sc.scores.get("hook", 0) / 100, sc.scores.get("story", 0) / 100, sc.scores.get("emotion", 0) / 100, sc.total / 100)
    f["hook"], f["story"], f["emotion"] = hook, story, emotion
    f["rules_score"] = float(m.meta.get("rules_score", total * 100)) / 100
    if d < lo:
        f["len_fit"] = max(0.0, 1 - (lo - d) / (0.5 * lo))
    elif d > hi:
        f["len_fit"] = max(0.0, 1 - (d - hi) / (0.5 * hi))
    else:
        f["len_fit"] = 1.0
    text = moment_text(m, rc.structure)
    toks = set(content_tokens(text))
    f["brief_match"] = min(1.0, len(toks & rc.brief_keywords) / min(5, len(rc.brief_keywords))) if rc.brief_keywords else 0.0
    f["used_overlap"] = max((overlap_frac(m.t0, m.t1, a, b) for a, b in rc.used), default=0.0)
    f["dead_frac"] = rc.structure.dead_frac(m.t0, m.t1)
    f["similar_approved"] = _similarity(f, rc) if rc.approved_vecs else 0.0
    return {k: round(float(v), 4) for k, v in f.items()}


def _similarity(f: dict, rc: RankContext) -> float:
    v = np.array([f.get(k, 0.0) for k in FEATURES[:11]])
    c = np.mean(np.array(rc.approved_vecs), axis=0)
    den = np.linalg.norm(v) * np.linalg.norm(c)
    return float(max(0.0, v @ c / den)) if den else 0.0


def score(features: dict[str, float], w: dict[str, float]) -> float:
    return float(sum(w.get(k, 0.0) * features.get(k, 0.0) for k in w))


def excluded(m: Moment, rc: RankContext, f: dict[str, float]) -> str | None:
    if f.get("used_overlap", 0) >= USED_OVERLAP_EXCLUDE:
        return "already clipped"
    if f.get("dead_frac", 0) > DEAD_FRAC_EXCLUDE:
        return "mostly dead time"
    if rc.banned:
        low = moment_text(m, rc.structure).lower()
        hit = next((b for b in rc.banned if b and b.lower() in low), None)
        if hit:
            return f"banned word: {hit}"
    return None


def _sim(a: Moment, b: Moment, toks: dict[str, set[str]]) -> float:
    ta, tb = toks[a.id or str(id(a))], toks[b.id or str(id(b))]
    jac = len(ta & tb) / len(ta | tb) if ta and tb else 0.0
    return max(overlap_frac(a.t0, a.t1, b.t0, b.t1), jac)


def _seed(*parts) -> int:
    return int(hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()[:12], 16)


def rank(moments: list[Moment], rc: RankContext, *, n_cards: int = CARDS_PER_VIDEO, round: int = 0, n_explore: int | None = None) -> list[Moment]:
    """Score every moment (sets ``features``, ``score`` and ``rank``) and return the cards, in rank order:
    up to ``n_cards`` chosen with maximal marginal relevance, plus exploration cards on the first round."""
    live: list[Moment] = []
    for m in moments:
        m.features = featurise(m, rc)
        why = excluded(m, rc, m.features)
        m.score = builtins.round(score(m.features, rc.weights) * rc.demote.get(m.id, 1.0), 5)
        m.exploration = False
        if why:
            m.meta["excluded"] = why
            m.rank = 0
            continue
        m.meta.pop("excluded", None)
        live.append(m)
    live.sort(key=lambda m: (-m.score, m.t0))
    for k, m in enumerate(live, 1):
        m.rank = k
    toks = {m.id or str(id(m)): set(content_tokens(moment_text(m, rc.structure))) for m in live}
    hi = live[0].score if live else 1.0
    lo = live[-1].score if live else 0.0
    norm = {id(m): (m.score - lo) / (hi - lo) if hi > lo else 1.0 for m in live}
    chosen: list[Moment] = []
    for strict in (True, False):
        pool = [m for m in live if m not in chosen]
        while pool and len(chosen) < n_cards:
            best, best_v = None, -1e9
            for m in pool:
                if strict and any(overlap_frac(m.t0, m.t1, c.t0, c.t1) > NO_OVERLAP for c in chosen):
                    continue
                penalty = max((_sim(m, c, toks) for c in chosen), default=0.0)
                v = rc.lam * norm[id(m)] - (1 - rc.lam) * penalty
                if v > best_v:
                    best, best_v = m, v
            if best is None:
                break
            chosen.append(best)
            pool.remove(best)
    chosen.sort(key=lambda m: m.rank)
    n_explore = EXPLORATION_CARDS if n_explore is None else n_explore
    if round == 0 and n_explore > 0:
        span = [m for m in live[n_cards : n_cards + EXPLORE_SPAN] if m not in chosen]
        rnd = random.Random(_seed(rc.seed, round, "explore"))
        for m in rnd.sample(span, min(n_explore, len(span))):
            m.exploration = True
            chosen.append(m)
    return chosen


def display_order(cards: list[Moment], seed: str, round: int = 0) -> list[Moment]:
    """One seeded shuffle per job, so no card gains from its position."""
    out = list(cards)
    random.Random(_seed(seed, round, "order")).shuffle(out)
    return out


def pick_local(moments: list[Moment], rc: RankContext, target: int) -> list[Moment]:
    """The local judge: the top ``target`` cards after diversity, in rank order (no Claude, no exploration)."""
    return rank(moments, rc, n_cards=target, round=0, n_explore=0)


# ----------------------------------------------------------------------------- trained ranker (phase 5)
def model_path(models_dir: Path, channel: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in channel)[:80] or "local"
    return models_dir / f"ranker_{safe}.json"


def load_model(models_dir: Path, channel: str | None) -> dict | None:
    if not channel:
        return None
    p = model_path(models_dir, channel)
    try:
        return json.loads(p.read_text()) if p.exists() else None
    except Exception:
        return None


def weights_for(models_dir: Path | None, channel: str | None, taste: bool = False) -> dict[str, float]:
    m = load_model(models_dir, channel) if models_dir else None
    if not m:
        return weights(taste=taste)
    return weights(m.get("weights"), int(m.get("n", 0)), taste=taste)
