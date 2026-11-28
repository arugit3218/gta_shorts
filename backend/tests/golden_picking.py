"""Computes today's highlight/action picks on fixed synthetic inputs (for the refactor golden test).

Run as a script to (re)write tests/data/golden_picking.json; only do that from code known to be correct.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from clipstudio.analysis import action as act  # noqa: E402
from clipstudio.analysis.highlights import find_highlights  # noqa: E402
from clipstudio.jobs.pipeline import merge_candidates  # noqa: E402
from tests.picking_fixtures import action_curves, audio_profile, talk_transcript  # noqa: E402

GOLDEN = Path(__file__).parent / "data" / "golden_picking.json"
W = {"hook": 0.25, "context": 0.2, "emotion": 0.15, "value": 0.15, "story": 0.1, "visual": 0.1, "audio": 0.05}


def _c(c) -> dict:
    return {"start": c.start, "end": c.end, "i0": c.i0, "i1": c.i1, "w0": c.w0, "w1": c.w1, "total": c.score.total, "scores": c.score.scores, "reasons": c.score.reasons, "weak": c.score.weaknesses, "text": c.text, "extras": c.extras}


def compute() -> dict:
    t = talk_transcript(5)
    dur = t.duration
    audio = audio_profile(dur)
    heat = [{"start": i * 5.0, "end": i * 5.0 + 5.0, "value": 0.2 + (0.7 if 100 <= i * 5 < 130 else 0.0)} for i in range(int(dur // 5))]
    out = {}
    for name, kw in {"plain": {}, "heat": {"heat": heat, "chapters": [200.0]}}.items():
        cands, stats = find_highlights(t, audio, source_height=720, weights=W, min_dur=15, max_dur=30, max_clips=6, min_score=0, **kw)
        out[f"highlights_{name}"] = {"cands": [_c(c) for c in cands], "stats": stats}
    curves = action_curves(dur, [(60.0, 66.0), (250.0, 258.0), (400.0, 404.0)])
    for name, kw in {"video": {}, "heat": {"heat": heat}}.items():
        cands, stats = act.find_action_highlights(curves, t, duration=dur, min_dur=15, max_dur=30, max_clips=6, min_score=0, **kw)
        out[f"action_{name}"] = {"cands": [_c(c) for c in cands], "stats": stats}
    audio_only = action_curves(dur, [(120.0, 126.0)], video=False)
    cands, stats = act.find_action_highlights(audio_only, t, duration=dur, min_dur=15, max_dur=30, max_clips=4, min_score=10)
    out["action_audio_only"] = {"cands": [_c(c) for c in cands], "stats": stats}
    sp, _ = find_highlights(t, audio, source_height=720, weights=W, min_dur=15, max_dur=30, max_clips=6, min_score=0)
    ac, _ = act.find_action_highlights(curves, t, duration=dur, min_dur=15, max_dur=30, max_clips=6, min_score=0)
    out["merged"] = [_c(c) for c in merge_candidates(sp, ac, dur, 6, 20)]
    return json.loads(json.dumps(out))


if __name__ == "__main__":
    GOLDEN.write_text(json.dumps(compute(), indent=1, sort_keys=True))
    print("wrote", GOLDEN)
