"""Full-read paging, the memory block, and rescuing a candidate Claude skipped."""

import tempfile
import time
from pathlib import Path

from clipstudio.picking import persist
from clipstudio.picking.cards import PAGE_TOKENS, pages, render_page
from clipstudio.picking.index import build_index
from clipstudio.picking.learn import events, memory_block, record
from clipstudio.picking.store import SignalStore
from clipstudio.picking.structure import build_structure
from clipstudio.picking.tokens import estimate_text
from clipstudio.picking.types import Moment
from tests.director_setup import call, dclient, dctx, make_project  # noqa: F401
from tests.picking_fixtures import topic_transcript


def test_full_read_pages_within_budget_with_each_marker_once():
    t = topic_transcript(60)
    s = SignalStore(Path(tempfile.mkdtemp()), "fp")
    build_index(s, t, duration=t.duration)
    st = build_structure(t, s, t.duration)
    pg = pages(st)
    assert len(pg) >= 2 and pg[0][0] == 0 and pg[-1][1] == len(st.sentences)
    cards = [Moment(f"C{i}", 0, 0, k, k + 3, "speech", [], [], {}) for i, k in enumerate(range(5, len(st.sentences) - 5, 97), 1)]
    seen = ""
    for i in range(1, len(pg) + 1):
        text, n = render_page(st, i, cards)
        assert n == len(pg) and estimate_text(text) <= PAGE_TOKENS * 1.15
        seen += text
    for c in cards:
        assert seen.count(f"[{c.id}> ") == 1 and seen.count(f" <{c.id}]") == 1


def test_memory_block(dctx):  # noqa: F811
    assert memory_block(dctx.db, "ch") == ""
    now = time.time()
    for i in range(30):
        cid = f"c{i}"
        record(dctx.db, cid, "created", after={"start": 0, "end": 20 + i}, channel="ch", project_id="p")
        record(dctx.db, cid, "approved" if i % 3 else "rejected", channel="ch", project_id="p")
        if i % 4 == 0:
            record(dctx.db, cid, "trimmed", before={"start": 10, "end": 30}, after={"start": 6, "end": 30}, channel="ch", project_id="p")
    block = memory_block(dctx.db, "ch")
    assert block.startswith("[MEMORY channel=ch n=20]") and "Approved length" in block and "earlier by about 4 s" in block
    assert estimate_text(block) < 150


def test_skipped_and_restore(dclient, dctx):  # noqa: F811
    make_project(dctx)
    call(dclient, "open_video", {"video": "p_test"})
    cid = [m.id for m in persist.load_moments(dctx.db, "p_test") if m.shown_round is not None][0]
    call(dclient, "save_verdicts", {"video": "p_test", "verdicts": [{"card": cid, "v": "drop", "code": "weak"}]})
    sk = dclient.get("/api/projects/p_test/skipped").json()["skipped"]
    assert [x["id"] for x in sk] == [cid] and sk[0]["code"] == "weak" and sk[0]["snippet"]
    r = dclient.post(f"/api/projects/p_test/candidates/{cid}/restore")
    assert r.status_code == 200, r.text
    clip = r.json()
    assert clip["analysis"]["origin"] == "rescued"
    assert [e["kind"] for e in events(dctx.db, clip["id"])] == ["created", "rescued"]
    assert dclient.get("/api/projects/p_test/skipped").json()["skipped"] == []
    assert dclient.post(f"/api/projects/p_test/candidates/{cid}/restore").status_code == 422
