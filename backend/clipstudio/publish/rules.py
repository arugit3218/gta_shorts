"""What may be posted, YouTube's text limits, and when each clip of a batch goes out."""

from __future__ import annotations

import re
import time
from datetime import datetime, timedelta
from pathlib import Path

from ..campaigns import posting
from ..campaigns import service as campaigns
from ..context import AppContext

TITLE_MAX = 100
DESCRIPTION_MAX_BYTES = 5000
TAGS_MAX = 500
MIN_LEAD = 5 * 60  # a scheduled time must be at least this far ahead when it is set
MAX_AHEAD = 180 * 86400
CATEGORIES = {"20": "Gaming", "24": "Entertainment", "22": "People & Blogs", "23": "Comedy", "17": "Sports", "10": "Music", "25": "News & Politics", "27": "Education", "28": "Science & Technology", "1": "Film & Animation"}


def text_problems(title: str, description: str) -> list[str]:
    out = []
    if not title.strip():
        out.append("Write a title.")
    elif len(title) > TITLE_MAX:
        out.append(f"The title is {len(title)} characters; YouTube allows {TITLE_MAX}.")
    if re.search(r"[<>]", title):
        out.append("YouTube doesn't allow < or > in the title.")
    n = len(description.encode("utf-8"))
    if n > DESCRIPTION_MAX_BYTES:
        out.append(f"The description is too long for YouTube ({n:,} of {DESCRIPTION_MAX_BYTES:,} bytes).")
    if re.search(r"[<>]", description):
        out.append("YouTube doesn't allow < or > in the description.")
    return out


def tags_for(hashtags: list[str]) -> list[str]:
    """Hashtags as YouTube tags, within its 500-character total."""
    out: list[str] = []
    total = 0
    for h in hashtags:
        t = re.sub(r"[<>,\"]", "", h.lstrip("#")).strip()
        cost = len(t) + (2 if " " in t else 0) + (1 if out else 0)
        if t and t.lower() not in (x.lower() for x in out) and total + cost <= TAGS_MAX:
            out.append(t)
            total += cost
    return out[:15]


def review(ctx: AppContext, clip: dict, project: dict) -> dict:
    """Whether a clip may go to YouTube now, why not, what the person still has to do by hand, and its text."""
    camp, brief = campaigns.campaign_brief(ctx, project)
    problems: list[str] = []
    warnings: list[str] = []
    manual: list[str] = []
    if brief and "shorts" not in posting.platforms_of(brief):
        problems.append("This campaign doesn't post to YouTube Shorts (change it in Requirements).")
    if clip["status"] != "approved":
        problems.append("Approve the clip first.")
    path = Path(clip["render_path"]) if clip.get("render_path") else None
    if clip["render_status"] == "stale":
        problems.append("It was edited after its last render. Re-render it first.")
    elif clip["render_status"] != "done" or not path or not path.exists():
        problems.append("Render the clip first.")
    if "shorts" in posting.posted_map(ctx.db, [clip["id"]]).get(clip["id"], {}):
        problems.append("Already posted on YouTube.")
    silent = ((clip.get("edit") or {}).get("montage") or {}).get("audio") == "silent"
    if (brief and brief.sound_rule.mode == "in_app") or silent:
        # the sound can only be picked inside the YouTube app: an upload can't add it
        problems.append("Its sound has to be added inside the YouTube app. Post this one by hand.")
    if not problems:
        report = campaigns.compliance(ctx, project, clip)
        for c in report["checks"]:
            line = f"{c['label']}: {c['detail']}" if c["detail"] else c["label"]
            if c["status"] == "fail":
                problems.append(line)
            elif c["status"] == "warn":
                warnings.append(line)
            elif c["status"] == "manual":
                manual.append(line)
    texts = campaigns.post_texts(brief, clip)
    post = texts.get("shorts") or campaigns.post_texts(None, clip)["shorts"]
    title = post["title"] or (clip.get("hook") or "")[:TITLE_MAX]
    return {
        "problems": problems, "warnings": warnings, "manual": manual,
        "title": re.sub(r"[<>]", "", title), "description": re.sub(r"[<>]", "", post["caption"]), "tags": tags_for(post["hashtags"]),
        "campaign": camp, "brief": brief,
    }


def _day(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d")


def plan_times(
    n: int, *, start: float, gap: float, window: tuple[int, int] | None, daily_cap: int, taken: list[float], now: float | None = None
) -> list[float]:
    """When each of ``n`` clips goes public: at least ``gap`` seconds apart (from each other and from the
    channel's other posts), inside the daily hours, at most ``daily_cap`` a day (its other posts count)."""
    now = now if now is not None else time.time()
    per_day: dict[str, int] = {}
    for t in taken:
        per_day[_day(t)] = per_day.get(_day(t), 0) + 1
    busy = sorted(taken)
    out: list[float] = []
    t = max(start, now)
    for _ in range(n):
        for _guard in range(20000):
            moved = _into_window(t, window)
            if per_day.get(_day(moved), 0) >= daily_cap:
                moved = _into_window(_next_midnight(moved), window)
            else:
                clash = next((b for b in busy if abs(b - moved) < gap - 0.5), None)
                if clash is not None:
                    moved = clash + gap
            if moved == t:
                break
            t = moved
        out.append(t)
        busy.append(t)
        per_day[_day(t)] = per_day.get(_day(t), 0) + 1
        t += gap
    return out


def _next_midnight(t: float) -> float:
    d = datetime.fromtimestamp(t)
    return (datetime(d.year, d.month, d.day) + timedelta(days=1)).timestamp()


def _into_window(t: float, window: tuple[int, int] | None) -> float:
    """The first moment at or after ``t`` inside the daily hours [from, to). ``from`` > ``to`` runs past midnight."""
    if not window or window[0] == window[1]:
        return t
    a, b = window
    d = datetime.fromtimestamp(t)
    h = d.hour + d.minute / 60 + d.second / 3600
    inside = a <= h < b if a < b else (h >= a or h < b)
    if inside:
        return t
    start = datetime(d.year, d.month, d.day) + timedelta(hours=a)
    if start.timestamp() < t:
        start += timedelta(days=1)
    return start.timestamp()
