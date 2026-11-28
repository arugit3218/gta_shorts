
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
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, created_at);
CREATE INDEX IF NOT EXISTS idx_exports_source ON exports(source_key);
CREATE INDEX IF NOT EXISTS idx_clips_project ON clips(project_id, rank);

