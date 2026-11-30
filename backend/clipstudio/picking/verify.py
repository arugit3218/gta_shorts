"""Stage 7: Verify. Every clip meets the campaign's rules before it renders; say what was fixed and what
needs a person. Runs after the clip rows exist (the compliance check needs a clip row) and after edits."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from ..campaigns.posting import posted_ids
from ..campaigns.service import _duplicates, campaign_brief, compliance
from . import persist
from .learn import record_ctx
from .proposers import overlap_frac

GROUNDING_PAD = 5.0
BORROW_MIN = 0.6  # share of a hook's content words that must come from one outside sentence
DUPLICATE_IN_PROJECT = 0.5
# Checks that can only be settled at render or export, that depend on the campaign's own setup (not on
# which moment was picked), or that this stage checks itself. They never block a pick.
NON_BLOCKING = {
    "render", "format", "audio", "qa_sound", "qa_picture", "qa_flashing", "required_text", "disclosure", "manual", "sound_in_app",
    "sound", "logo", "logo_zone", "caption_logo", "end_text", "length", "duplicate", "burned", "song_section", "song_align",
}
# "one" is left out: "the third one", "the one thing" are rarely claims about a count.
NUMBER_WORDS = {
    "zero": 0, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
    "hundred": 100, "thousand": 1000, "million": 1_000_000, "billion": 1_000_000_000,
}


@dataclass
class VerifyResult:
    accepted: list[str] = field(default_factory=list)
    fixed: list[dict] = field(default_factory=list)
    needs_you: list[dict] = field(default_factory=list)
    rejected: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"accepted": self.accepted, "fixed": self.fixed, "needs_you": self.needs_you, "rejected": self.rejected}


def numbers_in(text: str) -> set[str]:
    """Numbers mentioned in text, as digit strings ("$1,250" → "1250", "three" → "3")."""
    out = set()
    low = (text or "").lower()
    for m in re.finditer(r"\d[\d,]*(?:\.\d+)?", low):
        out.add(m.group(0).replace(",", "").rstrip(".").split(".")[0])
    for w in re.findall(r"[a-z]+", low):
        if w in NUMBER_WORDS:
            out.add(str(NUMBER_WORDS[w]))
    return out


def ungrounded(title: str, hook: str, said: str) -> set[str]:
    have = numbers_in(said)
    return {n for n in numbers_in(f"{title} {hook}") if n not in have}


def borrowed_line(hook: str, sentences, t0: float, t1: float) -> int | None:
    """The sentence a hook quotes when that sentence is said outside the clip and nothing inside matches it.

    Catches a hook taken from the neighbouring moment of a compilation. Short or generic hooks (fewer than
    two content words) are never flagged."""
    from ..analysis.lexicon import content_tokens

    want = set(content_tokens(hook or ""))
    if len(want) < 2 or not sentences:
        return None
    best_in, best_out, out_k = 0.0, 0.0, None
    for k, x in enumerate(sentences):
        shared = want & set(content_tokens(x.text))
        score = len(shared) / len(want) if len(shared) >= 2 else 0.0
        mid = (x.start + x.end) / 2
        if t0 - 0.5 <= mid <= t1 + 0.5:
            best_in = max(best_in, score)
        elif score > best_out:
            best_out, out_k = score, k
    return out_k if best_out >= BORROW_MIN and best_in < best_out / 2 else None


def _said(words, t0: float, t1: float) -> str:
    return " ".join(w.w for w in words if w.e > t0 and w.s < t1)


def _label(clip: dict) -> str:
    return clip.get("candidate_id") or clip["id"]


def _remove_duplicate(ctx, project: dict, clip: dict, why: str) -> None:
    record_ctx(ctx, clip["id"], "deleted", before={"start": clip["start"], "end": clip["end"], "status": clip.get("status")}, after={"reason": why}, actor="system")
    ctx.db.execute("DELETE FROM clips WHERE id = ?", (clip["id"],))
    for path in (clip.get("render_path"), clip.get("thumb_path")):
        if path:
            Path(path).unlink(missing_ok=True)
    if clip.get("candidate_id"):
        persist.drop_clip(ctx.db, project["id"], clip["candidate_id"], clip["id"], why)


def verify(ctx, project: dict, clips: list[dict], *, transcript=None, dur_range: tuple[float, float] | None = None) -> VerifyResult:
    """Check clips (dict rows). Writes ``analysis.needs_you`` / ``analysis.fixed`` on each clip."""
    from ..jobs.pipeline import load_transcript

    res = VerifyResult()
    t = transcript or load_transcript(ctx, project["id"])
    words = t.words if t else []
    from ..analysis.segmentation import normalise_sentences

    sentences = normalise_sentences(t) if t else []
    camp, brief = campaign_brief(ctx, project)
    lo = brief.min_duration if brief and brief.min_duration else (dur_range[0] if dur_range else None)
    hi = brief.max_duration if brief and brief.max_duration else (dur_range[1] if dur_range else None)
    kept = sorted(clips, key=lambda c: (c.get("rank") or 0))
    posted = posted_ids(ctx.db)
    dropped: dict[str, str] = {}  # clip id → why
    for i, c in enumerate(kept):  # duplicates inside this project: keep the higher-ranked
        if c["id"] in dropped:
            continue
        for d in kept[i + 1 :]:
            if d["id"] in posted or d.get("status") == "approved":  # the user's own decision stands
                continue
            if d["id"] not in dropped and overlap_frac(c["start"], c["end"], d["start"], d["end"]) > DUPLICATE_IN_PROJECT:
                dropped[d["id"]] = f"overlaps {_label(c)}, which ranks higher"
                res.fixed.append({"id": _label(d), "what": f"dropped: {dropped[d['id']]}"})
    for c in kept:  # remove duplicates once every one is known, so a candidate can fall back to a surviving clip
        if c["id"] in dropped:
            _remove_duplicate(ctx, project, c, dropped[c["id"]])
    for c in kept:
        if c["id"] in dropped:
            continue
        problems: list[tuple[str, str | None]] = []
        fixes: list[str] = []
        d = c["end"] - c["start"]
        if hi and d > hi + 0.05:
            problems.append((f"{d:.0f}s is over the {hi:g}s maximum", "trim the start"))
        elif lo and d < lo * 0.8:
            problems.append((f"{d:.0f}s is under the {lo:g}s minimum", "an earlier start option"))
        try:
            report = compliance(ctx, project, c)
            for ch in report.get("checks", []):
                if ch["status"] == "fail" and ch["id"] not in NON_BLOCKING and not ch["id"].startswith("tags_"):
                    problems.append((f"{ch['label']}: {ch['detail']}", None))
        except Exception as e:  # a failing check must not lose the pick
            problems.append((f"campaign check failed to run ({e.__class__.__name__})", None))
        other, _ = _duplicates(ctx, project, c, camp["id"] if camp else None)
        if other:
            problems.append(("this footage was already used for " + ", ".join(other[:3]), "pick another moment"))
        bad = ungrounded(c.get("title") or "", c.get("hook") or "", _said(words, c["start"], c["end"] + GROUNDING_PAD))
        if bad:
            problems.append((f"the title or hook says {', '.join(sorted(bad))}, which isn't said in the clip", "retitle"))
        k = borrowed_line(c.get("hook") or "", sentences, c["start"], c["end"])
        if k is not None:
            problems.append((f"the hook quotes S{k} ({sentences[k].start // 60:.0f}:{sentences[k].start % 60:02.0f}), which is said outside the clip", "retitle"))
        cl = (c.get("analysis") or {}).get("claude") or {}
        if cl.get("code") == "needs_context" and not cl.get("extended"):
            problems.append(("Claude said the start needs earlier context, and it wasn't extended", "s1"))
        an = dict(c.get("analysis") or {})
        if problems:
            reason = "; ".join(p[0] for p in problems)
            suggest = next((p[1] for p in problems if p[1]), None)
            an["needs_you"] = {"reason": reason, "suggest": suggest}
            res.needs_you.append({"id": _label(c), "reason": reason, "suggest": suggest})
        else:
            an.pop("needs_you", None)
            res.accepted.append(_label(c))
        if fixes:
            an["fixed"] = fixes
        # re-read just before writing: a render may have stored its own results (qa, output_duration) since this
        # pass began, and writing the old copy back would erase them. Only this pass's keys are applied.
        row = ctx.db.one("SELECT analysis FROM clips WHERE id = ?", (c["id"],))
        fresh = dict((row or {}).get("analysis") or {})
        merged = dict(fresh)
        if "needs_you" in an:
            merged["needs_you"] = an["needs_you"]
        else:
            merged.pop("needs_you", None)
        if fixes:
            merged["fixed"] = fixes
        if row is not None and merged != fresh:
            ctx.db.update("clips", c["id"], {"analysis": merged})
    return res
