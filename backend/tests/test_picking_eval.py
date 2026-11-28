"""The evaluation harness on a synthetic labelled set."""

import json
import time

from clipstudio.config import Env
from clipstudio.context import AppContext
from clipstudio.picking import eval as ev


def _labels(tmp_path):
    d = tmp_path / "ts" / "vid1"
    d.mkdir(parents=True)
    (d / "labels.json").write_text(json.dumps({"video": "fp_abc", "moments": [
        {"id": "m1", "start_window": [100, 104], "payoff_t": 120},
        {"id": "m2", "start_window": [300, 305], "payoff_t": 318},
        {"id": "m3", "start_window": [500, 502], "payoff_t": 530},
        {"id": "m4", "start_window": [700, 701], "payoff_t": 710},
    ]}))
    return tmp_path / "ts"


def test_metrics_on_known_picks(tmp_path):
    ls = ev.load_testset(_labels(tmp_path))[0]
    picks = [
        (102, 125),  # m1: found, start inside the window
        (290, 320),  # m2: found (overlaps window, has payoff) but starts too early
        (505, 540),  # m3: misses the start window entirely
        (50, 60),    # nothing
    ]
    r = ev.evaluate(ls, picks, k=8)
    assert r.found == ["m1", "m2"] and r.boundary_ok == ["m1"]
    assert r.recall == 0.5 and r.boundary == 0.5
    assert ev.evaluate(ls, [(50, 60), (102, 125)], k=1).found == []  # only the top k count


def test_run_against_a_database(tmp_path):
    ctx = AppContext.create(Env(home=tmp_path / "home", frontend_dist=tmp_path / "nd"))
    now = time.time()
    ctx.db.insert("projects", {"id": "p1", "name": "v", "source_type": "path", "fingerprint": "fp_abc", "status": "ready", "created_at": now, "updated_at": now})
    for i, (s, e) in enumerate([(102, 125), (700, 712)], 1):
        ctx.db.insert("clips", {"id": f"c{i}", "project_id": "p1", "rank": i, "start": s, "end": e, "score": 50, "created_at": now, "updated_at": now})
    ctx.db.insert("clip_events", {"id": "e1", "clip_id": "c1", "kind": "approved", "at": now})
    ctx.db.insert("clip_events", {"id": "e2", "clip_id": "c2", "kind": "approved", "at": now})
    ctx.db.insert("clip_events", {"id": "e3", "clip_id": "c2", "kind": "trimmed", "before": {"start": 699, "end": 712}, "after": {"start": 700, "end": 712}, "at": now})
    s = ev.run(ctx, _labels(tmp_path), "clips")
    assert s["recall_at_k"] == 0.5 and s["boundary_accuracy"] == 1.0
    assert s["first_pass_approval"] == 0.5  # c2 needed a trim
    assert "recall@8" in ev.table(s, 8)
    missing = tmp_path / "ts" / "vid2"
    missing.mkdir()
    (missing / "labels.json").write_text(json.dumps({"video": "nope", "moments": []}))
    assert ev.run(ctx, tmp_path / "ts")["errors"][0]["video"] == "vid2"
