"""Stage 1 index lanes and dead time (silence alone is not dead time)."""

import numpy as np

from clipstudio.analysis import action as act
from clipstudio.picking.index import build_index, speech_lane
from clipstudio.picking.store import SignalStore
from clipstudio.picking.structure import dead_ranges
from tests.conftest import make_transcript
from tests.picking_fixtures import action_curves, talk_transcript


def test_lanes_from_existing_curves(tmp_path):
    t = talk_transcript(2)
    c = action_curves(t.duration, [(40.0, 46.0)])
    s = SignalStore(tmp_path, "fp")
    heat = [{"start": i * 5.0, "end": i * 5.0 + 5, "value": 0.3} for i in range(int(t.duration // 5))]
    rec = build_index(s, t, duration=t.duration, curves=c, heat=heat)
    assert {"loud", "flux", "voice", "motion", "cuts", "hud", "reaction", "speech", "heat", "excite"} <= set(rec["lanes"])
    v, at = s.peak("excite", 0, t.duration)
    assert 38 <= at <= 50 and v > 0
    assert rec["sentences_hash"] and len(rec["sentences_hash"]) == 16
    sp = s.get("speech")
    assert sp.max() > 0 and abs(sp.sum() * 0.5 - len(t.words)) < 1


def _silent(n_quiet_from: int, n_quiet_to: int, n: int = 240):
    loud = np.full(n, -20.0, np.float32)
    loud[n_quiet_from:n_quiet_to] = -55.0
    return loud


def test_silent_but_moving_is_not_dead(tmp_path):
    n = 240  # 120 s
    t = make_transcript(["one two three four five six seven eight nine ten"] * 3)  # speech only in the first ~12 s
    s = SignalStore(tmp_path, "a")
    motion = np.full(n, 3.0, np.float32)
    motion[60:200] = 40.0  # a quiet chase: no speech, no sound, lots of motion
    s.put_many({"loud": _silent(60, 200), "speech": speech_lane(t, n), "motion": motion, "cuts": np.zeros(n), "hud": np.zeros(n), "flux": np.ones(n)}, 1)
    assert dead_ranges(s, 120.0) == []
    s2 = SignalStore(tmp_path, "b")
    s2.put_many({"loud": _silent(60, 200), "speech": speech_lane(t, n), "motion": np.full(n, 3.0, np.float32), "cuts": np.zeros(n), "hud": np.zeros(n), "flux": np.ones(n)}, 1)
    d = dead_ranges(s2, 120.0)
    assert len(d) == 1 and 29 <= d[0][0] <= 31 and 99 <= d[0][1] <= 101


def test_audio_only_silence_is_dead(tmp_path):
    n = 240
    s = SignalStore(tmp_path, "c")
    s.put_many({"loud": _silent(20, 120), "speech": np.zeros(n)}, 1)
    assert dead_ranges(s, 120.0) == [(10.0, 60.0)]
