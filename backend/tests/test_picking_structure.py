"""Stage 2: segments, map lines, sentence ids and the token budget."""

import re

from clipstudio.picking.index import build_index
from clipstudio.picking.store import SignalStore
from clipstudio.picking.structure import SEGMENT_MAX, SEGMENT_MIN, build_structure, map_tokens
from tests.picking_fixtures import action_curves, topic_transcript


def _st(tmp_path, fp="fp"):
    t = topic_transcript(60)
    s = SignalStore(tmp_path, fp)
    build_index(s, t, duration=t.duration, curves=action_curves(t.duration, [(600.0, 606.0), (1900.0, 1905.0)]))
    return t, build_structure(t, s, t.duration)


def test_segments_cover_the_video_within_bounds(tmp_path):
    t, st = _st(tmp_path)
    assert len(st.segments) >= 6
    for seg in st.segments:
        assert SEGMENT_MIN <= seg.t1 - seg.t0 <= SEGMENT_MAX, (seg.id, seg.t0, seg.t1)
    assert st.segments[0].t0 == 0 and abs(st.segments[-1].t1 - t.duration) < 1
    assert all(a.t1 == b.t0 for a, b in zip(st.segments, st.segments[1:]))


def test_sentence_ids_stable_and_map_format(tmp_path):
    t, st = _st(tmp_path)
    _, st2 = _st(tmp_path, "fp2")
    assert st.sentences_hash == st2.sentences_hash and len(st.sentences) == len(st2.sentences)
    line = st.map_text.splitlines()[0]
    assert re.match(r"^M1 0:00-\d+:\d\d \| keywords: [a-z]+(, [a-z]+){5} \| (peaks: .+ \| )?\d+ wpm$", line), line
    assert any(re.search(r"peaks: .*\b(10:0\d|9:5\d) bang", l) for l in st.map_text.splitlines())  # the planted burst at 600 s
    assert "bonus" in st.map_text or "racing" in st.map_text  # spoken words, not stems


def test_map_token_budget(tmp_path):
    t, st = _st(tmp_path)
    assert map_tokens(st) / (t.duration / 3600) < 1200
