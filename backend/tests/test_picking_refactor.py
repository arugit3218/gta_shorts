"""Golden test: the refactored find_highlights / find_action_highlights / merge_candidates return exactly what
the code on main (6e8bd72) returned on the same fixed synthetic inputs (tests/data/golden_picking.json)."""

import json

from clipstudio.analysis import action as act
from clipstudio.analysis.highlights import score_windows
from tests.golden_picking import GOLDEN, W, compute
from tests.picking_fixtures import action_curves, audio_profile, talk_transcript


def test_outputs_identical_to_main():
    want = json.loads(GOLDEN.read_text())
    got = compute()
    assert set(got) == set(want)
    for k in want:
        assert got[k] == want[k], k


def test_windows_are_the_unselected_pool():
    t = talk_transcript(5)
    ws = score_windows(t, audio_profile(t.duration), source_height=720, weights=W, min_dur=15, max_dur=30)
    assert len(ws) > 50 and all(15 <= w.duration <= 30 for w in ws)
    assert [w.score.total for w in ws] == sorted((w.score.total for w in ws), reverse=True)
    aw = act.action_windows(action_curves(t.duration, [(60.0, 66.0)]), t, duration=t.duration, min_dur=15, max_dur=30, max_clips=6)
    assert aw and any(w.start <= 63 <= w.end for w in aw)
