"""Stage 2: Structure. A small map of the video (topic segments with keywords and peaks) and dead time.

Sentence ids are positions in ``normalise_sentences(transcript)`` (deterministic for a transcript);
Claude refers to them as ``S<n>``. Dead time needs silence *and* (when video lanes exist) stillness:
a quiet chase has no speech but high motion, so it stays live.
"""

from __future__ import annotations

import math
from collections import Counter
from dataclasses import dataclass, field

import numpy as np

from ..analysis import action as act
from ..analysis.lexicon import content_tokens
from ..analysis.segmentation import normalise_sentences, topic_boundaries
from ..transcription.types import Sentence, Transcript
from .index import sentences_hash
from .store import STEP, SignalStore
from .tokens import estimate_text

SEGMENT_MIN = 180.0
SEGMENT_MAX = 480.0
DEAD_MIN = 20.0
KEYWORDS_PER_SEGMENT = 6
PEAKS_PER_SEGMENT = 2
# short labels for the lanes that fired at a peak
PEAK_LABELS = {"flux": "bang", "loud": "loud", "voice": "shout", "motion": "motion", "hud": "hud", "reaction": "react", "heat": "replay", "chat": "chat", "laugh": "laugh", "gunfire": "gun"}


@dataclass
class Segment:
    id: str
    t0: float
    t1: float
    s0: int
    s1: int
    keywords: list[str]
    peaks: list[tuple[float, str]]
    wpm: float


@dataclass
class Structure:
    sentences: list[Sentence]
    segments: list[Segment]
    dead: list[tuple[float, float]]
    map_text: str
    sentences_hash: str = ""
    duration: float = 0.0
    norm: dict[str, np.ndarray] = field(default_factory=dict, repr=False)  # lanes scaled 0..1 against their local baseline

    def sentence_at(self, t: float) -> int:
        for k, s in enumerate(self.sentences):
            if s.end >= t:
                return k
        return max(0, len(self.sentences) - 1)

    def sentence_range(self, t0: float, t1: float) -> tuple[int, int]:
        inside = [k for k, s in enumerate(self.sentences) if s.end > t0 + 0.05 and s.start < t1 - 0.05]
        return (inside[0], inside[-1] + 1) if inside else (-1, -1)

    def dead_frac(self, t0: float, t1: float) -> float:
        dur = max(1e-6, t1 - t0)
        return sum(max(0.0, min(b, t1) - max(a, t0)) for a, b in self.dead) / dur


def mmss(t: float) -> str:
    t = max(0, int(round(t)))
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def normalised_lanes(store: SignalStore) -> dict[str, np.ndarray]:
    out = {}
    for k in ("excite", "flux", "loud", "voice", "motion", "hud", "reaction", "heat", "chat", "laugh", "gunfire"):
        a = store.get(k)
        if a is None or a.size == 0:
            continue
        out[k] = np.clip(a, 0, 1) if k in ("excite", "reaction", "heat") else act._norm(a)
    return out


def dead_ranges(store: SignalStore, duration: float, min_len: float = DEAD_MIN) -> list[tuple[float, float]]:
    speech = store.get("speech")
    loud = store.get("loud")
    if loud is None or loud.size == 0:
        loud = store.get("rms")
    if speech is None or loud is None or loud.size == 0:
        return []
    n = min(speech.size, loud.size)
    floor = float(np.percentile(loud[:n], 15)) + 3.0
    quiet = (speech[:n] <= 0) & (loud[:n] <= floor)
    motion = store.get("motion")
    if motion is not None and motion.size:
        m = act._resample(motion, n)
        still = m <= float(np.percentile(m, 15))
        busy = np.zeros(n, bool)
        for k in ("cuts", "hud", "flux"):
            a = store.get(k)
            if a is not None and a.size:
                a = act._resample(a, n)
                busy |= (a > 0) if k == "cuts" else (act._norm(a) > 0.5)
        quiet &= still & ~busy
    out = []
    i = 0
    while i < n:
        if quiet[i]:
            j = i
            while j < n and quiet[j]:
                j += 1
            if (j - i) * STEP >= min_len:
                out.append((round(i * STEP, 2), round(min(duration, j * STEP), 2)))
            i = j
        else:
            i += 1
    return out


def _segments_from_boundaries(sentences: list[Sentence], depth: np.ndarray, bounds: list[int], duration: float) -> list[tuple[int, int]]:
    n = len(sentences)
    if n == 0:
        return []
    cuts = sorted(set(b for b in bounds if 0 < b < n))
    segs = [(a, b) for a, b in zip([0, *cuts], [*cuts, n])]
    t = lambda a, b: (sentences[b - 1].end if b < n else max(duration, sentences[-1].end)) - (sentences[a].start if a > 0 else 0.0)  # noqa: E731
    # merge short segments into the shorter neighbour
    changed = True
    while changed and len(segs) > 1:
        changed = False
        for k, (a, b) in enumerate(segs):
            if t(a, b) >= SEGMENT_MIN:
                continue
            if k == 0:
                j = 1
            elif k == len(segs) - 1:
                j = k - 1
            else:
                j = k - 1 if t(*segs[k - 1]) <= t(*segs[k + 1]) else k + 1
            lo, hi = min(k, j), max(k, j)
            segs[lo : hi + 1] = [(segs[lo][0], segs[hi][1])]
            changed = True
            break
    # split long segments at the deepest inner boundary (or the sentence nearest the middle)
    out: list[tuple[int, int]] = []
    stack = list(reversed(segs))
    while stack:
        a, b = stack.pop()
        if t(a, b) <= SEGMENT_MAX or b - a < 2:
            out.append((a, b))
            continue
        inner = [(float(depth[i]), i) for i in range(a + 1, b) if depth[i] > 0 and t(a, i) >= SEGMENT_MIN and t(i, b) >= SEGMENT_MIN]
        if inner:
            cut = max(inner)[1]
        else:
            mid = (sentences[a].start + sentences[b - 1].end) / 2
            cut = min(range(a + 1, b), key=lambda i: abs(sentences[i].start - mid))
        stack.extend([(cut, b), (a, cut)])
    return out


def build_structure(transcript: Transcript, store: SignalStore, duration: float) -> Structure:
    sentences = normalise_sentences(transcript)
    norm = normalised_lanes(store)
    dead = dead_ranges(store, duration)
    if sentences:
        topics = topic_boundaries(sentences)
        pairs = _segments_from_boundaries(sentences, topics.depth, topics.boundaries, duration)
    else:
        pairs = []
    # document frequencies per segment for tf-idf keywords
    seg_tokens = [Counter(tok for s in sentences[a:b] for tok in content_tokens(s.text)) for a, b in pairs]
    df = Counter(tok for c in seg_tokens for tok in c)
    segs: list[Segment] = []
    if pairs:
        bounds = [(sentences[a].start if k > 0 else 0.0, sentences[b - 1].end if k < len(pairs) - 1 else max(duration, sentences[-1].end)) for k, (a, b) in enumerate(pairs)]
        # make segments contiguous in time
        bounds = [(bounds[k][0] if k == 0 else bounds[k - 1][1], bounds[k][1]) for k in range(len(bounds))]
    elif duration > 0:  # no speech: fixed-length time segments
        step = (SEGMENT_MIN + SEGMENT_MAX) / 2
        k = max(1, math.ceil(duration / step))
        bounds = [(i * duration / k, (i + 1) * duration / k) for i in range(k)]
        pairs = [(-1, -1)] * k
        seg_tokens = [Counter()] * k
    else:
        bounds = []
    ex = norm.get("excite")
    for k, ((a, b), (t0, t1)) in enumerate(zip(pairs, bounds)):
        tf = seg_tokens[k]
        scored = sorted(tf, key=lambda w: (-(tf[w] * math.log((1 + len(pairs)) / (1 + df[w])) + tf[w] * 1e-3), w))
        peaks: list[tuple[float, str]] = []
        if ex is not None and ex.size:
            i0, i1 = int(t0 / STEP), max(int(t0 / STEP) + 1, int(t1 / STEP))
            seg = ex[i0:i1]
            if seg.size:
                cand = act._peaks(seg, radius=int(10 / STEP), floor=max(0.2, float(np.percentile(ex, 80))))
                for j in sorted(cand, key=lambda j: -seg[j])[:PEAKS_PER_SEGMENT]:
                    peaks.append(((i0 + j) * STEP, peak_label(norm, i0 + j)))
                peaks.sort()
        nwords = sum(s.i1 - s.i0 for s in sentences[a:b]) if a >= 0 else 0
        kws = [surface_forms(sentences[a:b]).get(w, w) for w in scored[:KEYWORDS_PER_SEGMENT]] if a >= 0 else []
        segs.append(Segment(f"M{k + 1}", round(t0, 2), round(t1, 2), a, b, kws, peaks, round(nwords / max(1e-6, (t1 - t0) / 60), 1)))
    st = Structure(sentences, segs, dead, "", sentences_hash(sentences), duration, norm)
    st.map_text = render_map(st)
    return st


def surface_forms(sentences) -> dict[str, str]:
    """Stem → the word as most often spoken ("rac" → "racing"), so the map reads naturally."""
    import re

    seen: dict[str, Counter] = {}
    for sent in sentences:
        for raw in re.findall(r"[a-zA-Z']+", sent.text.lower()):
            toks = content_tokens(raw)
            if len(toks) == 1:
                seen.setdefault(toks[0], Counter())[raw] += 1
    return {k: c.most_common(1)[0][0] for k, c in seen.items()}


def peak_label(norm: dict[str, np.ndarray], i: int) -> str:
    fired = []
    for k, lab in PEAK_LABELS.items():
        a = norm.get(k)
        if a is not None and i < a.size and float(a[max(0, i - 2) : i + 3].max()) >= 0.5:
            fired.append(lab)
    return "+".join(dict.fromkeys(fired)) or "peak"


def render_map(st: Structure) -> str:
    lines = []
    for s in st.segments:
        parts = [f"{s.id} {mmss(s.t0)}-{mmss(s.t1)}"]
        if s.keywords:
            parts.append("keywords: " + ", ".join(s.keywords))
        if s.peaks:
            parts.append("peaks: " + ", ".join(f"{mmss(t)} {lab}" for t, lab in s.peaks))
        parts.append(f"{s.wpm:.0f} wpm")
        lines.append(" | ".join(parts))
    for a, b in st.dead:
        lines.append(f"[dead {mmss(a)}-{mmss(b)} no speech or action]")
    return "\n".join(lines)


def map_tokens(st: Structure) -> int:
    return estimate_text(st.map_text)


def to_cache(st: Structure) -> dict:
    return {"hash": st.sentences_hash, "segments": [s.__dict__ for s in st.segments], "dead": st.dead, "map": st.map_text}
