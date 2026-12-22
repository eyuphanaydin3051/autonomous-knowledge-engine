"""SQLite state shared by the worker, the panel and Telegram."""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

# Job status: unassigned | queued | running | waiting | failed | done | cancelled
SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, title TEXT NOT NULL, source TEXT NOT NULL,
  fingerprint TEXT NOT NULL, status TEXT NOT NULL, stage_index INTEGER NOT NULL DEFAULT 0,
  priority INTEGER NOT NULL DEFAULT 0, not_before REAL NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT '',
  output TEXT NOT NULL DEFAULT '', cancel INTEGER NOT NULL DEFAULT 0,
  created REAL NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS stages(
  job_id INTEGER NOT NULL, stage_id TEXT NOT NULL, status TEXT NOT NULL, model TEXT NOT NULL DEFAULT '',
  session TEXT NOT NULL DEFAULT '', feedback TEXT NOT NULL DEFAULT '', attempts INTEGER NOT NULL DEFAULT 0,
  seconds REAL NOT NULL DEFAULT 0, PRIMARY KEY(job_id, stage_id));
CREATE TABLE IF NOT EXISTS seen(path TEXT PRIMARY KEY, signature TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, job_id INTEGER, level TEXT NOT NULL, message TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS kv(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    @contextmanager
    def db(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    # -- jobs ---------------------------------------------------------------
    def add_job(self, type_id: str, title: str, source: str, fingerprint: str, status: str) -> Optional[int]:
        """Create a job; None when the same content already has one."""
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM jobs WHERE type=? AND fingerprint=? AND status!='cancelled'",
                          (type_id, fingerprint)).fetchone():
                return None
            cur = db.execute(
                "INSERT INTO jobs(type,title,source,fingerprint,status,created,updated) VALUES(?,?,?,?,?,?,?)",
                (type_id, title, source, fingerprint, status, now, now))
            return cur.lastrowid

    def job(self, job_id: int) -> Optional[Dict[str, Any]]:
        with self.db() as db:
            row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row else None

    def jobs(self, statuses: Optional[List[str]] = None, limit: int = 100) -> List[Dict[str, Any]]:
        where = f"WHERE status IN ({','.join('?' * len(statuses))})" if statuses else ""
        with self.db() as db:
            rows = db.execute(f"SELECT * FROM jobs {where} ORDER BY updated DESC LIMIT ?",
                              (*(statuses or []), limit)).fetchall()
        return [dict(r) for r in rows]

    def update(self, job_id: int, expect: str = "", **fields: Any) -> bool:
        """Update a job. With `expect`, only if it still has that status (panel and phone may race)."""
        fields["updated"] = time.time()
        sql = f"UPDATE jobs SET {','.join(k + '=?' for k in fields)} WHERE id=?"
        args = [*fields.values(), job_id]
        if expect:
            sql += " AND status=?"
            args.append(expect)
        with self.db() as db:
            return db.execute(sql, args).rowcount == 1

    def claim_next(self) -> Optional[Dict[str, Any]]:
        now = time.time()
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id FROM jobs WHERE status='queued' AND not_before<=? "
                             "ORDER BY priority DESC, created, id LIMIT 1", (now,)).fetchone()
            if not row:
                return None
            db.execute("UPDATE jobs SET status='running', error='', cancel=0, updated=? WHERE id=?", (now, row["id"]))
            return dict(db.execute("SELECT * FROM jobs WHERE id=?", (row["id"],)).fetchone())

    def recover(self) -> int:
        """Jobs left `running` by a crash go back to the queue. Call only while holding the worker lock."""
        with self.db() as db:
            return db.execute("UPDATE jobs SET status='queued' WHERE status='running'").rowcount

    # -- stages -------------------------------------------------------------
    def stage(self, job_id: int, stage_id: str) -> Dict[str, Any]:
        with self.db() as db:
            db.execute("INSERT OR IGNORE INTO stages(job_id,stage_id,status) VALUES(?,?,'pending')", (job_id, stage_id))
            return dict(db.execute("SELECT * FROM stages WHERE job_id=? AND stage_id=?", (job_id, stage_id)).fetchone())

    def stages(self, job_id: int) -> Dict[str, Dict[str, Any]]:
        with self.db() as db:
            rows = db.execute("SELECT * FROM stages WHERE job_id=?", (job_id,)).fetchall()
        return {r["stage_id"]: dict(r) for r in rows}

    def update_stage(self, job_id: int, stage_id: str, **fields: Any) -> None:
        self.stage(job_id, stage_id)
        with self.db() as db:
            db.execute(f"UPDATE stages SET {','.join(k + '=?' for k in fields)} WHERE job_id=? AND stage_id=?",
                       (*fields.values(), job_id, stage_id))

    # -- small things -------------------------------------------------------
    def seen(self, path: str) -> str:
        with self.db() as db:
            row = db.execute("SELECT signature FROM seen WHERE path=?", (path,)).fetchone()
        return row["signature"] if row else ""

    def mark_seen(self, path: str, signature: str) -> None:
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO seen VALUES(?,?)", (path, signature))

    def get(self, key: str, default: str = "") -> str:
        with self.db() as db:
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set(self, key: str, value: Any) -> None:
        with self.db() as db:
            db.execute("INSERT OR REPLACE INTO kv VALUES(?,?)", (key, str(value)))

    def log(self, message: str, job_id: Optional[int] = None, level: str = "info") -> None:
        with self.db() as db:
            db.execute("INSERT INTO events(ts,job_id,level,message) VALUES(?,?,?,?)",
                       (time.time(), job_id, level, message))
            db.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - 5000")

    def events(self, limit: int = 40, job_id: Optional[int] = None) -> List[Dict[str, Any]]:
        where, args = ("WHERE job_id=?", [job_id]) if job_id is not None else ("", [])
        with self.db() as db:
            rows = db.execute(f"SELECT * FROM events {where} ORDER BY id DESC LIMIT ?", (*args, limit)).fetchall()
        return [dict(r) for r in rows]
