"""Stage 3: every proposer finds its planted moment; merging; evidence families; regions and loosen."""

import tempfile
from pathlib import Path

import pytest

from clipstudio.campaigns.models import Brief
from clipstudio.config import UserSettings
from clipstudio.picking.index import build_index
from clipstudio.picking.proposers import ProposeContext, merge_proposals, propose, propose_query, propose_rules, propose_signals, propose_story
from clipstudio.picking.store import SignalStore
from clipstudio.picking.structure import build_structure
from clipstudio.picking.types import Proposal
from tests.conftest import make_transcript
from tests.picking_fixtures import action_curves, audio_profile, talk_transcript, topic_transcript

BURST = (250.0, 258.0)


def _ctx(t, mode="gameplay", brief=None, bursts=(BURST,), **kw):
    s = SignalStore(Path(tempfile.mkdtemp()), "fp")
    cur = action_curves(t.duration, list(bursts))
    build_index(s, t, duration=t.duration, curves=cur)
    st = build_structure(t, s, t.duration)
    return ProposeContext(t, st, s, brief, (15, 30), 6, mode, UserSettings(), "local", duration=t.duration, audio=audio_profile(t.duration), curves=cur, min_score=45, **kw)


def _covers(props, t):
    return [p for p in props if p.t0 <= t <= p.t1]


def test_signals_finds_the_burst():
    ctx = _ctx(talk_transcript(5))
    props = propose_signals(ctx)
    hit = _covers(props, 253.0)
    assert hit and max(p.strength for p in hit) > 0.5
    assert {p.family for p in hit} >= {"audio"} and any(p.meta["lane"] == "excite" for p in hit)


def test_story_finds_setup_and_payoff():
    sents = ["We sat down at the table.", "The dealer looked bored.", "Nothing much was happening.",
             "Why did he bet everything on red?", "Nobody at the table could believe it.", "He just smiled at the dealer.",
             "The ball bounced twice.", "It landed on red and he won fifty thousand dollars!", "Then we all went home."] * 2
    t = make_transcript(sents, wps=2.4, gap=0.6)
    props = propose_story(_ctx(t, mode="talk", bursts=()))
    k = next(i for i, s in enumerate(t.sentences) if "fifty thousand" in s.text)
    win = [p for p in props if p.meta.get("payoff") == k]
    assert win, "payoff not nominated"
    q = next(i for i, s in enumerate(t.sentences) if s.text.startswith("Why"))
    assert win[0].meta["setup"] <= q  # walked back to the question


def test_rules_and_query():
    t = talk_transcript(5)
    rules = propose_rules(_ctx(t))
    assert rules and all(0 <= p.strength <= 1 and "rules_score" in p.meta for p in rules)
    brief = Brief(content_notes="Clip the police chase and the car crash moments", banned_keywords=["casino"])
    q = propose_query(_ctx(t, brief=brief))
    chase = next(i for i, s in enumerate(t.sentences) if "police chase" in s.text)
    assert any(p.t0 <= t.sentences[chase].start <= p.t1 for p in q if "police" in p.reason or "chase" in p.reason)
    assert not any("casino" in p.reason for p in q)  # banned words are never searched


def test_merge_clusters_and_counts_families_not_proposers():
    props = [
        Proposal(100, 125, "signals", "audio", 0.9, "flux peak", meta={"lane": "flux"}),
        Proposal(101, 126, "signals", "audio", 0.7, "voice peak", meta={"lane": "voice"}),  # same family
        Proposal(102, 124, "story", "text", 0.6, "payoff"),
        Proposal(300, 320, "query", "text", 0.5, "q"),
    ]
    ms = merge_proposals(props, 600.0, (15, 30))
    assert len(ms) == 2
    m = next(m for m in ms if m.t0 < 200)
    assert m.found_by == ["signals", "story"] and m.features["family_count"] == 2 and m.features["proposer_count"] == 2
    assert merge_proposals([Proposal(100, 125, "signals", "audio", 0.9, "a"), Proposal(100, 125, "rules", "audio", 0.8, "b")], 600.0)[0].features["family_count"] == 1


def test_regions_and_loosen():
    t = talk_transcript(5)
    all_ = propose(_ctx(t))
    only = propose(_ctx(t, regions=[(200.0, 300.0)]))
    assert only and all(p.t0 < 300 and p.t1 > 200 for p in only) and len(only) < len(all_)
    strict = propose_signals(_ctx(t))
    loose = propose_signals(_ctx(t, loosen=0.7))
    assert len(loose) >= len(strict)
    kinds = propose(_ctx(t, kinds=["story"]))
    assert {p.proposer for p in kinds} == {"story"}


def test_110_minute_fixture_gives_40_to_60_moments():
    t = topic_transcript(110)
    bursts = [(200.0 + 420 * i, 206.0 + 420 * i) for i in range(15)]
    ctx = _ctx(t, bursts=bursts)
    ctx.dur_range = (30, 60)
    ms = merge_proposals(propose(ctx), t.duration, (30, 60), ctx.structure, ctx.store)
    assert 40 <= len(ms) <= 60
