"""Picking funnel endpoints.

UI routes (no token, local-only like the rest of the app): pick state, candidates, "Use rules instead",
release a chat's lease, rebuild the index, Claude-skipped list and restore.
Connector routes (``/api/director/*``): need the ``X-ClipStudio-Token`` header (see ``connector_router``).
"""

from __future__ import annotations

import time

from fastapi import APIRouter, Depends

from ..context import AppContext
from ..errors import InvalidInput
from ..jobs.worker import Worker
from ..picking import persist
from ..picking.funnel import local_pick, pick_meta, save_pick_meta
from .deps import ctx, get_project, worker

router = APIRouter(prefix="/api", tags=["picking"])


def pick_public(c: AppContext, p: dict) -> dict:
    """Read-only: leases that ran out are ended by the worker's timer and by Claude's calls."""
    from ..picking.director import estimate_bundle_tokens

    p = get_project(c, p["id"])
    rows = c.db.query("SELECT shown_round, clip_id FROM candidates WHERE project_id = ? AND kind != 'tombstone'", (p["id"],))
    judged = c.db.one("SELECT COUNT(DISTINCT cid) AS n FROM judgments WHERE project_id = ?", (p["id"],)) or {}
    meta = pick_meta(p)
    return {
        "state": p.get("pick_state") or "none",
        "mode": p.get("pick_mode"),
        "round": p.get("pick_round") or 0,
        "lease_until": p.get("lease_until") if (p.get("lease_until") or 0) > time.time() else None,
        "candidates": len(rows),
        "cards": len(meta.get("cards") or []),
        "shown": sum(1 for r in rows if r["shown_round"] is not None),
        "judged": judged.get("n") or 0,
        "clips": sum(1 for r in rows if r["clip_id"]),
        "est_tokens": estimate_bundle_tokens(c, p),
        "prompt": f"Clip the next waiting video in {p['campaign_id'] and _campaign_name(c, p['campaign_id']) or 'ClipStudio'}",
    }


def _campaign_name(c: AppContext, cid: str) -> str:
    r = c.db.one("SELECT name FROM campaigns WHERE id = ?", (cid,))
    return r["name"] if r else "ClipStudio"


@router.get("/projects/{project_id}/pick")
def get_pick(project_id: str, c: AppContext = Depends(ctx)):
    return pick_public(c, get_project(c, project_id))


@router.get("/projects/{project_id}/candidates")
def list_candidates(project_id: str, c: AppContext = Depends(ctx)):
    get_project(c, project_id)
    verdicts: dict[str, dict] = {}
    for j in c.db.query("SELECT * FROM judgments WHERE project_id = ? ORDER BY created_at", (project_id,)):
        verdicts[j["cid"]] = {k: j[k] for k in ("verdict", "code", "title", "hook", "why", "round", "start_opt", "end_opt")}
    out = []
    for m in persist.load_moments(c.db, project_id):
        out.append({
            "id": m.id, "t0": m.t0, "t1": m.t1, "s0": m.s0, "s1": m.s1, "kind": m.kind, "found_by": m.found_by, "families": m.families,
            "features": {k: v for k, v in m.features.items() if not k.startswith("_")}, "score": m.score, "rank": m.rank or None,
            "shown_round": m.shown_round, "exploration": m.exploration, "excluded": m.meta.get("excluded"), "reasons": m.meta.get("reasons", []),
            "start_opts": [o.as_dict() for o in m.start_opts], "end_opts": [o.as_dict() for o in m.end_opts],
            "clip_id": m.meta.get("clip_id"), "verdict": verdicts.get(m.id),
        })
    out.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, r["t0"]))
    return {"candidates": out}


@router.post("/projects/{project_id}/pick/local")
def use_rules_instead(project_id: str, c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    """The local judge picks from the candidates (stages 4, 6, 7) and makes the clips; no Claude involved."""
    p = get_project(c, project_id)
    if (p.get("pick_state") or "none") == "indexing":
        raise InvalidInput("This video is still being analysed. Try again when it's done.")
    from ..picking.director import release

    if p.get("pick_state") == "judging":  # clips the chat already saved are checked and rendered first
        release(c, p, w)
        p = get_project(c, project_id)
    return local_pick(c, p, enqueue=w.enqueue) | {"pick": pick_public(c, p)}


@router.post("/projects/{project_id}/pick/release")
def release_lease(project_id: str, c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    """Free a video a Claude chat is holding, so another chat (or the local judge) can take it."""
    from ..picking.director import release

    p = get_project(c, project_id)
    release(c, p, w)
    return pick_public(c, p)


@router.post("/projects/{project_id}/pick/reindex")
def reindex(project_id: str, c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    """Rebuild the signal index and the candidates (a process job; clips you made or approved are kept)."""
    p = get_project(c, project_id)
    fp = p.get("fingerprint")
    if fp:
        for name in (f"signals_{fp}.npz", f"signals_{fp}.json"):
            (c.paths.cache / name).unlink(missing_ok=True)
    (c.paths.project_dir(project_id) / "structure.json").unlink(missing_ok=True)
    save_pick_meta(c, project_id, {"shadow_sig": None})  # rules mode: record the candidates again
    job = w.enqueue(project_id, "process", {"keep_clips": True})
    return {"job_id": job}


# ---------------------------------------------------------------------------------- connector routes
import hmac  # noqa: E402
import json as _json  # noqa: E402
import os  # noqa: E402
import secrets  # noqa: E402
import shutil  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from fastapi import HTTPException, Request  # noqa: E402

TOKEN_FILE = "connector.token"


def ensure_token(home: Path) -> str:
    """The connector's token in the app's data folder (mode 600), created once."""
    p = Path(home) / TOKEN_FILE
    if p.exists() and p.read_text().strip():
        os.chmod(p, 0o600)
        return p.read_text().strip()
    tok = secrets.token_urlsafe(32)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(tok)
    return tok


def require_token(request: Request) -> None:
    if request.headers.get("origin"):  # browsers send Origin: these routes are never for web pages (no CORS)
        raise HTTPException(status_code=403, detail="Not available to web pages")
    want = ensure_token(request.app.state.ctx.paths.home)
    got = request.headers.get("x-clipstudio-token") or ""
    if not hmac.compare_digest(got, want):
        raise HTTPException(status_code=401, detail="Missing or wrong X-ClipStudio-Token")


connector_router = APIRouter(prefix="/api/director", tags=["director"], dependencies=[Depends(require_token)])


@connector_router.get("/tools")
def director_tools():
    from ..picking.tools import registry

    return registry()


@connector_router.post("/{tool}")
async def director_call(tool: str, request: Request, c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    from fastapi.concurrency import run_in_threadpool

    from ..picking.director import DirectorService
    from ..picking.tools import BY_NAME

    if tool not in BY_NAME:
        raise HTTPException(status_code=404, detail=f"Unknown tool {tool}")
    try:
        args = await request.json() if (await request.body()) else {}
    except Exception:
        args = None
    if not isinstance(args, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object of tool arguments")
    session = request.headers.get("x-session") or "default"
    return await run_in_threadpool(DirectorService(c, w).call, tool, args, session)


@router.get("/director/usage")
def director_usage(c: AppContext = Depends(ctx), limit: int = 20):
    """Measured (estimated) tokens and calls per Claude session, newest first, with averages."""
    rows = c.db.query("SELECT * FROM director_sessions ORDER BY started_at DESC LIMIT ?", (max(1, min(200, limit)),))
    out = [{k: r[k] for k in ("id", "project_id", "started_at", "ended_at", "mode", "rounds", "calls", "est_tokens", "outcome")} for r in rows]
    last5 = out[:5]
    avg = lambda k, xs: round(sum(x[k] for x in xs) / len(xs)) if xs else None  # noqa: E731
    return {"sessions": out, "last5": {"n": len(last5), "avg_tokens": avg("est_tokens", last5), "avg_calls": avg("calls", last5)}, "averages": {"n": len(out), "avg_tokens": avg("est_tokens", out), "avg_calls": avg("calls", out)}}


def claude_config_path() -> Path:
    env = os.environ.get("CLIPSTUDIO_CLAUDE_CONFIG")
    if env:
        return Path(env)
    return Path.home() / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"


def connector_config(c: AppContext) -> dict:
    return {"command": sys.executable, "args": ["-m", "clipstudio.connector"], "env": {"CLIPSTUDIO_HOME": str(c.paths.home), "CLIPSTUDIO_PORT": str(c.env.port)}}


@router.get("/system/connector")
def connector_status(c: AppContext = Depends(ctx)):
    tok = (c.paths.home / TOKEN_FILE).exists()
    last = c.db.one("SELECT at, tool, error FROM tool_calls ORDER BY at DESC LIMIT 1")
    cfg_path = claude_config_path()
    installed = False
    try:
        installed = "clipstudio" in (_json.loads(cfg_path.read_text()).get("mcpServers") or {})
    except Exception:
        pass
    snippet = {"mcpServers": {"clipstudio": connector_config(c)}}
    try:
        import mcp  # noqa: F401

        mcp_ok = True
    except Exception:
        mcp_ok = False
    return {"token": tok, "last_call": last, "installed": installed, "config_path": str(cfg_path), "config": snippet, "mcp_installed": mcp_ok}


@router.post("/system/connector/install")
def connector_install(c: AppContext = Depends(ctx)):
    """Add ClipStudio to Claude Desktop's config (the existing file is backed up first)."""
    ensure_token(c.paths.home)
    p = claude_config_path()
    data: dict = {}
    backup = None
    if p.exists():
        try:
            data = _json.loads(p.read_text() or "{}")
        except Exception:
            raise InvalidInput(f"Claude Desktop's config at {p} isn't valid JSON, so it wasn't changed. Fix or remove it, then try again.")
        backup = p.with_name(p.name + f".bak-{time.strftime('%Y%m%d-%H%M%S')}")
        shutil.copy2(p, backup)
    data.setdefault("mcpServers", {})["clipstudio"] = connector_config(c)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(_json.dumps(data, indent=2))
    os.replace(tmp, p)
    return {"installed": True, "config_path": str(p), "backup": str(backup) if backup else None, "next": "Quit and reopen Claude Desktop to load the ClipStudio connector."}


# ---------------------------------------------------------------------------------- Claude skipped
@router.get("/projects/{project_id}/skipped")
def skipped(project_id: str, c: AppContext = Depends(ctx)):
    """Candidates Claude dropped (its last word on them was a drop) with the reason code, and moments whose
    clip the app removed as a duplicate (``note`` says which one it overlapped)."""
    from ..jobs.pipeline import load_transcript

    get_project(c, project_id)
    last: dict[str, dict] = {}
    for j in c.db.query("SELECT * FROM judgments WHERE project_id = ? ORDER BY created_at", (project_id,)):
        last[j["cid"]] = j
    t = load_transcript(c, project_id)
    out = []
    for m in persist.load_moments(c.db, project_id):
        j = last.get(m.id)
        note = m.meta.get("app_dropped")
        if m.meta.get("clip_id") or not (note or (j and j["verdict"] == "drop")):
            continue
        words = [w.w for w in (t.words if t else []) if m.t0 <= w.s < m.t1]
        out.append({"id": m.id, "t0": m.t0, "t1": m.t1, "code": "duplicate_point" if note else j["code"], "note": note, "round": j["round"] if j else 0, "found_by": m.found_by, "snippet": " ".join(words[:40]) + (" …" if len(words) > 40 else "")})
    return {"skipped": out}


@router.post("/projects/{project_id}/candidates/{cid}/restore")
def restore(project_id: str, cid: str, c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    """Bring back a skipped candidate: a clip (origin "rescued"). If Claude dropped it, learning counts a miss."""
    from ..errors import NotFound
    from ..jobs.pipeline import create_clips
    from ..picking.funnel import load_inputs, ranges_from_moments
    from ..picking.learn import record_ctx
    from .clips import public_clip

    p = get_project(c, project_id)
    m = next((x for x in persist.load_moments(c.db, project_id) if x.id == cid), None)
    if m is None:
        raise NotFound("Candidate not found")
    if m.meta.get("clip_id") and c.db.one("SELECT 1 FROM clips WHERE id = ?", (m.meta["clip_id"],)):
        raise InvalidInput("This moment already has a clip.")
    inp = load_inputs(c, p)
    ranges, _ = ranges_from_moments(c, inp, [m], origin_picker="rescued")
    ids = create_clips(c, p, ranges, origin="rescued", transcript=inp.transcript)
    if m.meta.pop("app_dropped", None):
        persist.update_moment(c.db, project_id, m)
    persist.link_clip(c.db, project_id, cid, ids[0])
    code = (c.db.one("SELECT code FROM judgments WHERE project_id = ? AND cid = ? ORDER BY created_at DESC LIMIT 1", (project_id, cid)) or {}).get("code")
    record_ctx(c, ids[0], "rescued", after={"candidate": cid, "claude_code": code})
    if (p.get("options") or {}).get("auto_render", c.settings.get().auto_render):
        w.enqueue(project_id, "render", {"clip_id": ids[0]})
    return public_clip(c.db.one("SELECT * FROM clips WHERE id = ?", (ids[0],)))
