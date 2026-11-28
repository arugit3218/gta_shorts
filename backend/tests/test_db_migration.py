"""An old database (schema as of main 6e8bd72) opens with the new code: rows kept, new tables and columns added."""

import sqlite3
import time
from pathlib import Path

from clipstudio.db import Database

OLD_SCHEMA = (Path(__file__).parent / "data" / "schema_6e8bd72.sql").read_text()
OLD_MIGRATIONS = [
    ("projects", "campaign_id", "TEXT"), ("projects", "audio_path", "TEXT"), ("projects", "extra", "TEXT NOT NULL DEFAULT '{}'"),
    ("posts", "views", "INTEGER"), ("posts", "likes", "INTEGER"), ("posts", "comments", "INTEGER"), ("posts", "stats_at", "REAL"), ("posts", "stats_error", "TEXT"),
]
NEW_TABLES = {"candidates", "judgments", "clip_events", "director_sessions", "tool_calls", "director_rounds"}


def _old_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(OLD_SCHEMA)
    for t, c, ddl in OLD_MIGRATIONS:
        con.execute(f'ALTER TABLE {t} ADD COLUMN "{c}" {ddl}')
    now = time.time()
    con.execute("INSERT INTO projects (id, name, source_type, status, created_at, updated_at) VALUES ('p1', 'Old', 'path', 'ready', ?, ?)", (now, now))
    con.execute('INSERT INTO clips (id, project_id, rank, start, "end", score, created_at, updated_at) VALUES (\'c1\', \'p1\', 1, 1.0, 20.0, 66, ?, ?)', (now, now))
    con.execute("INSERT INTO posts (clip_id, platform, url, posted_at, views) VALUES ('c1', 'reels', 'https://x', ?, 120)", (now,))
    con.commit()
    con.close()


def _schema(db: Database) -> dict:
    tables = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type = 'table'")}
    cols = {t: {r["name"] for r in db.query(f"PRAGMA table_info({t})")} for t in ("projects", "clips")}
    idx = {r["name"] for r in db.query("SELECT name FROM sqlite_master WHERE type = 'index'")}
    return {"tables": tables, "cols": cols, "idx": idx}


def test_old_database_migrates(tmp_path):
    path = tmp_path / "old.db"
    _old_db(path)
    db = Database(path)
    s1 = _schema(db)
    assert NEW_TABLES <= s1["tables"]
    assert {"pick_state", "pick_mode", "lease_session", "lease_until", "pick_round", "channel"} <= s1["cols"]["projects"]
    assert {"candidate_id", "pick_id"} <= s1["cols"]["clips"]
    assert "idx_clips_pick" in s1["idx"]
    p = db.one("SELECT * FROM projects WHERE id = 'p1'")
    assert p["name"] == "Old" and p["pick_state"] == "none" and p["pick_round"] == 0
    assert db.one("SELECT score FROM clips WHERE id = 'c1'")["score"] == 66
    assert db.one("SELECT views FROM posts WHERE clip_id = 'c1'")["views"] == 120
    db.close()
    db2 = Database(path)  # a second open changes nothing
    assert _schema(db2) == s1
    assert db2.one("SELECT COUNT(*) AS n FROM clips")["n"] == 1


def test_pick_id_unique_per_project(tmp_path):
    db = Database(tmp_path / "new.db")
    now = time.time()
    db.insert("projects", {"id": "p", "name": "n", "source_type": "path", "created_at": now, "updated_at": now})
    row = {"project_id": "p", "rank": 1, "start": 0.0, "end": 10.0, "score": 1.0, "created_at": now, "updated_at": now}
    db.insert("clips", row | {"id": "a", "pick_id": "k1"})
    db.insert("clips", row | {"id": "b"})  # NULL pick ids don't collide
    db.insert("clips", row | {"id": "c"})
    try:
        db.insert("clips", row | {"id": "d", "pick_id": "k1"})
        raise AssertionError("duplicate pick_id accepted")
    except sqlite3.IntegrityError:
        pass


def test_json_columns_round_trip(tmp_path):
    db = Database(tmp_path / "j.db")
    now = time.time()
    db.insert("projects", {"id": "p", "name": "n", "source_type": "path", "created_at": now, "updated_at": now})
    db.insert("candidates", {"project_id": "p", "cid": "C1", "n": 1, "t0": 1.0, "t1": 9.0, "kind": "speech", "found_by": ["story", "rules"], "families": ["text"], "features": {"hook": 0.5}, "boundary": {"start": [], "end": []}, "created_at": now})
    r = db.one("SELECT * FROM candidates")
    assert r["found_by"] == ["story", "rules"] and r["features"] == {"hook": 0.5} and r["boundary"] == {"start": [], "end": []}
    db.execute("DELETE FROM projects WHERE id = 'p'")
    assert db.one("SELECT COUNT(*) AS n FROM candidates")["n"] == 0  # cascades with its project
