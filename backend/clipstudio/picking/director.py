"""Stage 5: the Claude judge. ``DirectorService.call(tool, args, session)`` is the whole surface: sessions,
leases, the card bundle, verdicts, feedback rounds and finalising. The connector forwards Claude's calls
here; the app stays the only writer. Every call is logged in ``tool_calls`` with token estimates.

A chat leases a video for ``lease_minutes`` (renewed on every call). Kept cards become clips at once
(status candidate, not rendered), so nothing is lost if the chat dies; renders start on ``done``, when
the lease runs out, or when the user releases it. Claude never sends times: it names cards, options,
S-numbers or peak ids.

A lease belongs to a chat, not to a connector: Claude Desktop runs one connector process for all its
chats, so they share a session id. Each lease therefore has its own key, given to the chat that opened
the video, and ``projects.lease_session`` holds ``<session>#<key>``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path

from ..db import new_id
from . import persist
from .boundaries import NeedsYou, _sent_end, _sent_start, options, resolve
from .cards import fence, peak_ids, render_cards, render_page, render_window, tag
from .feedback import FEEDBACK_CARDS, LOOSEN, aggregate_codes, apply_immediate, log_round, rest_of_job
from .funnel import boundary_context, load_inputs, pick_meta, propose_context, rank_context, run_funnel, save_pick_meta, used_ranges
from .proposers import merge_proposals, overlap_frac, propose
from .ranker import display_order, rank
from .structure import mmss
from .tokens import estimate_image, estimate_text
from .tools import BY_NAME, CODES, validate
from .types import Moment, Proposal

log = logging.getLogger(__name__)

MODE_MIN_SECONDS = 2700  # cards mode only for videos at least this long…
MODE_MAX_WPM = 80  # …that are gameplay or under this many words a minute (placeholders until the test set decides)
LEASE_SECONDS = 1800
CALL_RATE = 60  # calls a minute per session
SESSION_SOFT_TOKENS = 60_000
TITLE_MAX, HOOK_WORDS, WHY_WORDS = 70, 12, 20
OPEN_STATES = ("waiting", "judging", "partly_picked")
# Taking, renewing and ending a lease are serialised: tool calls, the app's buttons and the timer all do it.
_LEASE_LOCK = threading.RLock()
EDGE_OUT, EDGE_IN = 0.4, 0.15  # get_frames edges: how far outside and inside a clip's start and end
EDGE_ROWS = ("before start", "first frame", "last frame", "after end")


class DirectorError(Exception):
    pass


# ----------------------------------------------------------------------------- module helpers
def choose_mode(ctx, project: dict, inp=None) -> str:
    """"cards" for gameplay / sparse speech of 45 minutes or more, else "full"; the setting can force one."""
    forced = ctx.settings.get().director_mode
    if forced in ("cards", "full"):
        return forced
    extra = project.get("extra") or {}
    duration = float(project.get("duration") or (inp.duration if inp else 0) or 0)
    wpm = float(extra.get("wpm") or 0)
    gameplay = (extra.get("mode") or (inp.mode if inp else "")) == "gameplay"
    return "cards" if (gameplay or wpm < MODE_MAX_WPM) and duration >= MODE_MIN_SECONDS else "full"


def estimate_bundle_tokens(ctx, project: dict) -> int:
    """Rough tokens Claude reads for this video (an estimate; the call log has the measured numbers)."""
    s = ctx.settings.get()
    mode = project.get("pick_mode") or "cards"
    try:
        smap = json.loads((ctx.paths.project_dir(project["id"]) / "structure.json").read_text()).get("map", "")
    except Exception:
        smap = ""
    base = 2000 + 300 + 120 + estimate_text(smap) + 1500
    if mode == "full":
        words = len(((project.get("extra") or {}).get("index") or {}).get("lanes") or []) and None
        minutes = (project.get("duration") or 0) / 60
        return int(base + minutes * 150 * 1.4)
    return int(base + (s.cards_per_video + s.exploration_cards) * 200 + 1400)


def _enqueue_render(ctx, project_id: str, clip_id: str, worker=None) -> str:
    if worker is not None:
        return worker.enqueue(project_id, "render", {"clip_id": clip_id})
    active = ctx.db.one("SELECT id FROM jobs WHERE kind = 'render' AND status = 'queued' AND json_extract(payload, '$.clip_id') = ?", (clip_id,))
    if active:
        return active["id"]
    ctx.db.update("clips", clip_id, {"render_status": "queued"})
    jid = new_id()
    ctx.db.insert("jobs", {"id": jid, "project_id": project_id, "kind": "render", "payload": {"clip_id": clip_id}, "status": "queued", "created_at": time.time()})
    return jid


def finalize(ctx, project: dict, *, state: str = "picked", worker=None, session: str | None = None) -> dict:
    """Stage 7 on every clip Claude saved, then queue renders for the ones that pass; release the lease."""
    from .verify import verify

    rows = [r for r in ctx.db.query("SELECT * FROM clips WHERE project_id = ? ORDER BY rank", (project["id"],)) if (r["analysis"] or {}).get("origin") == "claude"]
    res = verify(ctx, project, rows) if rows else None
    jobs = []
    opts = (project.get("options") or {})
    auto = opts.get("auto_render", ctx.settings.get().auto_render)
    if auto:
        for r in ctx.db.query("SELECT * FROM clips WHERE project_id = ? ORDER BY rank", (project["id"],)):
            an = r["analysis"] or {}
            if an.get("origin") == "claude" and not an.get("needs_you") and r["render_status"] in ("pending", "stale", "failed"):
                jobs.append(_enqueue_render(ctx, project["id"], r["id"], worker))
    ctx.db.update("projects", project["id"], {"pick_state": state, "lease_session": None, "lease_until": None})
    if session:
        ctx.db.execute("UPDATE director_sessions SET ended_at = ?, outcome = ? WHERE id = ?", (time.time(), state, session.partition("#")[0]))
    out = res.as_dict() if res else {"accepted": [], "fixed": [], "needs_you": [], "rejected": []}
    return out | {"render": {"job": jobs[0] if jobs else None, "clips": len(jobs)}}


def _end_lease(ctx, project: dict, worker=None) -> None:
    """A chat stops holding a video. Clips it saved are checked and their renders queued (partly picked);
    a chat that decided nothing leaves the video waiting."""
    worked = ctx.db.one("SELECT 1 FROM judgments WHERE project_id = ? LIMIT 1", (project["id"],)) or ctx.db.one(
        "SELECT 1 FROM clips WHERE project_id = ? AND json_extract(analysis, '$.origin') = 'claude' LIMIT 1", (project["id"],))
    if worked:
        finalize(ctx, project, state="partly_picked", worker=worker, session=project.get("lease_session"))
    else:
        ctx.db.update("projects", project["id"], {"pick_state": "waiting", "lease_session": None, "lease_until": None})


def sweep_leases(ctx, worker=None) -> int:
    """End every lease that has run out."""
    with _LEASE_LOCK:
        rows = ctx.db.query("SELECT * FROM projects WHERE pick_state = 'judging' AND lease_until IS NOT NULL AND lease_until < ?", (time.time(),))
        ended = 0
        for p in rows:
            try:
                _end_lease(ctx, p, worker)
                ended += 1
            except Exception:  # one project's failure must not keep the others from being released
                log.exception("Could not end the lease on project %s", p.get("id"))
        return ended


def release(ctx, project: dict, worker=None) -> None:
    """The user takes a video back from a chat: the same as its lease running out."""
    with _LEASE_LOCK:
        p = ctx.db.one("SELECT * FROM projects WHERE id = ?", (project["id"],))
        if p is None:  # deleted in the meantime: nothing to release
            return
        if p.get("pick_state") == "judging":
            _end_lease(ctx, p, worker)
        else:
            ctx.db.update("projects", p["id"], {"lease_session": None, "lease_until": None})


def _secs(v) -> float:
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(x) for x in str(v).strip().split(":")]
    t = 0.0
    for x in parts:
        t = t * 60 + x
    return t


def _words(s: str) -> int:
    return len((s or "").split())


def _clip_words(s: str, n: int) -> str:
    w = (s or "").split()
    return " ".join(w[:n])


# ----------------------------------------------------------------------------- the service
class DirectorService:
    _rate: dict[str, deque] = {}
    _lock = threading.Lock()

    def __init__(self, ctx, worker=None):
        self.ctx = ctx
        self.worker = worker

    # ---- entry point --------------------------------------------------------------------
    def call(self, tool: str, args: dict | None, session: str | None) -> dict:
        args = dict(args or {})
        session = (session or "default")[:64]
        t0 = time.time()
        err = None
        reply: dict
        self._grant: tuple[str, str, bool] | None = None  # (video, key, newly made) from _lease
        try:
            self._rate_check(session)
            problems = validate(tool, args)
            if problems:
                raise DirectorError("Invalid arguments: " + "; ".join(problems[:6]))
            sweep_leases(self.ctx, self.worker)
            reply = getattr(self, "t_" + tool)(args, session)
        except DirectorError as e:
            err = str(e)
            reply = {"text": f"Error: {e}", "error": err}
        except Exception as e:  # never leak a traceback to the chat; the log has it
            log.exception("Director tool %s failed", tool)
            err = f"{e.__class__.__name__}: {e}"
            reply = {"text": f"Error: something went wrong in ClipStudio ({e.__class__.__name__}). The app log has details.", "error": err}
        if self._grant:  # told even when the call failed afterwards: the chat holds the lease either way
            vid, key, new = self._grant
            if new or tool == "open_video":
                note = f'KEY {key}: send key="{key}" on every later call for video {vid} (edit_clip too). Other chats can\'t use the video without it.'
                reply["text"] = f"{note}\n\n{reply['text']}" if tool == "open_video" else f"{reply['text']}\n\n{note}"
                reply.setdefault("data", {}).update(video=vid, key=key)
        out_tokens = estimate_text(reply.get("text", "")) + sum(estimate_image(i["w"], i["h"]) for i in reply.get("images", []))
        total = self._log(session, tool, args, reply, out_tokens, int((time.time() - t0) * 1000), err)
        reply["tokens"] = {"call": out_tokens, "session": total}
        if total > SESSION_SOFT_TOKENS and "error" not in reply:
            reply["text"] = reply.get("text", "") + "\n\n[This chat has read about {:,} tokens. Consider continuing in a new chat: the video's progress is saved.]".format(total)
        return reply

    def _rate_check(self, session: str) -> None:
        now = time.time()
        with self._lock:
            q = self._rate.setdefault(session, deque())
            while q and now - q[0] > 60:
                q.popleft()
            if len(q) >= CALL_RATE:
                raise DirectorError(f"Too many calls (limit {CALL_RATE} a minute). Wait a moment.")
            q.append(now)

    def _log(self, session: str, tool: str, args: dict, reply: dict, out_tokens: int, ms: int, err: str | None) -> int:
        db = self.ctx.db
        pid = args.get("video") or reply.get("data", {}).get("video")
        raw = json.dumps(args, sort_keys=True)
        db.insert("tool_calls", {"session_id": session, "project_id": pid, "tool": tool, "args_hash": hashlib.sha1(raw.encode()).hexdigest()[:12],
                                 "bytes_out": len(reply.get("text", "")) + sum(len(i["data"]) for i in reply.get("images", [])), "est_tokens_in": estimate_text(raw), "est_tokens_out": out_tokens, "ms": ms, "error": err, "at": time.time()})
        row = db.one("SELECT * FROM director_sessions WHERE id = ?", (session,))
        if row is None:
            db.insert("director_sessions", {"id": session, "project_id": pid, "started_at": time.time(), "calls": 1, "est_tokens": out_tokens + estimate_text(raw)})
            return out_tokens + estimate_text(raw)
        total = row["est_tokens"] + out_tokens + estimate_text(raw)
        db.execute("UPDATE director_sessions SET calls = calls + 1, est_tokens = ?, project_id = COALESCE(?, project_id) WHERE id = ?", (total, pid, session))
        return total

    # ---- leases -----------------------------------------------------------------------------
    def _project(self, vid: str) -> dict:
        p = self.ctx.db.one("SELECT * FROM projects WHERE id = ?", (vid,))
        if p is None:
            raise DirectorError(f"Unknown video {vid}. Use list_work to see the videos waiting for you.")
        return p

    def _lease(self, p: dict, session: str, key: str | None = None) -> dict:
        """Take or renew the video's lease. While it runs, only the chat that sends its key gets through."""
        with _LEASE_LOCK:
            p = self._project(p["id"])
            now = time.time()
            holder = p.get("lease_session")
            held = holder.rpartition("#")[2] if holder else None
            if holder and (p.get("lease_until") or 0) > now and key != held:
                until = time.strftime("%H:%M", time.localtime(p["lease_until"]))
                raise DirectorError(f"Held by another chat until {until}. If this chat opened it, send the key open_video gave you. Otherwise take another video with list_work, or ask the user to press Release in ClipStudio.")
            new = not key
            key = key or secrets.token_hex(3)
            upd = {"lease_session": f"{session}#{key}", "lease_until": now + self.ctx.settings.get().lease_minutes * 60}
            if p.get("pick_state") in ("waiting", "partly_picked"):
                upd["pick_state"] = "judging"
            self.ctx.db.update("projects", p["id"], upd)
            self._grant = (p["id"], key, new)
            return self._project(p["id"])

    def _by_hand(self, p: dict) -> bool:
        from ..campaigns.service import campaign_brief

        _, brief = campaign_brief(self.ctx, p)
        return brief is not None and (brief.type == "logo" or brief.by_hand())  # logo campaigns never need Claude

    def _held(self, vid: str, session: str, key: str | None = None) -> dict:
        p = self._project(vid)
        if self._by_hand(p):
            raise DirectorError("This video's campaign doesn't use Claude: its clips are made in ClipStudio. Use list_work.")
        if p.get("pick_state") not in OPEN_STATES:
            raise DirectorError(f"This video is {p.get('pick_state') or 'not set up for Claude'}; nothing to judge. Use list_work.")
        return self._lease(p, session, key)

    # ---- tools ------------------------------------------------------------------------------
    def t_list_work(self, args: dict, session: str) -> dict:
        now = time.time()
        rows, held = [], []
        for p in self.ctx.db.query("SELECT * FROM projects WHERE pick_state IN ('waiting','judging','partly_picked') ORDER BY created_at"):
            if self._by_hand(p):
                continue
            if p.get("lease_session") and (p.get("lease_until") or 0) > now:
                held.append(time.strftime("%H:%M", time.localtime(p["lease_until"])))
                continue
            camp = self.ctx.db.one("SELECT name FROM campaigns WHERE id = ?", (p["campaign_id"],)) if p.get("campaign_id") else None
            rows.append({"video": p["id"], "campaign": camp["name"] if camp else None, "name": p["name"], "minutes": round((p.get("duration") or 0) / 60, 1),
                         "mode": p.get("pick_mode") or choose_mode(self.ctx, p), "state": p["pick_state"], "est_tokens": estimate_bundle_tokens(self.ctx, p)})
        busy = f"\n{len(held)} more held by a chat (until {', '.join(held)}). If this chat holds one, carry on with its key." if held else ""
        if not rows:
            return {"text": "No videos are waiting for you. Add one in ClipStudio (with “Who picks clips” set to Claude Desktop) or with add_video." + busy, "data": {"videos": []}}
        lines = [f"{r['video']} | {tag(r['name'][:80])} | {r['campaign'] or 'no campaign'} | {r['minutes']} min | {r['mode']} | {r['state']} | ~{r['est_tokens']:,} tokens" for r in rows]
        return {"text": "WAITING VIDEOS (video | name | campaign | length | mode | state | est. tokens)\n" + "\n".join(lines) + busy, "data": {"videos": rows}}

    def t_open_video(self, args: dict, session: str) -> dict:
        ctx = self.ctx
        p = self._held(args["video"], session, args.get("key"))
        inp = load_inputs(ctx, p)
        mode = args.get("mode") or p.get("pick_mode") or choose_mode(ctx, p, inp)
        if mode != p.get("pick_mode"):
            ctx.db.update("projects", p["id"], {"pick_mode": mode})
        moments = persist.load_moments(ctx.db, p["id"])
        meta = pick_meta(p)
        if not moments:
            moments, cards = run_funnel(ctx, inp)
            meta = save_pick_meta(ctx, p["id"], {"cards": [m.id for m in cards], "round": 0})
        by_id = {m.id: m for m in moments}
        judged = {r["cid"]: r for r in ctx.db.query("SELECT * FROM judgments WHERE project_id = ? ORDER BY created_at", (p["id"],))}
        cards = [by_id[c] for c in meta.get("cards") or [] if c in by_id and c not in judged]
        cards += [m for m in moments if m.shown_round is not None and m.shown_round > 0 and m.id not in judged and m not in cards]
        if args.get("queries"):
            extra = self._more_cards(p, inp, {"queries": args["queries"]}, n=5, round=p.get("pick_round") or 0)
            cards += [m for m in extra if m not in cards]
            meta = save_pick_meta(ctx, p["id"], {"cards": list(dict.fromkeys([*(meta.get("cards") or []), *(m.id for m in extra)]))})
        for m in cards:
            if m.shown_round is None:
                m.shown_round = p.get("pick_round") or 0
                persist.update_moment(ctx.db, p["id"], m)
        st = inp.structure
        sessions = ctx.db.query("SELECT DISTINCT session_id FROM judgments WHERE project_id = ?", (p["id"],))
        parts = [f"VIDEO {p['id']} | {tag(p['name'][:100])} | {inp.duration / 60:.0f} min | mode {mode.upper()} | round {p.get('pick_round') or 0} of {ctx.settings.get().max_feedback_rounds} | want {inp.target} clips",
                 "BRIEF\n" + self._brief_text(inp), ]
        from .learn import memory_block

        mem = memory_block(ctx.db, p.get("channel"), p.get("campaign_id"))
        if mem:
            parts.append(mem)
        parts.append("MAP\n" + (st.map_text or "(no structure)"))
        used = used_ranges(ctx, p, keep_all=True)
        parts.append("USED (already clipped or exported; don't repeat): " + (", ".join(f"{mmss(a)}-{mmss(b)}" for a, b in used[:20]) or "none"))
        if judged:
            saved = ctx.db.query("SELECT id, candidate_id, title, start, \"end\" FROM clips WHERE project_id = ? AND json_extract(analysis, '$.origin') = 'claude' ORDER BY rank", (p["id"],))
            parts.append(f"ALREADY JUDGED ({len(judged)} cards, from {len(sessions)} chat(s)): " + ", ".join(f"{c} {r['verdict']}{'/' + r['code'] if r['code'] else ''}" for c, r in list(judged.items())[:40]))
            if saved:
                parts.append("SAVED CLIPS: " + "; ".join(f"{s['candidate_id'] or s['id']} {mmss(s['start'])}-{mmss(s['end'])} “{tag(s['title'] or '')}”" for s in saved))
        pages_n = 0
        if mode == "cards":
            shown = display_order(cards, p["id"], 0)
            parts.append(f"{len(shown)} CARDS (order shuffled; * marks the default option)\n" + render_cards(shown, st, inp.store, propose_context(ctx, inp).scorer))
            parts.append("Judge every card with save_verdicts. Ask want_more if fewer are worth keeping than wanted.")
        else:
            page, pages_n = render_page(st, 1, cards)
            parts.append(page)
            parts.append(f"FULL READ: {pages_n} page(s); get_window(page=n) for the rest. [C12> … <C12] marks candidate moments you can keep by card id; send picks for anything else.")
        return {"text": "\n\n".join(parts), "data": {"video": p["id"], "mode": mode, "cards": [m.id for m in cards], "pages": pages_n}}

    def _brief_text(self, inp) -> str:
        b = inp.brief
        lo, hi = inp.dur_range
        if b is None:
            return f"No campaign. Clips {lo:.0f}-{hi:.0f}s, vertical 9:16."
        bits = [f"{b.name} ({b.type})", f"length {b.min_duration or lo:g}-{b.max_duration or hi:g}s"]
        pay = [x for x in (f"${b.cpm:g} per 1k views" if b.cpm else "", f"min {b.min_views:,} views" if b.min_views else "", f"max ${b.max_payout:g}" if b.max_payout else "") if x]
        if pay:
            bits.append("pay: " + ", ".join(pay))
        bits.append("platforms: " + "+".join(b.platforms))
        if b.sound_rule.mode != "none":
            bits.append(f"sound: {b.sound_rule.mode}")
        if b.disclosure.text:
            bits.append(f"disclosure: {b.disclosure.text}")
        lines = [" | ".join(bits)]
        if b.banned_keywords:
            lines.append("banned: " + ", ".join(b.banned_keywords[:20]))
        if b.content_notes:
            lines.append("notes: " + " ".join(b.content_notes.split())[:500])
        for r in b.rules[:8]:
            lines.append("- " + " ".join(r.split())[:160])
        return "\n".join(lines)

    def t_get_window(self, args: dict, session: str) -> dict:
        p = self._held(args["video"], session, args.get("key"))
        inp = load_inputs(self.ctx, p)
        st = inp.structure
        n = len(st.sentences)
        if not n:
            return {"text": "This video has no speech.", "data": {"video": p["id"]}}
        if "page" in args:
            cards = [m for m in persist.load_moments(self.ctx.db, p["id"]) if m.shown_round is not None]
            text, total = render_page(st, int(args["page"]), cards)
            return {"text": text, "data": {"video": p["id"], "pages": total}}
        if "sentences" in args:
            a, b = sorted(int(x) for x in args["sentences"])
            b = min(b, a + 59)
        elif "card" in args:
            m = next((m for m in persist.load_moments(self.ctx.db, p["id"]) if m.id == args["card"]), None)
            if m is None:
                raise DirectorError(f"Unknown card {args['card']}")
            k = int(args.get("context", 3))
            a, b = (max(0, m.s0 - k), min(n - 1, max(m.s0, m.s1 - 1) + k)) if m.s0 >= 0 else (st.sentence_at(m.t0 - 10), st.sentence_at(m.t1 + 10))
        elif "t" in args:
            a, b = st.sentence_at(_secs(args["t"][0])), st.sentence_at(_secs(args["t"][1]))
        elif "segment" in args:
            seg = next((s for s in st.segments if s.id == args["segment"]), None)
            if seg is None or seg.s0 < 0:
                raise DirectorError(f"Unknown segment {args['segment']}")
            a, b = seg.s0, seg.s1 - 1
        else:
            raise DirectorError("Give one of page, sentences, card, t or segment.")
        a, b = max(0, a), min(n - 1, b)
        return {"text": render_window(st, a, b + 1, peak_ids(st)), "data": {"video": p["id"], "sentences": [a, b]}}

    def t_search(self, args: dict, session: str) -> dict:
        from ..analysis.lexicon import content_tokens
        from .proposers import bm25_windows

        p = self._held(args["video"], session, args.get("key"))
        if args.get("in") == "frames":
            if not self.ctx.settings.get().index_embeddings:
                return {"text": "Frame search isn't available: it needs the optional frame index (Settings → advanced). Search the transcript instead.", "data": {"video": p["id"], "hits": []}}
        inp = load_inputs(self.ctx, p)
        st = inp.structure
        toks = content_tokens(args["query"]) or args["query"].lower().split()
        hits = bm25_windows(st.sentences, toks, width=1)[:8]
        moments = persist.load_moments(self.ctx.db, p["id"])
        lines = []
        for score, k in hits:
            s = st.sentences[k]
            card = next((m.id for m in moments if m.t0 <= s.start <= m.t1), None)
            lines.append(tag(f"S{k} {mmss(s.start)} {s.text}") + (f"  (in {card})" if card else "  (no card)"))
        return {"text": fence(f'SEARCH "{args["query"]}"', "\n".join(lines) or "no matches"), "data": {"video": p["id"], "hits": [k for _, k in hits]}}

    def t_get_frames(self, args: dict, session: str) -> dict:
        from .frames import composite, source_for

        p = self._held(args["video"], session, args.get("key"))
        inp = load_inputs(self.ctx, p)
        moments = {m.id: m for m in persist.load_moments(self.ctx.db, p["id"])}
        peaks = {pid: (t, lab) for pid, t, lab in peak_ids(inp.structure)}
        cols, facts = [], []
        for cid in args.get("cards") or []:
            m = moments.get(cid)
            if m is None:
                facts.append(f"{cid}: unknown card")
                continue
            so = next((o for o in m.start_opts if o.id == m.meta.get("default_start", "s0")), None)
            eo = next((o for o in m.end_opts if o.id == m.meta.get("default_end", "e0")), None)
            a, b = (so.t if so else m.t0), (eo.t if eo else m.t1)
            pk = m.meta.get("peak_t") or (a + b) / 2
            clip = self.ctx.db.one("SELECT start, \"end\" FROM clips WHERE project_id = ? AND candidate_id = ? ORDER BY created_at DESC LIMIT 1", (p["id"], cid))
            if clip:  # what will render, not the card's defaults
                a, b = clip["start"], clip["end"]
            if args.get("edges"):
                cols.append({"label": cid, "times": [max(0.0, a - EDGE_OUT), a + EDGE_IN, b - EDGE_IN, b + EDGE_OUT], "rows": EDGE_ROWS})
            else:
                cols.append({"label": cid, "times": [a + 0.5, pk, b - 0.5]})
            facts.append(f"{cid} {mmss(a)}-{mmss(b)} {b - a:.0f}s | peak {mmss(pk)} | words {sum(1 for w in inp.transcript.words if a <= w.s < b)}")
        for pid in args.get("peaks") or []:
            if pid not in peaks:
                facts.append(f"{pid}: unknown peak")
                continue
            t, lab = peaks[pid]
            cols.append({"label": pid, "times": [max(0.0, t - 3), t, t + 3]})
            facts.append(f"{pid} {mmss(t)} {lab}")
        if not cols:
            raise DirectorError("Name up to 8 cards or peaks.")
        if not any(source_for(self.ctx, p, t) for col in cols for t in col["times"]):
            note = "No picture of this video is on disk, so there are no frames. Judge from the transcript (processing the video again in ClipStudio fetches a preview for link videos)."
            return {"text": note + "\n" + "\n".join(facts), "data": {"video": p["id"]}}
        images = []
        t_end = time.time() + 9.0
        for i in range(0, len(cols), 4):
            data, w, h = composite(cols[i : i + 4], self.ctx, p, deadline=max(1.0, t_end - time.time()))
            images.append({"data": base64.b64encode(data).decode(), "mime": "image/jpeg", "w": w, "h": h})
        rows = "before start, first frame, last frame, after end (before/after should show a different moment)" if args.get("edges") else "start, peak, end"
        return {"text": f"FRAMES (columns = candidates; rows = {rows})\n" + "\n".join(facts), "images": images, "data": {"video": p["id"]}}

    def t_get_shots(self, args: dict, session: str) -> dict:
        from .shots import PER_SHEET, load_or_detect, sheet, shot_lines, thumbnails

        p = self._held(args["video"], session, args.get("key"))
        shots = load_or_detect(self.ctx, p)
        if not shots:
            return {"text": "No picture of the whole video is on disk, so shots can't be found. Use cards, sentences or peaks.", "data": {"video": p["id"]}}
        thumbs = thumbnails(self.ctx, p)
        pages = (len(shots) + PER_SHEET - 1) // PER_SHEET
        page = min(max(1, int(args.get("page") or 1)), pages)
        inp = load_inputs(self.ctx, p)
        head = (f"SHOTS page {page} of {pages} ({len(shots)} shots; #number start length | sentences said). "
                "A moment is one or more consecutive shots (play, replay, crowd, reaction). Pick it whole with shots=[first, last].")
        images = []
        if thumbs is not None:
            data, w, h = sheet(shots, thumbs, page - 1)
            images.append({"data": base64.b64encode(data).decode(), "mime": "image/jpeg", "w": w, "h": h})
        return {"text": head + "\n" + fence("SHOTS", shot_lines(shots, inp.structure.sentences, page - 1)), "images": images, "data": {"video": p["id"], "pages": pages, "shots": len(shots)}}

    # ---- verdicts -----------------------------------------------------------------------------
    def t_save_verdicts(self, args: dict, session: str) -> dict:
        ctx = self.ctx
        p = self._held(args["video"], session, args.get("key"))
        inp = load_inputs(ctx, p)
        st = inp.structure
        bc = boundary_context(ctx, inp)
        moments = persist.load_moments(ctx.db, p["id"])
        by_id = {m.id: m for m in moments}
        meta = pick_meta(p)
        params = dict(meta.get("params") or {})
        b = inp.brief
        params["brief_range"] = [b.min_duration or inp.dur_range[0], b.max_duration or inp.dur_range[1]] if b else list(inp.dur_range)
        rnd = int(p.get("pick_round") or 0)
        accepted, fixed, needs, rejected = 0, [], [], []
        for v in args.get("verdicts") or []:
            m = by_id.get(v["card"])
            if m is None:
                rejected.append({"id": v["card"], "reason": "unknown card"})
                continue
            kind = v["v"]
            if kind == "drop" and not v.get("code"):
                rejected.append({"id": m.id, "reason": "drop needs a code"})
                continue
            if kind == "trim" and not (v.get("code") and (v.get("start") or v.get("end"))):
                rejected.append({"id": m.id, "reason": "trim needs a code and a start or end option"})
                continue
            if kind == "keep" and not (v.get("title") and v.get("hook") and v.get("why")):
                rejected.append({"id": m.id, "reason": "keep needs title, hook and why"})
                continue
            if kind == "retitle" and not (v.get("title") or v.get("hook")):
                rejected.append({"id": m.id, "reason": "retitle needs a title or hook"})
                continue
            for k, lim in (("hook", HOOK_WORDS), ("why", WHY_WORDS)):
                if v.get(k) and _words(v[k]) > lim:
                    v[k] = _clip_words(v[k], lim)
                    fixed.append({"id": m.id, "what": f"{k} cut to {lim} words"})
            ctx.db.insert("judgments", {"id": new_id(), "project_id": p["id"], "cid": m.id, "session_id": session, "round": rnd, "verdict": kind, "code": v.get("code"), "start_opt": v.get("start"), "end_opt": v.get("end"), "title": v.get("title"), "hook": v.get("hook"), "why": v.get("why"), "created_at": time.time()})
            notes = apply_immediate(m, v, moments, st, params)
            fixed += [n for n in notes if n["id"] != m.id or kind not in ("keep", "trim")]
            if kind in ("keep", "trim"):
                out = self._keep(p, inp, bc, m, v, session, rnd)
                if out.get("rejected"):
                    rejected.append(out["rejected"])
                elif out.get("needs_you"):
                    needs.append(out["needs_you"])
                else:
                    accepted += 1
                fixed += out.get("fixed", [])
            elif kind == "drop":
                gone = self._drop_clip(p, m, v.get("code"))
                if gone:
                    fixed.append({"id": m.id, "what": "its clip was removed"})
            elif kind == "retitle":
                clip = ctx.db.one("SELECT * FROM clips WHERE project_id = ? AND candidate_id = ?", (p["id"], m.id))
                if clip:
                    self._update_clip(clip, {k: v[k] for k in ("title", "hook") if v.get(k)})
                else:
                    m.meta["title"] = v.get("title")
                    m.meta["hook"] = v.get("hook")
            persist.update_moment(ctx.db, p["id"], m)
        far_tokens: list[str] = []
        for pk in args.get("picks") or []:
            out = self._pick(p, inp, bc, pk, session, rnd, moments)
            if out.get("rejected"):
                rejected.append(out["rejected"])
            elif out.get("needs_you"):
                needs.append(out["needs_you"])
            else:
                accepted += 1
            fixed += out.get("fixed", [])
            far_tokens += out.get("far_tokens", [])
        for m in moments:
            persist.update_moment(ctx.db, p["id"], m)
        codes = aggregate_codes(ctx.db, p["id"])
        params, adjustments = rest_of_job(codes, moments, ctx.db, p["id"], b, params)
        if far_tokens:  # a pick no card covered: look for moments like it elsewhere in the video
            params["queries"] = list(dict.fromkeys([*(params.get("queries") or []), *far_tokens]))[:12]
        far = bool(far_tokens) or bool(meta.get("far_pending"))  # remembered until a round has used it
        save_pick_meta(ctx, p["id"], {"params": params, "far_pending": far})
        kept = ctx.db.one("SELECT COUNT(*) AS n FROM clips WHERE project_id = ? AND json_extract(analysis, '$.origin') = 'claude'", (p["id"],))["n"]
        warnings = self._uncovered(p, inp)
        want = args.get("want_more") or {}
        max_rounds = ctx.settings.get().max_feedback_rounds
        reply: dict = {"accepted": accepted, "fixed": fixed, "needs_you": needs, "rejected": rejected, "round": rnd, "warnings": warnings}
        new_text = ""
        if not args.get("done"):
            judged = {r["cid"] for r in ctx.db.query("SELECT DISTINCT cid FROM judgments WHERE project_id = ?", (p["id"],))}
            judged -= {r["id"] for r in rejected}  # a refused verdict has to be sent again
            first = set(meta.get("cards") or [])  # what open_video shows: the first bundle and later rounds' cards
            to_judge = [m.id for m in moments if (m.id in first or (m.shown_round or 0) > 0) and m.id not in judged and not (m.meta.get("excluded") or m.meta.get("dropped") or m.meta.get("clip_id"))]
            if to_judge:
                reply["to_judge"] = to_judge
            # Asked for (want_more): a round now. Otherwise only once every shown card is judged and something is missing.
            short = kept < inp.target or far or bool(warnings)
            if rnd < max_rounds and (want or (short and not to_judge)):
                new = self._more_cards(p, inp, {**want, "queries": [*(want.get("queries") or []), *(params.get("queries") or [])]}, n=FEEDBACK_CARDS, round=rnd + 1, loosen=LOOSEN)
                ctx.db.update("projects", p["id"], {"pick_round": rnd + 1})
                save_pick_meta(ctx, p["id"], {"far_pending": False})
                ctx.db.execute("UPDATE director_sessions SET rounds = rounds + 1 WHERE id = ?", (session,))
                log_round(ctx.db, p["id"], rnd + 1, codes, adjustments, want, len(new))
                reply["round"] = rnd + 1
                if new:
                    new_text = f"{len(new)} NEW CARDS (round {rnd + 1} of {max_rounds}; order shuffled)\n" + render_cards(display_order(new, p["id"], rnd + 1), st, inp.store, propose_context(ctx, inp).scorer)
                else:
                    reply["warnings"].append("No new moments found. Send done=true to finish.")
            else:
                if want:
                    reply["warnings"].append(f"No more rounds ({max_rounds} at most). Judge what you have and send done=true.")
                if want or adjustments:  # every adjustment is logged, round or not
                    log_round(ctx.db, p["id"], rnd, codes, adjustments, want, 0)
            reply["kept"] = kept
            reply["want"] = inp.target
        else:
            if adjustments:
                log_round(ctx.db, p["id"], rnd, codes, adjustments, want, 0)
            with _LEASE_LOCK:
                fin = finalize(ctx, ctx.db.one("SELECT * FROM projects WHERE id = ?", (p["id"],)), worker=self.worker, session=session)
            reply["needs_you"] = fin["needs_you"]
            reply["fixed"] += fin["fixed"]
            reply["render"] = fin["render"]
            reply["kept"] = len(fin["accepted"]) + len(fin["needs_you"])
        text = json.dumps({k: v for k, v in reply.items()}, separators=(",", ":"))
        if new_text:
            text += "\n\n" + new_text
        if args.get("done"):
            text += f"\n\nDone: {reply['kept']} clip(s) saved, {len(reply['needs_you'])} need the user. Tell the user in two lines."
        return {"text": text, "data": reply | {"video": p["id"], "new_cards": new_text}}

    def _more_cards(self, p: dict, inp, want: dict, *, n: int, round: int, loosen: float = 1.0) -> list[Moment]:
        """A feedback round: propose again (looser, in the asked regions/kinds/queries), rank only unseen moments."""
        ctx = self.ctx
        regions = [(_secs(a), _secs(b)) for a, b in (want.get("regions") or [])] or None
        kinds = want.get("kinds") or None
        queries = [q for q in want.get("queries") or [] if q]
        pc = propose_context(ctx, inp, loosen=loosen, regions=regions, kinds=kinds)
        pc.queries = list(dict.fromkeys([*pc.queries, *queries]))
        if queries and kinds is None:
            pc.kinds = None
        new = merge_proposals(propose(pc), inp.duration, inp.dur_range, inp.structure, inp.store)
        persist.save_moments(ctx.db, p["id"], new, round=round)
        moments = persist.load_moments(ctx.db, p["id"])
        params = dict(pick_meta(ctx.db.one("SELECT * FROM projects WHERE id = ?", (p["id"],))).get("params") or {})
        inp.params = params
        unseen = [m for m in moments if m.shown_round is None and not m.meta.get("excluded") and not m.meta.get("dropped") and not m.meta.get("clip_id")]
        if regions:
            unseen = [m for m in unseen if any(m.t0 < b and m.t1 > a for a, b in regions)] or unseen
        rc = rank_context(ctx, inp, pc)
        cards = rank(unseen, rc, n_cards=n, round=round, n_explore=0)
        bc = boundary_context(ctx, inp)
        for m in cards:
            m.start_opts, m.end_opts = options(m, bc)
            m.shown_round = round
            persist.update_moment(ctx.db, p["id"], m)
        return cards

    def _uncovered(self, p: dict, inp) -> list[str]:
        shown = [m for m in persist.load_moments(self.ctx.db, p["id"]) if m.shown_round is not None]
        out = []
        for seg in inp.structure.segments:
            if len(seg.peaks) >= 2 and not any(m.t0 < seg.t1 and m.t1 > seg.t0 for m in shown):
                out.append(f"no card covers {seg.id} {mmss(seg.t0)}-{mmss(seg.t1)} ({len(seg.peaks)} strong peaks)")
        return out

    def _keep(self, p: dict, inp, bc, m: Moment, v: dict, session: str, rnd: int) -> dict:
        if not m.start_opts or not m.end_opts:
            m.start_opts, m.end_opts = options(m, bc)
        s_id = v.get("start") or m.meta.get("default_start", "s0")
        e_id = v.get("end") or m.meta.get("default_end", "e0")
        if not any(o.id == s_id for o in m.start_opts) or not any(o.id == e_id for o in m.end_opts):
            return {"rejected": {"id": m.id, "reason": f"unknown option {s_id if not any(o.id == s_id for o in m.start_opts) else e_id}"}}
        r = resolve(m, s_id, e_id, bc)
        so = next(o for o in m.start_opts if o.id == s_id)
        eo = next(o for o in m.end_opts if o.id == e_id)
        fixed = []
        ny = None
        if isinstance(r, NeedsYou):
            t0, t1 = so.t, eo.t
            ny = {"id": m.id, "reason": r.reason, "suggest": r.suggest}
        else:
            t0, t1 = r
            if abs(t0 - so.t) > 0.05:
                fixed.append({"id": m.id, "what": f"start moved later to fit {bc.dur_range[1]:.0f}s"})
        code = v.get("code")
        extended = code == "needs_context" and so.t < next((o.t for o in m.start_opts if o.id == "s0"), so.t) - 0.05
        analysis = {"picker": "claude", "found_by": m.found_by, "families": m.families,
                    "claude": {"why": v.get("why") or "", "code": code, "session": session, "round": rnd, "verdict": v["v"], "start": s_id, "end": e_id, "extended": extended},
                    **({"cold_open": True} if so.cold_open else {}), **({"needs_you": {"reason": ny["reason"], "suggest": ny["suggest"]}} if ny else {})}
        title = v.get("title") or m.meta.get("title")
        hook = v.get("hook") or m.meta.get("hook")
        self._upsert(p, inp, m.id, f"card:{m.id}", t0, t1, title, hook, analysis, session)
        return {"fixed": fixed, "needs_you": ny}

    def _upsert(self, p: dict, inp, cid: str, ref: str, t0: float, t1: float, title: str | None, hook: str | None, analysis: dict, session: str) -> str:
        """Create the clip, or update the one this pick already made (idempotent by ``pick_id``)."""
        from ..jobs.pipeline import create_clips

        pick_id = hashlib.sha1(f"{p['id']}|{ref}".encode()).hexdigest()[:16]
        clip = self.ctx.db.one("SELECT * FROM clips WHERE project_id = ? AND pick_id = ?", (p["id"], pick_id))
        if clip:
            upd = {"title": title, "hook": hook, "start": round(t0, 3), "end": round(t1, 3)}
            self._update_clip(clip, {k: v for k, v in upd.items() if v is not None}, analysis=analysis)
            return clip["id"]
        ids = create_clips(self.ctx, self.ctx.db.one("SELECT * FROM projects WHERE id = ?", (p["id"],)), [{"start": t0, "end": t1, "snap": False, "title": title, "hook": hook, "candidate_id": cid, "pick_id": pick_id, "analysis": analysis}], origin="claude", transcript=inp.transcript)
        persist.link_clip(self.ctx.db, p["id"], cid, ids[0])
        return ids[0]

    def _drop_clip(self, p: dict, m: Moment, code: str | None) -> bool:
        """A dropped card's clip goes too, unless the user posted or approved it."""
        from ..campaigns.posting import posted_ids
        from .learn import record_ctx

        clip = self.ctx.db.one("SELECT * FROM clips WHERE project_id = ? AND candidate_id = ? AND json_extract(analysis, '$.origin') = 'claude'", (p["id"], m.id))
        if clip is None or clip["status"] == "approved" or clip["id"] in posted_ids(self.ctx.db):
            return False
        record_ctx(self.ctx, clip["id"], "deleted", before={"start": clip["start"], "end": clip["end"]}, after={"reason": f"Claude dropped {m.id} ({code})"}, actor="claude")
        self.ctx.db.execute("DELETE FROM clips WHERE id = ?", (clip["id"],))
        for path in (clip.get("render_path"), clip.get("thumb_path")):
            if path:
                Path(path).unlink(missing_ok=True)
        persist.drop_clip(self.ctx.db, p["id"], m.id, clip["id"], f"dropped ({code})")
        m.meta.pop("clip_id", None)
        return True

    def _update_clip(self, clip: dict, upd: dict, analysis: dict | None = None) -> None:
        from .learn import record_ctx

        changes = {k: v for k, v in upd.items() if v is not None and clip.get(k) != v}
        if analysis is not None:
            changes["analysis"] = (clip.get("analysis") or {}) | analysis
        if not changes:
            return
        from ..jobs.pipeline import keep_caption_span, render_signature

        if "start" in changes or "end" in changes:
            record_ctx(self.ctx, clip["id"], "trimmed", before={"start": clip["start"], "end": clip["end"]}, after={"start": changes.get("start", clip["start"]), "end": changes.get("end", clip["end"])}, actor="claude")
            edit = keep_caption_span(clip.get("edit") or {}, clip["start"], clip["end"])
            if edit != (clip.get("edit") or {}):
                changes["edit"] = edit
        if clip["render_status"] in ("done", "failed"):
            project = self.ctx.db.one("SELECT * FROM projects WHERE id = ?", (clip["project_id"],))
            # a trim, or a title burned into the video that now reads differently
            if render_signature(self.ctx, project, clip | changes) != render_signature(self.ctx, project, clip):
                changes["render_status"] = "stale"
        t = {k: changes[k] for k in ("title", "hook") if k in changes}
        if t:
            record_ctx(self.ctx, clip["id"], "retitled", before={k: clip.get(k) for k in t}, after=t, actor="claude")
        self.ctx.db.update("clips", clip["id"], changes)

    def _pick(self, p: dict, inp, bc, pk: dict, session: str, rnd: int, moments: list[Moment]) -> dict:
        """Claude's own moment: a sentence range, a peak, or (last resort) seconds."""
        st = inp.structure
        n = len(st.sentences)
        fixed = []
        if "s0" in pk and "s1" in pk:
            a, b = int(pk["s0"]), int(pk["s1"])
            if not (0 <= a < b <= n):
                return {"rejected": {"id": f"S{a}-S{b}", "reason": f"sentence range outside the video (S0-S{n - 1})"}}
            ref = f"s:{a}:{b}"
            t0, t1 = _sent_start(bc, a), _sent_end(bc, b - 1)
            label = f"S{a}-S{b - 1}"
        elif "shots" in pk:
            from .shots import load_or_detect

            shots = load_or_detect(self.ctx, p) or []
            a, b = sorted(int(x) for x in pk["shots"])
            if not shots or b >= len(shots):
                return {"rejected": {"id": f"#{a}-#{b}", "reason": f"shot range outside the video (#0-#{len(shots) - 1})" if shots else "this video has no shot list"}}
            t0, t1 = shots[a].t0, shots[b].t1
            ref, label = f"sh:{a}:{b}", f"#{a}-#{b}"
        elif "peak" in pk:
            peaks = {pid: t for pid, t, _ in peak_ids(st)}
            if pk["peak"] not in peaks:
                return {"rejected": {"id": pk["peak"], "reason": "unknown peak"}}
            tp = peaks[pk["peak"]]
            mid = sum(inp.dur_range) / 2
            t0, t1 = max(0.0, tp - 0.55 * mid), min(inp.duration, tp + 0.45 * mid)
            ref, label = f"p:{pk['peak']}", pk["peak"]
        elif "t0" in pk and "t1" in pk:
            from ..analysis.highlights import snap_to_words

            if not (0 <= pk["t0"] < pk["t1"] <= inp.duration + 0.5):
                return {"rejected": {"id": f"{pk.get('t0')}-{pk.get('t1')}", "reason": "range outside the video"}}
            t0, t1 = snap_to_words(inp.transcript.words, float(pk["t0"]), float(pk["t1"]), inp.duration)
            ref, label = f"t:{t0:.1f}:{t1:.1f}", f"{mmss(t0)}-{mmss(t1)}"
            fixed.append({"id": label, "what": "times snapped to word boundaries (send S-numbers or peak ids next time)"})
        else:
            return {"rejected": {"id": "pick", "reason": "a pick needs s0+s1, shots, peak, or t0+t1"}}
        s0, s1 = st.sentence_range(t0, t1)
        prop = Proposal(t0, t1, "claude", "text" if s0 >= 0 else "audio", 1.0, f"Claude pick {label}", meta={"pick": ref})
        twin = next((m for m in moments if overlap_frac(m.t0, m.t1, t0, t1) >= 0.5), None)
        far = twin is None
        m = merge_proposals([prop], inp.duration, inp.dur_range, st, inp.store)[0]
        m = persist.save_moments(self.ctx.db, p["id"], [m], round=rnd)[0]
        if "peak" in ref:
            m.start_opts, m.end_opts = options(m, bc)
            r = resolve(m, "s0", "e0", bc)
            if not isinstance(r, NeedsYou):
                t0, t1 = r
        lo, hi = inp.dur_range
        ny = None
        if t1 - t0 > hi + 0.05 or t1 - t0 < 0.8 * lo:
            ny = {"id": m.id, "reason": f"{t1 - t0:.0f}s is outside {lo:.0f}-{hi:.0f}s", "suggest": "trim by hand"}
        analysis = {"picker": "claude", "found_by": ["claude"], "claude": {"why": pk.get("why") or "", "code": None, "session": session, "round": rnd, "verdict": "pick", "ref": ref}, **({"shots": [int(x) for x in sorted(pk["shots"])]} if "shots" in pk else {}), **({"needs_you": {"reason": ny["reason"], "suggest": ny["suggest"]}} if ny else {})}
        self._upsert(p, inp, m.id, ref, t0, t1, pk.get("title"), pk.get("hook"), analysis, session)
        far_tokens = []
        if far:
            from ..analysis.lexicon import content_tokens
            from collections import Counter

            far_tokens = [w for w, _ in Counter(content_tokens(" ".join(s.text for s in st.sentences[max(0, s0) : max(0, s1)]))).most_common(3)]
        return {"fixed": fixed, "needs_you": ny, "far_tokens": far_tokens}

    # ---- after picking ---------------------------------------------------------------------------
    def t_edit_clip(self, args: dict, session: str) -> dict:
        from .verify import verify

        ctx = self.ctx
        ref, vid = args["clip"], args.get("video")
        if re.fullmatch(r"C\d+", ref):  # card ids are numbered per video
            if not vid:
                raise DirectorError("Card ids repeat across videos: send video= with a card id, or use the clip id.")
            clip = ctx.db.one("SELECT * FROM clips WHERE project_id = ? AND candidate_id = ? ORDER BY created_at DESC LIMIT 1", (vid, ref))
        else:
            clip = ctx.db.one("SELECT * FROM clips WHERE id = ?", (ref,))
        if clip is None or (vid and clip["project_id"] != vid):
            raise DirectorError(f"Unknown clip {ref}" + (f" in video {vid}" if vid else ""))
        p = self._project(clip["project_id"])
        if p.get("pick_state") in OPEN_STATES:
            p = self._lease(p, session, args.get("key"))
        inp = load_inputs(ctx, p)
        bc = boundary_context(ctx, inp)
        st = inp.structure
        ch = args["change"]
        upd: dict = {}
        m = next((x for x in persist.load_moments(ctx.db, p["id"]) if x.id == clip.get("candidate_id")), None)
        for edge in ("start", "end"):
            val = ch.get(edge)
            if not val:
                continue
            if re.fullmatch(r"[se]\d", val):
                opts = (m.start_opts if edge == "start" else m.end_opts) if m else []
                o = next((o for o in opts if o.id == val), None)
                if o is None:
                    raise DirectorError(f"Unknown option {val} for this clip")
                upd[edge] = o.t
            elif re.fullmatch(r"#\d{1,3}", val):
                from .shots import load_or_detect

                shots = load_or_detect(ctx, p) or []
                k = int(val[1:])
                if k >= len(shots):
                    raise DirectorError(f"Unknown shot {val}" + (f" (#0-#{len(shots) - 1})" if shots else ": this video has no shot list"))
                upd[edge] = shots[k].t0 if edge == "start" else shots[k].t1
            elif re.fullmatch(r"[+-]\d{1,2}", val):
                k = st.sentence_at(clip[edge] + (0.2 if edge == "start" else -0.2)) + int(val)
                k = max(0, min(len(st.sentences) - 1, k))
                upd[edge] = _sent_start(bc, k) if edge == "start" else _sent_end(bc, k)
            else:
                raise DirectorError('start/end must be an option id (s1, e0), a sentence shift like "-2", or a shot like "#12"')
        for k in ("title", "hook"):
            if ch.get(k):
                upd[k] = ch[k] if k == "title" else _clip_words(ch[k], HOOK_WORDS)
        s, e = upd.get("start", clip["start"]), upd.get("end", clip["end"])
        if e - s < 3 or e - s > 180:
            raise DirectorError(f"That makes the clip {e - s:.0f}s long; clips must be 3 s to 3 min.")
        an = dict(clip.get("analysis") or {})
        if "start" in upd and (an.get("claude") or {}).get("code") == "needs_context" and upd["start"] < clip["start"]:
            an["claude"] = an["claude"] | {"extended": True}
        self._update_clip(clip, upd, analysis=an)
        clip = ctx.db.one("SELECT * FROM clips WHERE id = ?", (clip["id"],))
        res = verify(ctx, p, [clip], transcript=inp.transcript)
        job = None
        if not res.needs_you and (clip["render_status"] in ("stale", "failed", "pending") and (p.get("pick_state") not in OPEN_STATES)):
            job = _enqueue_render(ctx, p["id"], clip["id"], self.worker)
        return {"text": json.dumps({"clip": clip["id"], "start": mmss(clip["start"]), "end": mmss(clip["end"]), "title": clip["title"], "verify": res.as_dict(), "render_job": job}), "data": {"video": p["id"]}}

    def t_get_status(self, args: dict, session: str) -> dict:
        ctx = self.ctx
        if args.get("job"):
            j = ctx.db.one("SELECT * FROM jobs WHERE id = ?", (args["job"],))
            if j is None:
                raise DirectorError("Unknown job")
            return {"text": f"job {j['id']} {j['kind']} {j['status']} {j['progress'] * 100:.0f}% {j.get('message') or ''}".strip(), "data": {"job": j["id"]}}
        if not args.get("video"):
            raise DirectorError("Give a video or a job.")
        p = self._project(args["video"])
        lines = [f"{p['id']} {tag(p['name'][:80])}: status {p['status']}, picking {p.get('pick_state') or 'none'}"]
        job = ctx.db.one("SELECT * FROM jobs WHERE project_id = ? AND kind = 'process' ORDER BY created_at DESC LIMIT 1", (p["id"],))
        if job and job["status"] in ("queued", "running"):
            lines.append(f"processing: {job['progress'] * 100:.0f}% ({job.get('stage') or ''})")
        for c in ctx.db.query("SELECT * FROM clips WHERE project_id = ? ORDER BY rank", (p["id"],)):
            an = c["analysis"] or {}
            qa = an.get("qa") or {}
            issues = [f"{k}: {v.get('detail', v) if isinstance(v, dict) else v}" for k, v in qa.items() if isinstance(v, dict) and v.get("status") in ("warn", "fail")]
            ny = an.get("needs_you")
            lines.append(f"- {c.get('candidate_id') or c['id']} {mmss(c['start'])}-{mmss(c['end'])} “{tag(c['title'] or '')}” render {c['render_status']}" + (f" | needs you: {ny['reason']}" if ny else "") + (f" | QA: {'; '.join(issues)}" if issues else ""))
        return {"text": "\n".join(lines), "data": {"video": p["id"]}}

    def t_add_video(self, args: dict, session: str) -> dict:
        ctx = self.ctx
        camp = ctx.db.one("SELECT id, name FROM campaigns WHERE id = ? OR name = ?", (args["campaign"], args["campaign"]))
        if camp is None:
            raise DirectorError("Unknown campaign. Use the campaign's id or exact name.")
        if self.worker is None:
            raise DirectorError("The app's job queue isn't available.")
        if args.get("url"):
            from ..api.projects import _create_url

            pub = _create_url(ctx, self.worker, args["url"], None, {}, camp["id"], True)
        elif args.get("path"):
            from ..api.projects import _create
            from ..api.sources import validate_local_video
            from ..media import ffmpeg as ff

            src = validate_local_video(args["path"])
            info = ff.probe(src)
            pub = _create(ctx, name=src.stem[:200], source_type="path", source_path=str(src), source_owned=0, duration=info.duration, width=info.width, height=info.height, fps=info.fps, options={}, campaign_id=camp["id"])
            self.worker.enqueue(pub["id"], "process")
        else:
            raise DirectorError("Give a url or a path.")
        job = ctx.db.one("SELECT id FROM jobs WHERE project_id = ? ORDER BY created_at DESC LIMIT 1", (pub["id"],))
        later = "Its clips are made in ClipStudio; there's nothing to judge." if self._by_hand(self._project(pub["id"])) else "It shows in list_work when its cards are ready."
        return {"text": f"Added to {camp['name']}: video {pub['id']}, job {job['id'] if job else '?'}. {later}", "data": {"video": pub["id"], "job": job["id"] if job else None}}
