"""兼容存储层：100% 兼容 ~/.local/state/industry-research/jobs.sqlite 既有 6 张表结构。"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
from pathlib import Path
import re
import sqlite3
from typing import Iterator

DEFAULT_STATE_ROOT = Path.home() / ".local/state/industry-research"
DEFAULT_DB_PATH = DEFAULT_STATE_ROOT / "jobs.sqlite"
DEFAULT_LOCK_PATH = DEFAULT_STATE_ROOT / "worker.lock"

EXPECTED_TABLES: tuple[str, ...] = (
    "delivery_attempt",
    "events",
    "finished",
    "outbox",
    "reports",
    "shot_retry",
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (key TEXT PRIMARY KEY, path TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reports (key TEXT PRIMARY KEY, path TEXT NOT NULL, digest TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS outbox (key TEXT PRIMARY KEY, path TEXT NOT NULL, receipt TEXT);
CREATE TABLE IF NOT EXISTS finished (key TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS shot_retry (key TEXT PRIMARY KEY, attempted_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS delivery_attempt (key TEXT PRIMARY KEY, status TEXT NOT NULL);
"""


def company_key(name: str) -> str:
    """生成公司唯一键（与旧版 worker.py 一致）。"""
    return "company:" + hashlib.sha256(re.sub(r"\s", "", str(name or "")).encode("utf-8")).hexdigest()


def open_database(db_path: Path | str | None = None, *, timeout: float = 8.0) -> sqlite3.Connection:
    """打开并确保 6 表 schema 存在（零破坏性迁移）。"""
    target = Path(db_path).expanduser() if db_path is not None else DEFAULT_DB_PATH
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    db = sqlite3.connect(target, timeout=timeout)
    db.executescript(SCHEMA_SQL)
    return db


@contextmanager
def worker_lock(lock_path: Path | str | None = None) -> Iterator[bool]:
    """非阻塞 worker.lock 文件锁上下文管理器，yield 是否成功获锁。"""
    target = Path(lock_path).expanduser() if lock_path is not None else DEFAULT_LOCK_PATH
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with target.open("a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        try:
            yield acquired
        finally:
            if acquired:
                try:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass


def record_event(db: sqlite3.Connection, key: str, path: Path | str) -> None:
    db.execute("INSERT OR IGNORE INTO events VALUES (?, ?)", (key, str(path)))
    db.commit()


def record_report(db: sqlite3.Connection, key: str, path: Path | str, digest: str) -> None:
    db.execute("INSERT OR REPLACE INTO reports VALUES (?, ?, ?)", (key, str(path), digest))
    db.commit()


def get_report(db: sqlite3.Connection, key: str) -> tuple[str, str] | None:
    row = db.execute("SELECT path, digest FROM reports WHERE key=?", (key,)).fetchone()
    return (str(row[0]), str(row[1])) if row else None


def mark_finished(db: sqlite3.Connection, key: str) -> None:
    db.execute("INSERT OR IGNORE INTO finished VALUES (?)", (key,))
    db.commit()


def record_shot_retry(db: sqlite3.Connection, key: str, attempted_at: float) -> None:
    db.execute("INSERT OR REPLACE INTO shot_retry VALUES (?, ?)", (key, float(attempted_at)))
    db.commit()


def list_pending_shots(db: sqlite3.Connection, limit: int = 5) -> list[tuple[str, str]]:
    rows = db.execute(
        """SELECT events.key, events.path FROM events
           LEFT JOIN shot_retry USING (key)
           WHERE events.key NOT IN (SELECT key FROM finished)
           ORDER BY COALESCE(shot_retry.attempted_at, 0), events.rowid LIMIT ?""",
        (int(limit),),
    ).fetchall()
    return [(str(k), str(p)) for k, p in rows]
