"""System endpoints: status, dashboard, settings, models, jobs, storage."""

from __future__ import annotations

import shutil
import time
from pathlib import Path

import psutil
from fastapi import APIRouter, Depends, Query
from pydantic import ValidationError

from ..config import MODE_PRESETS, Mode
from ..context import AppContext
from ..errors import InvalidInput, NotFound
from ..jobs.worker import Worker
from ..llm import ollama
from ..media import ffmpeg as ff
from ..storage import GB, MB, dir_size, ensure_space, free_bytes
from ..transcription.service import list_models
from .deps import ctx, worker
from .projects import _job_public

router = APIRouter(prefix="/api", tags=["system"])


@router.get("/health")
def health():
    return {"ok": True}


@router.get("/system")
def system(c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    vm = psutil.virtual_memory()
    du = shutil.disk_usage(c.paths.work)
    s = c.settings.get()
    cur = w.current_job_id()
    queued = c.db.one("SELECT COUNT(*) AS n FROM jobs WHERE status = 'queued'")
    return {
        "mode": s.mode.value,
        "memory": {"total_mb": round(vm.total / MB), "available_mb": round(vm.available / MB), "percent": vm.percent},
        "disk": {"path": str(c.paths.work), "total_mb": round(du.total / MB), "free_mb": round(du.free / MB), "min_free_mb": round(s.min_free_gb * GB / MB), "low": du.free < s.min_free_gb * GB * 1.5},
        "tools": ff.tools_available() | {"captions": _caption_backend()},
        "worker": {"current_job": cur, "queued": queued["n"] if queued else 0},
        "work_dir": str(c.paths.work),
        "privacy": {"bind": c.env.host, "model_downloads": c.env.allow_model_downloads, "llm_enabled": s.llm_enabled},
        "downloads": _download_tools(),
    }


def _download_tools() -> dict:
    from ..media.download import js_runtimes

    try:
        import yt_dlp_ejs  # noqa: F401

        ejs = True
    except ImportError:
        ejs = False
    rt = js_runtimes()
    return {"js_runtime": next(iter(rt), None), "ejs": ejs, "youtube_ready": bool(rt) and ejs}


@router.get("/dashboard")
def dashboard(c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    from .projects import _public

    db = c.db
    projects = db.one("SELECT COUNT(*) AS n, SUM(status = 'ready') AS ready FROM projects WHERE status != 'new'") or {}
    clips = db.one("SELECT COUNT(*) AS n, SUM(render_status = 'done') AS rendered, SUM(status = 'approved') AS approved FROM clips") or {}
    minutes = db.one("SELECT SUM(duration) AS s FROM projects WHERE status = 'ready'") or {}
    recent = [_public(c, p) for p in db.query("SELECT * FROM projects WHERE status != 'new' ORDER BY updated_at DESC LIMIT 6")]  # only started work
    active = [_job_public(j) | {"project_id": j["project_id"]} for j in db.query("SELECT * FROM jobs WHERE status IN ('running','queued') ORDER BY created_at")]
    return {
        "projects": projects.get("n") or 0,
        "videos_processed": projects.get("ready") or 0,
        "clips": clips.get("n") or 0,
        "clips_rendered": clips.get("rendered") or 0,
        "clips_approved": clips.get("approved") or 0,
        "minutes_processed": round((minutes.get("s") or 0) / 60, 1),
        "recent": recent,
        "active_jobs": active,
        "disk_free_mb": round(free_bytes(c.paths.work) / MB),
        "todo": _todo(c),
        "campaigns": (db.one("SELECT COUNT(*) AS n FROM campaigns WHERE status = 'active'") or {}).get("n") or 0,
    }


def _caption_backend() -> str:
    """"libass" normally; "images" when this FFmpeg can't draw captions itself (Homebrew FFmpeg 8.x)."""
    try:
        from ..media.caption_png import backend_name

        return backend_name()
    except Exception:
        return "libass"


def _todo(c: AppContext) -> dict:
    """What needs the user's attention, for the Home to-do list (R3)."""
    from pathlib import Path as _P

    from ..campaigns.models import Brief
    from ..campaigns.posting import done_ids, on_the_way, platforms_of, posted_map
    from .projects import montage_refs, stage_of

    db = c.db
    review = db.query(
        "SELECT p.id AS project_id, p.name, cp.name AS campaign, COUNT(cl.id) AS n FROM clips cl JOIN projects p ON p.id = cl.project_id LEFT JOIN campaigns cp ON cp.id = p.campaign_id "
        "WHERE cl.status = 'candidate' AND p.status = 'ready' GROUP BY p.id ORDER BY MAX(cl.created_at) DESC LIMIT 10"
    )
    done = done_ids(db)  # posted on every platform it needs: no need to re-render or post again
    render_by: dict = {}
    for r in db.query(
        "SELECT cl.id, cl.updated_at, p.id AS project_id, p.name, cp.name AS campaign FROM clips cl JOIN projects p ON p.id = cl.project_id LEFT JOIN campaigns cp ON cp.id = p.campaign_id "
        "WHERE cl.status = 'approved' AND cl.render_status IN ('pending','stale') ORDER BY cl.updated_at DESC"
    ):
        if r["id"] not in done:
            e = render_by.setdefault(r["project_id"], {"project_id": r["project_id"], "name": r["name"], "campaign": r["campaign"], "n": 0})
            e["n"] += 1
    render = list(render_by.values())[:10]
    failed_renders = db.query(
        "SELECT cl.id, cl.title, cl.project_id FROM clips cl WHERE cl.render_status = 'failed' ORDER BY cl.updated_at DESC LIMIT 6"
    )
    # ready to post = approved, rendered and not yet marked posted on every platform it needs
    moving = {cid for cid, _ in on_the_way(db)}
    posted_now = posted_map(db, moving) if moving else {}
    counts: dict = {}
    for r in db.query(
        "SELECT cl.id, p.campaign_id, cp.name, cp.brief FROM clips cl JOIN projects p ON p.id = cl.project_id LEFT JOIN campaigns cp ON cp.id = p.campaign_id "
        "WHERE cl.status = 'approved' AND cl.render_status = 'done' AND (cp.id IS NULL OR cp.status = 'active')"  # archived campaigns don't nag
    ):
        if r["id"] not in done:
            if r["id"] in moving and all(p in posted_now.get(r["id"], {}) or p == "shorts" for p in platforms_of(r["brief"] or None)):
                continue  # going out by itself
            e = counts.setdefault(r["campaign_id"], {"campaign_id": r["campaign_id"], "name": r["name"], "n": 0})
            e["n"] += 1
    ready = sorted(counts.values(), key=lambda e: -e["n"])[:6]
    failed_videos = db.query("SELECT id, name, error FROM projects WHERE status = 'failed' ORDER BY updated_at DESC LIMIT 4")
    # finished, but nothing cleared the minimum score (so it isn't in "review" either)
    no_clips = db.query(
        "SELECT p.id, p.name, cp.name AS campaign FROM projects p LEFT JOIN campaigns cp ON cp.id = p.campaign_id "
        "WHERE p.status = 'ready' AND p.source_type != 'montage' AND p.pick_state NOT IN ('waiting','judging','partly_picked') AND NOT EXISTS (SELECT 1 FROM clips cl WHERE cl.project_id = p.id) "
        "ORDER BY p.updated_at DESC LIMIT 4"
    )
    refs = montage_refs(c)
    not_started = sum(1 for p in db.query("SELECT id, status, source_type FROM projects WHERE status = 'new'") if stage_of(p, refs) == "not_started")
    setup = []
    for row in db.query("SELECT id, name, brief FROM campaigns WHERE status = 'active' ORDER BY updated_at DESC"):
        b = Brief.model_validate(row["brief"])
        missing = []
        if (b.type == "logo" or b.logo.mode != "none") and not (b.logo.file and _P(b.logo.file).exists()):
            missing.append("the logo file")
        if b.sound_rule.mode == "burn" and not any(x.file for x in b.sounds):
            missing.append("the sound file")
        if missing:
            setup.append({"campaign_id": row["id"], "name": row["name"], "missing": missing})
    claude = db.query(
        "SELECT p.id, p.name, p.pick_state, cp.name AS campaign FROM projects p LEFT JOIN campaigns cp ON cp.id = p.campaign_id "
        "WHERE p.pick_state IN ('waiting','judging','partly_picked') ORDER BY p.created_at LIMIT 10"
    )
    claude_waiting = {"n": len(claude), "videos": claude, "prompt": f"Clip the next waiting video in {claude[0]['campaign'] or 'ClipStudio'}" if claude else ""}
    # posts that need the person: failed, unsure whether it arrived, left private with a reason, or a login to renew
    posting = db.query(
        "SELECT j.id, j.clip_id, j.title, j.state, j.error, p.campaign_id FROM publish_jobs j JOIN clips cl ON cl.id = j.clip_id JOIN projects p ON p.id = cl.project_id "
        "WHERE j.rowid = (SELECT MAX(x.rowid) FROM publish_jobs x WHERE x.clip_id = j.clip_id) AND ((j.state = 'failed' AND NOT EXISTS (SELECT 1 FROM posts po WHERE po.clip_id = j.clip_id AND po.platform = j.platform)) "
        "OR j.state = 'check' OR (j.state = 'uploaded' AND j.code IS NOT NULL) OR (j.state = 'scheduled' AND j.code IS NOT NULL) OR (j.state = 'posted' AND j.code = 'removed' AND j.finished_at > ?)) ORDER BY j.updated_at DESC LIMIT 6",
        (time.time() - 3 * 86400,),
    )
    reconnect = db.query("SELECT id, name FROM channels WHERE status = 'expired' AND EXISTS (SELECT 1 FROM publish_jobs j WHERE j.channel_id = channels.id AND j.state IN ('waiting','scheduled','uploaded','check'))")
    return {
        "posting": posting,
        "reconnect": reconnect,
        "claude_waiting": claude_waiting,
        "review": review,
        "render": render,
        "failed_renders": failed_renders,
        "ready": ready,
        "failed_videos": failed_videos,
        "no_clips": no_clips,
        "not_started": not_started,
        "campaign_setup": setup[:6],
    }


@router.get("/settings")
def get_settings(c: AppContext = Depends(ctx)):
    return c.settings.get().model_dump(mode="json")


def _carry_over(c: AppContext, old: Path, new: Path) -> None:
    """A new working folder starts with the music library and the cached transcripts of the old one (copies;
    videos themselves stay where they are)."""
    todo: list[tuple[Path, Path]] = []
    for name in ("cache", "library"):
        src = old / name
        if not src.is_dir():
            continue
        if new.resolve().is_relative_to(src.resolve()):
            raise InvalidInput(f"Choose a folder outside the current {name} folder.")
        todo += [(f, new / name / f.relative_to(src)) for f in src.rglob("*") if f.is_file()]
    todo = [(f, dst) for f, dst in todo if not dst.exists()]
    s = c.settings.get()
    ensure_space(new, sum(f.stat().st_size for f, _ in todo), int(s.min_free_gb * GB), "moving your music library and cache")
    try:
        for f, dst in todo:
            dst.parent.mkdir(parents=True, exist_ok=True)
            part = dst.with_name(dst.name + ".part")  # a half-copied file is never taken for the real one
            shutil.copy2(f, part)
            part.replace(dst)
    except OSError as e:
        raise InvalidInput(f"Couldn't copy your files to the new folder: {e.strerror or e}") from e


@router.put("/settings")
def put_settings(patch: dict, c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    patch = {k: v for k, v in patch.items() if k != "past_work_dirs"}  # kept by the app itself
    if "work_dir" in patch and patch["work_dir"]:
        p = Path(str(patch["work_dir"])).expanduser()
        if not p.is_absolute():
            raise InvalidInput("Working directory must be an absolute path")
        if not (p.resolve().is_relative_to(Path.home().resolve()) or p.resolve().is_relative_to(Path("/Volumes"))):
            raise InvalidInput("Working directory must be in your home folder or on an external drive (/Volumes)")
        try:
            p.mkdir(parents=True, exist_ok=True)
            probe = p / ".clipstudio_write_test"
            probe.write_text("ok")
            probe.unlink()
        except OSError as e:
            raise InvalidInput(f"Can't write to that folder: {e.strerror}") from e
    if patch.get("mode") in ("balanced", "high"):
        preset = MODE_PRESETS[Mode(patch["mode"])]
        patch = {"output_height": preset["output_height"], **patch}
    if patch.get("mode") == "low":
        patch = {"output_height": 720, "llm_enabled": False, **patch}
    try:
        if "work_dir" in patch:
            # (not c.paths.work: that creates it, which fails when its drive is unplugged — the reason to change it)
            current = c.settings.get().work_dir
            old = Path(current) if current else c.paths.home / "work"
            new = Path(str(patch["work_dir"])).expanduser() if patch["work_dir"] else c.paths.home / "work"
            if new.resolve() != old.resolve():
                if w.current_job_id():
                    raise InvalidInput("A video is being processed. Change the working directory when it has finished.")
                new.mkdir(parents=True, exist_ok=True)
                _carry_over(c, old, new)
                past = [p for p in c.settings.get().past_work_dirs if p != str(old)]
                patch = patch | {"past_work_dirs": [*past, str(old)]}
        return c.settings.update(patch).model_dump(mode="json")
    except ValidationError as e:
        err = e.errors()[0]
        field = " ".join(str(x) for x in err["loc"]).replace("_", " ").capitalize()
        why = err["msg"].removeprefix("Value error, ")
        raise InvalidInput(f"{field}: {why}" if field else why) from e


@router.get("/models")
def models(c: AppContext = Depends(ctx)):
    s = c.settings.get()
    ok, why = ollama.available(s.llm_url, s.llm_model, timeout=1.0)
    vm = psutil.virtual_memory()
    return {
        "transcription": list_models(),
        "selected": s.transcription_model,
        "llm": {"enabled": s.llm_enabled, "available": ok, "status": why, "model": s.llm_model, "url": s.llm_url},
        "ram_total_mb": round(vm.total / MB),
        "downloads_allowed": c.env.allow_model_downloads,
    }


@router.get("/jobs")
def jobs(project_id: str | None = None, active: bool = False, limit: int = Query(50, le=200), c: AppContext = Depends(ctx)):
    sql = "SELECT * FROM jobs WHERE 1=1"
    args: list = []
    if project_id:
        sql += " AND project_id = ?"
        args.append(project_id)
    if active:
        sql += " AND status IN ('queued','running')"
    sql += " ORDER BY created_at DESC LIMIT ?"
    args.append(limit)
    return [_job_public(j) | {"project_id": j["project_id"]} for j in c.db.query(sql, tuple(args))]


@router.get("/jobs/{job_id}")
def job(job_id: str, c: AppContext = Depends(ctx)):
    j = c.db.one("SELECT * FROM jobs WHERE id = ?", (job_id,))
    if j is None:
        raise NotFound("Job not found")
    return _job_public(j) | {"project_id": j["project_id"]}


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str, w: Worker = Depends(worker)):
    if not w.cancel(job_id):
        raise InvalidInput("Job is not running or queued")
    return {"cancelling": True}


# ---------------------------------------------------------------------------------- storage
def _temp_dirs(c: AppContext) -> list[Path]:
    return [d for root in c.paths.work_roots() for d in (root / "projects").glob("*/tmp")]


def _storage_items(c: AppContext) -> dict:
    work = c.paths.work
    from .projects import montage_refs, stage_of

    refs = montage_refs(c)
    projects = []
    for p in c.db.query("SELECT id, name, status, source_type, source_path, audio_path, source_owned FROM projects ORDER BY created_at DESC"):
        pdir = c.paths.find_project_dir(p["id"])
        src = Path(p["source_path"]) if p["source_path"] else None
        aud = Path(p["audio_path"]) if p["audio_path"] else None
        aud_mb = round(aud.stat().st_size / MB, 1) if aud and aud.exists() and p["source_owned"] else 0
        projects.append(
            {
                "id": p["id"],
                "name": p["name"],
                "stage": stage_of(p, refs),
                "clips_mb": round(dir_size(pdir / "clips") / MB, 1),
                "other_mb": round((dir_size(pdir) - dir_size(pdir / "clips")) / MB, 1),
                "source_mb": round((src.stat().st_size / MB if src and src.exists() and p["source_owned"] else 0) + aud_mb, 1),
                "source_owned": bool(p["source_owned"]),
                "source_exists": bool((src and src.exists()) or (aud and aud.exists())),
                "smart": bool(aud and aud.exists() and not (src and src.exists())),
            }
        )
    temp = sum(dir_size(d) for d in _temp_dirs(c))
    partial = sum(f.stat().st_size for f in work.rglob("*.part*") if f.is_file())
    known = {str(Path(p["source_path"])) for p in c.db.query("SELECT source_path FROM projects WHERE source_path IS NOT NULL")}
    known |= {str(Path(p["audio_path"])) for p in c.db.query("SELECT audio_path FROM projects WHERE audio_path IS NOT NULL")}
    orphans = [f for d in (c.paths.downloads, c.paths.uploads) for f in d.iterdir() if f.is_file() and str(f) not in known and ".part" not in f.name]
    orphan_projects = [d for d in (work / "projects").iterdir() if d.is_dir() and not c.db.one("SELECT 1 FROM projects WHERE id = ?", (d.name,))] if (work / "projects").exists() else []
    return {
        "work_dir": str(work),
        "free_mb": round(free_bytes(work) / MB),
        "total_mb": round(dir_size(work) / MB, 1),
        "downloads_mb": round(dir_size(c.paths.downloads) / MB, 1),
        "uploads_mb": round(dir_size(c.paths.uploads) / MB, 1),
        "cache_mb": round(dir_size(c.paths.cache) / MB, 2),
        "library_mb": round(dir_size(c.paths.library) / MB, 1),
        "exports_mb": round(dir_size(work / "exports") / MB, 1) if (work / "exports").exists() else 0,
        "campaigns_mb": round(dir_size(c.paths.campaigns) / MB, 1),
        "temp_mb": round(temp / MB, 1),
        "partial_mb": round(partial / MB, 1),
        "orphans": [{"name": f.name, "mb": round(f.stat().st_size / MB, 1)} for f in orphans],
        "orphan_project_dirs": [{"name": d.name, "mb": round(dir_size(d) / MB, 1)} for d in orphan_projects],
        "projects": projects,
        "_orphan_paths": orphans,
        "_orphan_dirs": orphan_projects,
    }


@router.get("/storage")
def storage(c: AppContext = Depends(ctx)):
    return {k: v for k, v in _storage_items(c).items() if not k.startswith("_")}


@router.post("/storage/cleanup")
def cleanup(body: dict, c: AppContext = Depends(ctx), w: Worker = Depends(worker)):
    """Removes only regenerable data. Never deletes user-owned originals or finished clips."""
    targets = set(body.get("targets") or ["temp", "partial"])
    if not targets <= {"temp", "partial", "cache", "orphans"}:
        raise InvalidInput("Unknown cleanup target")
    if w.current_job_id():  # its half-downloaded and temporary files look unused
        raise InvalidInput("A job is running; wait for it to finish before cleaning up.")
    work = c.paths.work
    freed = 0
    items = _storage_items(c)
    if "temp" in targets:
        for d in _temp_dirs(c):
            freed += dir_size(d)
            shutil.rmtree(d, ignore_errors=True)
    if "partial" in targets:
        for f in list(work.rglob("*.part*")):
            if f.is_file():
                freed += f.stat().st_size
                f.unlink(missing_ok=True)
        for d in work.rglob("render_*"):
            if d.is_dir():
                freed += dir_size(d)
                shutil.rmtree(d, ignore_errors=True)
    if "cache" in targets:
        for f in c.paths.cache.glob("*"):
            if f.is_dir():  # e.g. generated sound effects (recreated on demand)
                freed += dir_size(f)
                shutil.rmtree(f, ignore_errors=True)
            else:
                freed += f.stat().st_size
                f.unlink(missing_ok=True)
    if "orphans" in targets:
        # Files the app downloaded/uploaded that no project references anymore.
        for f in items["_orphan_paths"]:
            freed += f.stat().st_size
            f.unlink(missing_ok=True)
        for d in items["_orphan_dirs"]:
            if not (d / "clips").exists() or not any((d / "clips").glob("*.mp4")):
                freed += dir_size(d)
                shutil.rmtree(d, ignore_errors=True)
    return {"freed_mb": round(freed / MB, 1), "at": time.time()}
