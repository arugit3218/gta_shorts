"""Stage 6: Boundaries. Where each clip starts and ends: a few scored options per moment.

Start options: the moment's first sentence (``s0`` by default), one and two sentences earlier for setup,
never a sentence that opens on a dangling connector without the one before it; for action, the latest scene
cut or quiet point 2–4 s before the first action peak; a cold-open flag when the payoff is 8 s or more in.
End options: the last sentence plus the tail (or 1 s after a laugh/voice burst that follows within 3 s),
the next sentence end; for action, 1 s after loudness settles back to its baseline.
Cuts never split a word. Too long: leading sentences go first; the payoff is never cut.
"""

from __future__ import annotations

import re
from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field

import numpy as np

from ..analysis import action as act
from ..analysis.highlights import LEAD_IN, TAIL_OUT
from ..transcription.types import Sentence, Word
from .store import STEP, SignalStore
from .structure import mmss
from .types import Moment, Option

W_COMPLETE, W_PAYOFF, W_LEN, W_SILENCE, W_CUT = 0.30, 0.25, 0.20, 0.15, 0.10
DANGLING = ("and", "so", "but", "because", "then", "that's why", "thats why", "which", "or", "also", "plus", "cause")
MIN_FACTOR = 0.8  # never shorter than 0.8 × the minimum length
COLD_OPEN_AFTER = 8.0
BURST_WINDOW = 3.0
MAX_EXTRA_STARTS, MAX_EXTRA_ENDS = 2, 1


@dataclass
class BoundaryContext:
    words: list[Word]
    sentences: list[Sentence]
    store: SignalStore
    dur_range: tuple[float, float]
    duration: float
    norm: dict[str, np.ndarray] = field(default_factory=dict)
    lead_extra: int = 0  # feedback "needs_context": one more lead-in sentence by default
    settings: object | None = None
    spans: list[tuple[float, float]] = field(init=False, repr=False)  # word (start, end), sorted

    def __post_init__(self) -> None:
        self.spans = sorted((w.s, w.e) for w in self.words)


@dataclass
class NeedsYou:
    reason: str
    suggest: str | None = None


def _dangling(text: str) -> bool:
    low = re.sub(r"[^a-z' ]", "", text.lower()).strip()
    return any(low == d or low.startswith(d + " ") for d in DANGLING)


def _sent_start(bc: BoundaryContext, k: int) -> float:
    s = bc.sentences[k]
    w0 = s.i0
    t = bc.words[w0].s - LEAD_IN
    if w0 > 0:
        t = max(t, (bc.words[w0 - 1].e + bc.words[w0].s) / 2)
    return round(max(0.0, t), 3)


def _sent_end(bc: BoundaryContext, k: int) -> float:
    s = bc.sentences[k]
    w1 = s.i1
    t = bc.words[w1 - 1].e + TAIL_OUT
    if w1 < len(bc.words):
        t = min(t, (bc.words[w1 - 1].e + bc.words[w1].s) / 2)
    return round(min(bc.duration, t), 3)


def _snap_out(bc: BoundaryContext, t: float, edge: str) -> float:
    """Never cut inside a word: move a start to before the word, an end to after it."""
    for w in bc.words:
        if w.s - 0.02 < t < w.e + 0.02:
            return round(max(0.0, w.s - LEAD_IN), 3) if edge == "start" else round(min(bc.duration, w.e + TAIL_OUT), 3)
        if w.s > t:
            break
    return round(t, 3)


def _back_over_connectors(bc: BoundaryContext, k: int) -> int:
    while k > 0 and _dangling(bc.sentences[k].text):
        k -= 1
    return k


def _burst_after(bc: BoundaryContext, t: float) -> float | None:
    """End of a laugh / voice burst that starts within 3 s after ``t``."""
    lanes = [bc.norm[k] for k in ("laugh", "voice") if k in bc.norm]
    if not lanes:
        return None
    a = int(t / STEP)
    b = int((t + BURST_WINDOW) / STEP) + 1
    for lane in lanes:
        hits = np.nonzero(lane[a:b] >= 0.6)[0]
        if hits.size:
            j = a + int(hits[0])
            while j < lane.size and lane[j] >= 0.6:
                j += 1
            return min(bc.duration, j * STEP + 1.0)
    return None


def _peak_times(m: Moment, bc: BoundaryContext) -> tuple[float | None, float | None]:
    ex = bc.norm.get("excite")
    if ex is None or ex.size == 0:
        p = m.meta.get("peak_t")
        return p, p
    a, b = int(m.t0 / STEP), max(int(m.t0 / STEP) + 1, int(m.t1 / STEP))
    seg = ex[a:b]
    if seg.size == 0 or float(seg.max()) <= 0:
        p = m.meta.get("peak_t")
        return p, p
    hot = np.nonzero(seg >= 0.8 * float(seg.max()))[0]
    return (a + int(hot[0])) * STEP, (a + int(hot[-1])) * STEP


def _action_start(m: Moment, bc: BoundaryContext, first_peak: float) -> float:
    cuts = bc.store.get("cuts")
    lo_t, hi_t = max(0.0, first_peak - 4.0), max(0.0, first_peak - 2.0)
    if cuts is not None and cuts.size:
        idx = [i for i in range(int(lo_t / STEP), int(hi_t / STEP) + 1) if i < cuts.size and cuts[i] > 0]
        if idx:
            return idx[-1] * STEP
    loud = bc.store.get("loud")
    if loud is not None and loud.size:
        base = act._rolling_median(loud, 120)
        idx = [i for i in range(int(lo_t / STEP), int(hi_t / STEP) + 1) if i < loud.size and loud[i] <= base[i] - 6.0]
        if idx:
            return idx[-1] * STEP
    return max(0.0, first_peak - 3.0)


def _action_end(m: Moment, bc: BoundaryContext, last_peak: float) -> float:
    loud = bc.store.get("loud")
    if loud is not None and loud.size:
        base = act._rolling_median(loud, 120)
        calm = loud <= base + 1.5
        for i in range(int(last_peak / STEP) + 1, loud.size - 1):
            if calm[i] and calm[i + 1]:  # stays at baseline for 1 s
                return min(bc.duration, i * STEP + 1.0 + 1.0)
    return min(bc.duration, last_peak + 3.0)


def _near_cut(bc: BoundaryContext, t: float) -> bool:
    cuts = bc.store.get("cuts")
    if cuts is None or cuts.size == 0:
        return False
    a, b = int((t - 0.3) / STEP), int((t + 0.3) / STEP) + 1
    return bool(np.any(cuts[max(0, a) : b] > 0))


def _gap_at(bc: BoundaryContext, t: float) -> bool:
    """At least 0.25 s with no speech around the cut."""
    # only words starting in (t - 5, t + 0.125) can count; found by bisection, as this runs for every option pair
    near = bc.spans[bisect_left(bc.spans, (t - 5.01,)) : bisect_left(bc.spans, (t + 0.125,))]
    return not any(e > t - 0.125 for s, e in near if abs(s - t) < 5)


def _payoff_time(m: Moment, bc: BoundaryContext, last_peak: float | None) -> float | None:
    k = m.meta.get("payoff")
    if isinstance(k, int) and 0 <= k < len(bc.sentences):
        s = bc.sentences[k]
        return (s.start + s.end) / 2
    if m.kind != "speech" and last_peak is not None:
        return last_peak
    if m.s1 > m.s0 >= 0:
        s = bc.sentences[m.s1 - 1]
        return (s.start + s.end) / 2
    return last_peak


def _len_fit(d: float, lo: float, hi: float) -> float:
    if d < lo:
        return max(0.0, 1 - (lo - d) / (0.5 * lo))
    if d > hi:
        return max(0.0, 1 - (d - hi) / (0.5 * hi))
    return 1.0


def pair_score(st: Option, en: Option, m: Moment, bc: BoundaryContext, payoff_t: float | None, action: bool) -> float:
    lo, hi = bc.dur_range
    d = en.t - st.t
    complete = 0.0
    if st.sentence is not None:
        complete += 0.5
    if en.sentence is not None and bc.sentences[en.sentence].text.rstrip().endswith((".", "!", "?")):
        complete += 0.5
    payoff = 1.0 if payoff_t is not None and st.t + 0.6 * d <= payoff_t <= en.t - 0.5 else 0.0
    silence = (_gap_at(bc, st.t) + _gap_at(bc, en.t)) / 2
    cut = (_near_cut(bc, st.t) + _near_cut(bc, en.t)) / 2 if action else 0.0
    return round(W_COMPLETE * complete + W_PAYOFF * payoff + W_LEN * _len_fit(d, lo, hi) + W_SILENCE * silence + W_CUT * cut, 4)


def options(m: Moment, bc: BoundaryContext) -> tuple[list[Option], list[Option]]:
    lo, hi = bc.dur_range
    first_peak, last_peak = _peak_times(m, bc)
    starts: list[Option] = []
    ends: list[Option] = []
    speechy = m.s0 >= 0 and m.s1 > m.s0 and bc.sentences
    if speechy:
        k0 = _back_over_connectors(bc, max(0, m.s0 - bc.lead_extra))
        seen = set()
        for k in (k0, k0 - 1, k0 - 2):
            if k < 0:
                continue
            k = _back_over_connectors(bc, k)
            if k in seen:
                continue
            seen.add(k)
            starts.append(Option("", _sent_start(bc, k), k, f"S{k}", 0.0))
        # later starts, for when the clip is too long (lead-in goes before the payoff ever does)
        pay = m.meta.get("payoff") if isinstance(m.meta.get("payoff"), int) else m.s1 - 1
        for k in range(k0 + 1, min(pay, m.s1 - 1) + 1):
            if not _dangling(bc.sentences[k].text):
                starts.append(Option("", _sent_start(bc, k), k, f"S{k}", 0.0))
        k1 = m.s1 - 1
        t_end = _sent_end(bc, k1)
        burst = _burst_after(bc, bc.sentences[k1].end)
        ends.append(Option("", round(max(t_end, burst), 3) if burst else t_end, k1, f"S{k1}+1s" if burst else f"S{k1}", 0.0))
        if k1 + 1 < len(bc.sentences):
            ends.append(Option("", _sent_end(bc, k1 + 1), k1 + 1, f"S{k1 + 1}", 0.0))
    if m.kind != "speech" and first_peak is not None:
        ta = _snap_out(bc, _action_start(m, bc, first_peak), "start")
        starts.append(Option("", ta, None, f"cut {mmss(ta)}", 0.0))
        te = _snap_out(bc, _action_end(m, bc, last_peak or first_peak), "end")
        ends.append(Option("", te, None, f"settle {mmss(te)}", 0.0))
    if not starts:
        starts.append(Option("", _snap_out(bc, m.t0, "start"), None, mmss(m.t0), 0.0))
    if not ends:
        ends.append(Option("", _snap_out(bc, m.t1, "end"), None, mmss(m.t1), 0.0))
    payoff_t = _payoff_time(m, bc, last_peak)
    action = m.kind != "speech"
    pairs = []
    for s in starts:
        for e in ends:
            d = e.t - s.t
            if d < MIN_FACTOR * lo or d > hi or (payoff_t is not None and not (s.t <= payoff_t <= e.t)):
                continue
            pairs.append((pair_score(s, e, m, bc, payoff_t, action), s, e))
    if not pairs:  # nothing fits the length rules: keep the natural cut, flagged by resolve()
        s, e = starts[0], ends[0]
        pairs = [(pair_score(s, e, m, bc, payoff_t, action), s, e)]
    pairs.sort(key=lambda x: -x[0])
    best_s, best_e = pairs[0][1], pairs[0][2]
    s_ranked = [best_s] + [p[1] for p in pairs if p[1] is not best_s]
    e_ranked = [best_e] + [p[2] for p in pairs if p[2] is not best_e]
    pair_of = {}
    for sc, s, e in pairs:
        pair_of.setdefault(id(s), sc)
        pair_of.setdefault(id(e), sc)
    out_s: list[Option] = []
    for o in s_ranked:
        if all(abs(o.t - x.t) > 0.05 for x in out_s):
            out_s.append(o)
        if len(out_s) > MAX_EXTRA_STARTS:
            break
    out_e: list[Option] = []
    for o in e_ranked:
        if all(abs(o.t - x.t) > 0.05 for x in out_e):
            out_e.append(o)
        if len(out_e) > MAX_EXTRA_ENDS:
            break
    for i, o in enumerate(out_s):
        o.id, o.score = f"s{i}", pair_of.get(id(o), 0.0)
    for i, o in enumerate(out_e):
        o.id, o.score = f"e{i}", pair_of.get(id(o), 0.0)
    if payoff_t is not None and out_s[0].t <= payoff_t <= out_e[0].t and payoff_t - out_s[0].t >= COLD_OPEN_AFTER:
        pk = m.meta.get("payoff") if isinstance(m.meta.get("payoff"), int) else None
        out_s.append(Option(f"s{len(out_s)}", out_s[0].t, out_s[0].sentence, f"cold-open S{pk}" if pk is not None else f"cold-open {mmss(payoff_t)}", out_s[0].score, cold_open=True))
    return out_s, out_e


def resolve(m: Moment, start_id: str, end_id: str, bc: BoundaryContext) -> tuple[float, float] | NeedsYou:
    """The chosen option pair as times, shortened from the front if it's too long; NeedsYou if it can't fit."""
    if not m.start_opts or not m.end_opts:
        m.start_opts, m.end_opts = options(m, bc)
    so = next((o for o in m.start_opts if o.id == start_id), None)
    eo = next((o for o in m.end_opts if o.id == end_id), None)
    if so is None or eo is None:
        return NeedsYou(f"unknown option {start_id if so is None else end_id}", "s0")
    lo, hi = bc.dur_range
    t0, t1 = so.t, eo.t
    if t1 - t0 > hi and so.sentence is not None and bc.sentences:
        pay = m.meta.get("payoff") if isinstance(m.meta.get("payoff"), int) else (m.s1 - 1 if m.s1 > 0 else so.sentence)
        k = so.sentence
        while t1 - t0 > hi and k + 1 <= pay:
            k += 1
            if not _dangling(bc.sentences[k].text):
                t0 = _sent_start(bc, k)
    if t1 - t0 > hi:
        return NeedsYou(f"{t1 - t0:.0f}s is over the {hi:.0f}s maximum, and shortening it would cut the payoff", "a shorter end option or trim by hand")
    if t1 - t0 < MIN_FACTOR * lo:
        nxt = next((o.id for o in m.start_opts if eo.t - o.t >= MIN_FACTOR * lo), None)
        return NeedsYou(f"{t1 - t0:.0f}s is under the {lo:.0f}s minimum", nxt)
    return round(t0, 3), round(t1, 3)


def attach(moments: list[Moment], bc: BoundaryContext) -> None:
    for m in moments:
        m.start_opts, m.end_opts = options(m, bc)
