"""Stage 4: weights, determinism, diversity, hard exclusions, exploration, the learned-weight blend."""

import tempfile
from pathlib import Path

from clipstudio.config import UserSettings
from clipstudio.picking.index import build_index
from clipstudio.picking.proposers import ProposeContext, merge_proposals, overlap_frac, propose
from clipstudio.picking.ranker import DEFAULT_WEIGHTS, WEIGHT_CAP, RankContext, display_order, pick_local, rank, weights
from clipstudio.picking.store import SignalStore
from clipstudio.picking.structure import build_structure
from tests.picking_fixtures import action_curves, audio_profile, topic_transcript


def _setup(minutes=40, **rc_kw):
    t = topic_transcript(minutes)
    s = SignalStore(Path(tempfile.mkdtemp()), "fp")
    cur = action_curves(t.duration, [(200.0 + 300 * i, 206.0 + 300 * i) for i in range(int(minutes * 60 // 300))])
    build_index(s, t, duration=t.duration, curves=cur)
    st = build_structure(t, s, t.duration)
    pc = ProposeContext(t, st, s, None, (20, 45), 10, "gameplay", UserSettings(), "local", duration=t.duration, audio=audio_profile(t.duration), curves=cur, min_score=45)
    ms = merge_proposals(propose(pc), t.duration, (20, 45), st, s)
    for i, m in enumerate(ms, 1):
        m.id = f"C{i}"
    return ms, RankContext(st, s, (20, 45), scorer=pc.scorer, seed="proj1", **rc_kw)


def test_weights_sum_to_one():
    assert abs(sum(DEFAULT_WEIGHTS.values()) - 1) < 1e-9
    assert abs(sum(weights(taste=True).values()) - 1) < 1e-9 and weights(taste=True)["similar_approved"] > 0


def test_deterministic_and_diverse():
    ms, rc = _setup()
    a = [m.id for m in rank(ms, rc, n_cards=12)]
    b = [m.id for m in rank(ms, rc, n_cards=12)]
    assert a == b
    cards = [m for m in rank(ms, rc, n_cards=12) if not m.exploration]
    assert len(cards) == 12
    for i, x in enumerate(cards):
        for y in cards[i + 1 :]:
            assert overlap_frac(x.t0, x.t1, y.t0, y.t1) <= 0.5
    assert display_order(cards, "proj1") == display_order(cards, "proj1") and [m.id for m in display_order(cards, "proj1")] != [m.id for m in cards]


def test_exploration_cards_come_from_lower_ranks():
    ms, rc = _setup(60)
    cards = rank(ms, rc, n_cards=10, round=0, n_explore=2)
    ex = [m for m in cards if m.exploration]
    assert len(ex) == 2 and all(10 < m.rank <= 30 for m in ex)
    assert not any(m.exploration for m in rank(ms, rc, n_cards=10, round=1))


def test_hard_exclusions():
    ms, rc = _setup()
    target = max(ms, key=lambda m: m.features.get("peak", 0))
    rc.used = [(target.t0, target.t1)]
    cards = rank(ms, rc, n_cards=40)
    assert target not in cards and target.meta["excluded"] == "already clipped"
    ms2, rc2 = _setup()
    rc2.banned = ["casino"]
    for m in rank(ms2, rc2, n_cards=40):
        assert "casino" not in " ".join(s.text for s in rc2.structure.sentences[m.s0 : m.s1]).lower()
    ms3, rc3 = _setup()
    first = ms3[0]
    rc3.structure.dead = [(first.t0, first.t1)]
    assert first not in rank(ms3, rc3, n_cards=40) and first.meta["excluded"] == "mostly dead time"


def test_local_judge_is_top_n_without_exploration():
    ms, rc = _setup()
    picks = pick_local(ms, rc, 5)
    assert len(picks) == 5 and not any(m.exploration for m in picks)
    assert [m.rank for m in picks] == sorted(m.rank for m in picks)


def test_learned_weights_blend_and_cap():
    learned = {k: (0.5 if k == "hook" else 0.0) for k in DEFAULT_WEIGHTS}
    small, big = weights(learned, 10), weights(learned, 5000)
    assert small["hook"] < big["hook"]  # alpha grows with the number of decisions
    raw = {k: v for k, v in DEFAULT_WEIGHTS.items()}
    for k, v in raw.items():
        unnorm = weights(learned, 5000)  # renormalised after capping, so allow the cap plus a little slack
        assert unnorm[k] <= v * (1 + WEIGHT_CAP) * 1.3 + 1e-6
