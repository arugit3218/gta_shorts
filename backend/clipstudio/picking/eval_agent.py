"""Development only: run the Claude judge through the Anthropic API instead of Claude Desktop, so the
switch-off tests on the labelled test set can be repeated (spec task 3.7). Never used by the app.

    ANTHROPIC_API_KEY=... uv run --group eval python -m clipstudio.picking.eval_agent <video id> [--home DATA_DIR] [--max-turns 30]

It drives ``DirectorService.call`` in a manual tool-use loop with the same tool registry and
instructions the connector serves, then prints the measured tokens. Each run costs real money.
"""

from __future__ import annotations

import argparse
import json
import sys
import uuid

MODEL = "claude-opus-5-5"
MAX_TOKENS = 16000
EFFORT = "high"


def tools_for_api() -> list[dict]:
    from .tools import TOOLS

    return [{"name": t.name, "description": t.description, "input_schema": t.schema} for t in TOOLS]


def result_content(reply: dict) -> list[dict]:
    """A DirectorService reply as tool_result content: the text, then any frame grids as images."""
    out: list[dict] = [{"type": "text", "text": reply.get("text") or "(empty)"}]
    for img in reply.get("images") or []:
        out.append({"type": "image", "source": {"type": "base64", "media_type": img.get("mime", "image/jpeg"), "data": img["data"]}})
    return out


def run(ctx, video: str, *, max_turns: int = 30, worker=None, client=None) -> dict:
    from .director import DirectorService
    from .tools import INSTRUCTIONS

    if client is None:
        import anthropic  # dev dependency only

        client = anthropic.Anthropic()
    svc = DirectorService(ctx, worker)
    session = f"eval-{uuid.uuid4().hex[:10]}"
    messages: list[dict] = [{"role": "user", "content": f"Clip video {video}. Finish with save_verdicts(done=true)."}]
    usage = {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}
    stop = None
    for _ in range(max_turns):
        resp = client.beta.messages.create(
            model=MODEL,
            max_tokens=MAX_TOKENS,
            system=INSTRUCTIONS,
            tools=tools_for_api(),
            messages=messages,
            output_config={"effort": EFFORT},
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",  # a policy decline is retried on a fallback model inside the same call
        )
        for k in usage:
            usage[k] += getattr(resp.usage, k, 0) or 0
        stop = resp.stop_reason
        messages.append({"role": "assistant", "content": resp.content})
        if stop == "refusal":
            break
        if stop == "pause_turn":
            continue
        calls = [b for b in resp.content if b.type == "tool_use"]
        if not calls:
            break
        results = []
        for b in calls:
            reply = svc.call(b.name, dict(b.input or {}), session)
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": result_content(reply), **({"is_error": True} if reply.get("error") else {})})
        messages.append({"role": "user", "content": results})
    final = next((b.text for b in messages[-1]["content"] if getattr(b, "type", None) == "text"), "") if messages[-1]["role"] == "assistant" else ""
    logged = ctx.db.one("SELECT calls, est_tokens, rounds FROM director_sessions WHERE id = ?", (session,)) or {}
    return {"session": session, "stop_reason": stop, "final": final, "api_usage": usage, "logged": logged}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run the Claude judge on one waiting video through the API (dev only).")
    ap.add_argument("video")
    ap.add_argument("--home", default=None)
    ap.add_argument("--max-turns", type=int, default=30)
    a = ap.parse_args(argv)
    from pathlib import Path

    from ..config import Env
    from ..context import AppContext

    ctx = AppContext.create(Env(home=Path(a.home)) if a.home else None)
    print(json.dumps(run(ctx, a.video, max_turns=a.max_turns), indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
