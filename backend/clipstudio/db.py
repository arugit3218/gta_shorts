"""SQLite persistence. Small repository layer over stdlib sqlite3 (no ORM needed at this size)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    source_type TEXT NOT NULL,          -- url | upload | path
    source_url TEXT,
    source_path TEXT,                   -- absolute path to the video used for processing
    source_owned INTEGER NOT NULL DEFAULT 0,  -- 1 if the app created the file (download/upload)
    fingerprint TEXT,
    duration REAL, width INTEGER, height INTEGER, fps REAL,
    status TEXT NOT NULL DEFAULT 'new', -- new | queued | processing | ready | failed | cancelled
    options TEXT NOT NULL DEFAULT '{}',
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,                 -- process | render
    payload TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL,               -- queued | running | done | failed | cancelled
    stage TEXT, progress REAL NOT NULL DEFAULT 0, message TEXT,
    stages TEXT NOT NULL DEFAULT '{}',  -- per-stage status/progress JSON
    error TEXT,
    created_at REAL NOT NULL, started_at REAL, finished_at REAL
);
CREATE TABLE IF NOT EXISTS clips (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    rank INTEGER NOT NULL,
    start REAL NOT NULL, "end" REAL NOT NULL,
    score REAL NOT NULL,
    analysis TEXT NOT NULL DEFAULT '{}', -- scores, reasons, weaknesses, transcript, words
    title TEXT, hook TEXT, description TEXT, category TEXT,
    meta TEXT NOT NULL DEFAULT '{}',     -- hooks[], hashtags[]
    edit TEXT NOT NULL DEFAULT '{}',     -- aspect, layout, caption preset/overrides, word edits
    status TEXT NOT NULL DEFAULT 'candidate', -- candidate | approved | rejected
    render_status TEXT NOT NULL DEFAULT 'pending', -- pending | rendering | done | failed | stale
    render_path TEXT, thumb_path TEXT, render_error TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS campaigns (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    brief TEXT NOT NULL DEFAULT '{}',    -- campaign brief JSON (see campaigns/models.py)
    status TEXT NOT NULL DEFAULT 'active', -- active | archived
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS logo_templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    brief TEXT NOT NULL DEFAULT '{}',    -- a logo campaign's reusable setup (campaigns/templates.py)
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS exports (
    id TEXT PRIMARY KEY,
    clip_id TEXT NOT NULL,
    campaign_id TEXT,
    fingerprint TEXT,                   -- source fingerprint (duplicate-content memory)
    source_key TEXT,                    -- URL or fingerprint, whichever identifies the footage
    start REAL NOT NULL, "end" REAL NOT NULL,
    path TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS recipes (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    recipe TEXT NOT NULL DEFAULT '{}',  -- JSON: caption preset/style, framing, finishing, polish
    created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS posts (
    clip_id TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    platform TEXT NOT NULL,             -- reels | shorts
    url TEXT,                           -- link to the live post (optional)
    posted_at REAL NOT NULL,
    PRIMARY KEY (clip_id, platform)
);
-- Automatic posting (backend/clipstudio/publish/). Logins are in the Keychain, never here. A disconnected
-- channel keeps its row, so reconnecting it finds its scheduled clips again.
CREATE TABLE IF NOT EXISTS channels (
    id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,             -- youtube
    external_id TEXT NOT NULL,          -- the platform's own channel id
    name TEXT NOT NULL, handle TEXT,
    status TEXT NOT NULL,               -- connected | expired | disconnected
    error TEXT,
    created_at REAL NOT NULL, updated_at REAL NOT NULL,
    UNIQUE (platform, external_id)
);
CREATE TABLE IF NOT EXISTS publish_jobs (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL, position INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'all',   -- all | sequence (one after another) | spaced
    clip_id TEXT NOT NULL REFERENCES clips(id) ON DELETE CASCADE,
    channel_id TEXT NOT NULL, channel_name TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'shorts',
    title TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', tags TEXT NOT NULL DEFAULT '[]',
    category TEXT NOT NULL DEFAULT '22',
    visibility TEXT NOT NULL,           -- private | unlisted | public (what it should end up as)
    made_for_kids INTEGER NOT NULL, paid_promotion INTEGER NOT NULL, synthetic INTEGER NOT NULL,
    publish_at REAL,                    -- goes public at this time; NULL = as soon as it is uploaded
    state TEXT NOT NULL,                -- waiting | uploading | check | uploaded | scheduled | posted | failed | cancelled
    progress REAL NOT NULL DEFAULT 0,
    code TEXT, error TEXT,
    session_url TEXT,                   -- upload in progress: lets it resume instead of starting a second copy
    final_sent INTEGER NOT NULL DEFAULT 0, -- the last bytes went out: the video may exist even without an answer
    file_path TEXT, file_size INTEGER, file_mtime REAL,
    video_id TEXT, url TEXT,
    checked_at REAL,
    created_at REAL NOT NULL, started_at REAL, finished_at REAL, updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS publish_state (key TEXT PRIMARY KEY, value TEXT);
-- Clip-selection funnel (backend/clipstudio/picking/). Candidates, judgments and rounds go with
-- their project; clip_events, tool_calls and director_sessions deliberately outlive it (learning
-- history and the token log).
CREATE TABLE IF NOT EXISTS candidates (
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    cid TEXT NOT NULL,                  -- "C12", sequential per project, never reused
    n INTEGER NOT NULL,
    t0 REAL NOT NULL, t1 REAL NOT NULL, -- default boundaries
    s0 INTEGER NOT NULL DEFAULT -1, s1 INTEGER NOT NULL DEFAULT -1,
    kind TEXT NOT NULL,                 -- speech | action | mixed
    found_by TEXT NOT NULL DEFAULT '[]',
    families TEXT NOT NULL DEFAULT '[]',
    features TEXT NOT NULL DEFAULT '{}',
    score REAL NOT NULL DEFAULT 0,
    rank INTEGER,
    shown_round INTEGER,                -- NULL = never shown; 0 first bundle; 1-2 feedback rounds
    exploration INTEGER NOT NULL DEFAULT 0,
    boundary TEXT NOT NULL DEFAULT '{}', -- {"start": [Option...], "end": [Option...]}
    created_round INTEGER NOT NULL DEFAULT 0,
    clip_id TEXT,                       -- the clip made from it; no foreign key on purpose
    created_at REAL NOT NULL,
    PRIMARY KEY (project_id, cid)
);
CREATE TABLE IF NOT EXISTS judgments (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    cid TEXT NOT NULL,
    session_id TEXT, round INTEGER NOT NULL DEFAULT 0,
    verdict TEXT NOT NULL,              -- keep | trim | drop | retitle
    code TEXT, start_opt TEXT, end_opt TEXT,
    title TEXT, hook TEXT, why TEXT,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS clip_events (
    id TEXT PRIMARY KEY,
    clip_id TEXT NOT NULL,              -- no foreign key: history outlives the clip
    project_id TEXT, candidate_id TEXT, channel TEXT,
    kind TEXT NOT NULL,                 -- created | approved | rejected | trimmed | retitled | deleted | posted | stats | rescued
    actor TEXT NOT NULL DEFAULT 'user', -- user | claude | system
    before TEXT NOT NULL DEFAULT '{}', after TEXT NOT NULL DEFAULT '{}',
    at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS director_sessions (
    id TEXT PRIMARY KEY,
    project_id TEXT, started_at REAL NOT NULL, ended_at REAL,
    mode TEXT, rounds INTEGER NOT NULL DEFAULT 0, calls INTEGER NOT NULL DEFAULT 0,
    est_tokens INTEGER NOT NULL DEFAULT 0, outcome TEXT
);
CREATE TABLE IF NOT EXISTS tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT, project_id TEXT, tool TEXT NOT NULL, args_hash TEXT,
    bytes_out INTEGER, est_tokens_in INTEGER, est_tokens_out INTEGER,
    ms INTEGER, error TEXT, at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS director_rounds (
    id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
    round INTEGER NOT NULL,
    codes TEXT NOT NULL DEFAULT '{}', adjustments TEXT NOT NULL DEFAULT '{}',
    want_more TEXT NOT NULL DEFAULT '{}',
    new_cards INTEGER NOT NULL DEFAULT 0, at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_candidates_project ON candidates(project_id, rank);
CREATE INDEX IF NOT EXISTS idx_judgments_project ON judgments(project_id, cid);
CREATE INDEX IF NOT EXISTS idx_events_clip ON clip_events(clip_id, at);
CREATE INDEX IF NOT EXISTS idx_events_channel ON clip_events(channel, kind, at);
CREATE INDEX IF NOT EXISTS idx_calls_session ON tool_calls(session_id, at);
CREATE INDEX IF NOT EXISTS idx_publish_state ON publish_jobs(state, created_at);
CREATE INDEX IF NOT EXISTS idx_publish_clip ON publish_jobs(clip_id, created_at);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_exports_source ON exports(source_key);
CREATE INDEX IF NOT EXISTS idx_clips_project ON clips(project_id, rank);
"""

JSON_COLS = {
    "options", "payload", "stages", "analysis", "meta", "edit", "brief", "extra", "recipe",
    # picking funnel
    "found_by", "families", "features", "boundary", "before", "after", "codes", "adjustments", "want_more",
    # publishing
    "tags",
}

# Columns added after the first release: (table, column, DDL). Applied idempotently at startup.
MIGRATIONS = [
    ("projects", "campaign_id", "TEXT"),
    ("projects", "audio_path", "TEXT"),
    ("projects", "extra", "TEXT NOT NULL DEFAULT '{}'"),
    # public stats fetched from a post's link ("Refresh stats")
    ("posts", "views", "INTEGER"),
    ("posts", "likes", "INTEGER"),
    ("posts", "comments", "INTEGER"),
    ("posts", "stats_at", "REAL"),
    ("posts", "stats_error", "TEXT"),
    # clip-selection funnel (picking/)
    ("projects", "pick_state", "TEXT NOT NULL DEFAULT 'none'"),  # none|indexing|waiting|judging|picked|partly_picked|local
    ("projects", "pick_mode", "TEXT"),  # cards | full
    ("projects", "lease_session", "TEXT"),
    ("projects", "lease_until", "REAL"),
    ("projects", "pick_round", "INTEGER NOT NULL DEFAULT 0"),
    ("projects", "channel", "TEXT"),
    ("clips", "candidate_id", "TEXT"),  # the candidate cid it came from
    ("clips", "pick_id", "TEXT"),  # idempotency key for Claude's picks
]

# Indexes on migrated columns can't live in SCHEMA (it runs before the columns exist on old databases).
POST_MIGRATION_SQL = [
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_clips_pick ON clips(project_id, pick_id) WHERE pick_id IS NOT NULL",
    # a clip is never being posted twice to the same platform (campaigns/posting.py LIVE_STATES)
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_publish_live ON publish_jobs(clip_id, platform) WHERE state IN ('waiting','uploading','check','uploaded','scheduled')",
]


def new_id() -> str:
    return uuid.uuid4().hex[:12]


def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
    if r is None:
        return None
    d = dict(r)
    for k in JSON_COLS & d.keys():
        d[k] = json.loads(d[k]) if d[k] else {}
    return d


class Database:
    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.executescript(SCHEMA)
        self._migrate()

    def _migrate(self) -> None:
        with self._lock:
            for table, col, ddl in MIGRATIONS:
                cols = {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})").fetchall()}
                if col not in cols:
                    self._conn.execute(f'ALTER TABLE {table} ADD COLUMN "{col}" {ddl}')
            for sql in POST_MIGRATION_SQL:
                self._conn.execute(sql)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def query(self, sql: str, args: tuple = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [_row(r) for r in self._conn.execute(sql, args).fetchall()]  # type: ignore[misc]

    def one(self, sql: str, args: tuple = ()) -> dict[str, Any] | None:
        with self._lock:
            return _row(self._conn.execute(sql, args).fetchone())

    def execute(self, sql: str, args: tuple = ()) -> int:
        with self._lock:
            return self._conn.execute(sql, args).rowcount

    @staticmethod
    def _encode(values: dict[str, Any]) -> dict[str, Any]:
        return {k: (json.dumps(v) if k in JSON_COLS and not isinstance(v, str) else v) for k, v in values.items()}

    def insert(self, table: str, values: dict[str, Any]) -> None:
        v = self._encode(values)
        cols = ", ".join(f'"{c}"' for c in v)
        qs = ", ".join("?" for _ in v)
        self.execute(f"INSERT INTO {table} ({cols}) VALUES ({qs})", tuple(v.values()))

    def update(self, table: str, row_id: str, values: dict[str, Any]) -> None:
        if table in ("projects", "clips", "campaigns", "channels", "publish_jobs"):
            values = values | {"updated_at": time.time()}
        v = self._encode(values)
        sets = ", ".join(f'"{c}" = ?' for c in v)
        self.execute(f"UPDATE {table} SET {sets} WHERE id = ?", (*v.values(), row_id))

    def close(self) -> None:
        with self._lock:
            self._conn.close()
