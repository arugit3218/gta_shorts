"""Stage 7 checks on synthetic clips: length, grounding, duplicates (in-project and another campaign), doubts."""

import time

from clipstudio.picking.verify import numbers_in, ungrounded, verify
from tests.director_setup import dctx, make_project  # noqa: F401


def _clip(ctx, cid, start, end, rank=1, title="", hook="", analysis=None, candidate=None):
    now = time.time()
    ctx.db.insert("clips", {"id": cid, "project_id": "p_test", "rank": rank, "start": start, "end": end, "score": 50, "title": title, "hook": hook,
                            "analysis": analysis or {"origin": "claude"}, "edit": {"aspect_ratio": "9:16", "captions": True}, "meta": {}, "candidate_id": candidate, "created_at": now, "updated_at": now})
    return ctx.db.one("SELECT * FROM clips WHERE id = ?", (cid,))


def test_numbers():
    assert numbers_in("Won $1,250 in three spins, x10!") == {"1250", "3", "10"}
    assert ungrounded("Third one in a row", "He won fifty dollars", "he won 50 dollars on the third") == set()
    assert ungrounded("Won 99 dollars", "", "he won fifty dollars") == {"99"}


def test_checks_and_outcomes(dctx):  # noqa: F811
    p = make_project(dctx, campaign={"name": "C", "min_duration": 15, "max_duration": 30})
    t0 = 20.0
    ok = _clip(dctx, "ok", t0, t0 + 20, rank=1, title="Habits matter")
    long_ = _clip(dctx, "long", 100.0, 140.0, rank=2)
    dup = _clip(dctx, "dup", t0 + 2, t0 + 21, rank=3)  # overlaps "ok" by > 50%
    bad_num = _clip(dctx, "num", 200.0, 220.0, rank=4, title="He won 777 dollars")
    doubt = _clip(dctx, "doubt", 300.0, 320.0, rank=5, analysis={"origin": "claude", "claude": {"code": "needs_context", "extended": False}}, candidate="C9")
    res = verify(dctx, p, [ok, long_, dup, bad_num, doubt])
    assert res.accepted == ["ok"]
    assert res.fixed and res.fixed[0]["id"] == "dup" and dctx.db.one("SELECT 1 FROM clips WHERE id = 'dup'") is None
    reasons = {n["id"]: n["reason"] for n in res.needs_you}
    assert "over the 30s maximum" in reasons["long"] and "777" in reasons["num"] and "earlier context" in reasons["C9"]
    assert dctx.db.one("SELECT analysis FROM clips WHERE id = 'num'")["analysis"]["needs_you"]["suggest"] == "retitle"


def test_range_used_for_another_campaign(dctx):  # noqa: F811
    p = make_project(dctx, campaign={"name": "Mine"})
    now = time.time()
    dctx.db.insert("campaigns", {"id": "other", "name": "Other brand", "brief": {}, "created_at": now, "updated_at": now})
    from clipstudio.campaigns.service import source_key

    dctx.db.insert("exports", {"id": "e1", "clip_id": "old", "campaign_id": "other", "source_key": source_key(p), "start": 50.0, "end": 70.0, "created_at": now})
    c = _clip(dctx, "c", 52.0, 70.0)
    res = verify(dctx, p, [c])
    assert res.needs_you and "Other brand" in res.needs_you[0]["reason"]
