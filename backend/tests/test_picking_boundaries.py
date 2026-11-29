"""Stage 6: never mid-word, connectors carry their setup, lead-in goes before payoff, cold opens, action cuts."""

import tempfile
from pathlib import Path

import numpy as np

from clipstudio.picking.boundaries import BoundaryContext, NeedsYou, options, resolve
from clipstudio.picking.store import SignalStore
from clipstudio.picking.structure import normalised_lanes
from clipstudio.picking.types import Moment
from clipstudio.analysis.segmentation import normalise_sentences
from tests.conftest import make_transcript

SENTS = [
    "We loaded into the city at night.", "The streets were completely empty.", "So we stole the fastest car we could find.",
    "And the police spotted us right away.", "Which meant the chase was on.", "We drove through the market at full speed.",
    "The car flipped three times and landed on its wheels!", "Nobody could believe we survived that.", "Then we parked and logged off.",
]


def _bc(t, rng=(10.0, 30.0), lanes=None, duration=None):
    s = SignalStore(Path(tempfile.mkdtemp()), "fp")
    n = int(t.duration / 0.5) + 1
    s.put_many(lanes or {"speech": np.ones(n)}, 1)
    sents = normalise_sentences(t)
    return BoundaryContext(t.words, sents, s, rng, duration or t.duration, normalised_lanes(s))


def _m(t, s0, s1, kind="speech", **meta):
    sents = normalise_sentences(t)
    return Moment("C1", sents[s0].start, sents[s1 - 1].end, s0, s1, kind, ["story"], ["text"], {}, meta=meta)


def _inside_word(t, x):
    return any(w.s + 0.01 < x < w.e - 0.01 for w in t.words)


def test_options_never_cut_words_and_respect_length():
    t = make_transcript(SENTS * 2, wps=2.4, gap=0.5)
    bc = _bc(t)
    for s0 in range(0, 12):
        m = _m(t, s0, min(len(t.sentences), s0 + 4), payoff=min(len(t.sentences) - 1, s0 + 3))
        st, en = options(m, bc)
        for o in st + en:
            assert not _inside_word(t, o.t), o
        r = resolve(m, "s0", "e0", bc)
        if not isinstance(r, NeedsYou):
            assert 0.8 * 10 <= r[1] - r[0] <= 30


def test_dangling_connector_start_needs_the_sentence_before():
    t = make_transcript(SENTS, wps=2.4, gap=0.5)
    bc = _bc(t, rng=(5.0, 40.0))
    m = _m(t, 3, 7, payoff=6)  # S3 starts with "And", S4 with "Which"
    st, _ = options(m, bc)
    starts = {o.sentence for o in st}
    assert 3 not in starts and 4 not in starts and 2 not in starts  # "So…" at S2 also dangles
    assert min(starts) <= 1


def test_too_long_drops_lead_in_before_the_payoff():
    t = make_transcript(SENTS, wps=2.4, gap=0.5)
    bc = _bc(t, rng=(5.0, 14.0))
    m = _m(t, 5, 7, payoff=6)
    m.start_opts, m.end_opts = options(m, bc)
    r = resolve(m, "s0", "e0", bc)
    assert not isinstance(r, NeedsYou)
    pay = t.sentences[6]
    assert r[0] <= pay.start and r[1] >= pay.end  # payoff kept whole
    tight = _bc(t, rng=(2.0, 3.0))
    m2 = _m(t, 5, 7, payoff=6)
    assert isinstance(resolve(m2, "s0", "e0", tight), NeedsYou)  # can't fit without cutting the payoff


def test_cold_open_only_when_the_payoff_is_late():
    t = make_transcript(SENTS * 2, wps=2.4, gap=0.5)
    bc = _bc(t, rng=(5.0, 40.0))
    late = _m(t, 0, 7, payoff=6)
    early = _m(t, 5, 8, payoff=6)
    assert any(o.cold_open for o in options(late, bc)[0])
    assert not any(o.cold_open for o in options(early, _bc(t, rng=(5.0, 12.0)))[0])  # only starts near the payoff fit


def test_action_options_follow_the_cut_and_the_baseline():
    t = make_transcript(["okay here we go now"] * 2, wps=2.5, gap=0.5)
    n = 240
    loud = np.full(n, -30.0, np.float32)
    loud[100:120] = -10.0  # action 50–60 s
    cuts = np.zeros(n, np.float32)
    cuts[94] = 1  # scene cut at 47 s, 3 s before the first peak
    ex = np.zeros(n, np.float32)
    ex[100:120] = 1.0
    bc = _bc(t, rng=(5.0, 30.0), lanes={"loud": loud, "cuts": cuts, "excite": ex, "speech": np.zeros(n)}, duration=120.0)
    m = Moment("C2", 45.0, 70.0, -1, -1, "action", ["signals"], ["audio"], {}, meta={"peak_t": 55.0})
    st, en = options(m, bc)
    assert any(abs(o.t - 47.0) < 0.01 for o in st)
    assert any(60.0 <= o.t <= 63.0 for o in en)  # loudness back at baseline for 1 s, plus a 1 s tail
