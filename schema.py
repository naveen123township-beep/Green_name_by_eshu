# schema.py — SQLite schema + compatibility shim for cli.py & ui_server.py
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class AccountConfig:
    uid: str = ""
    password: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)


@dataclass
class LaunchConfig:
    map_code: str = ""
    rejoin_delay: float = 3.0
    max_matches: int = 600
    lifetime: float = 0.0
    selected_uids: List[str] = field(default_factory=list)
    extra: Dict[str, Any] = field(default_factory=dict)


def validate_payload(data: Any) -> Any:
    return data


def normalize_schema(data: Any) -> Any:
    return data


def _add_column_if_missing(db: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    cols = {row[1] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def deduplicate_accounts(db: sqlite3.Connection, user_id: Optional[int] = None) -> int:
    if user_id is None:
        cur = db.execute(
            """
            DELETE FROM bot_accounts
            WHERE id NOT IN (
                SELECT MIN(id)
                FROM bot_accounts
                GROUP BY user_id, uid
            )
            """
        )
    else:
        cur = db.execute(
            """
            DELETE FROM bot_accounts
            WHERE user_id = ?
              AND id NOT IN (
                  SELECT MIN(id)
                  FROM bot_accounts
                  WHERE user_id = ?
                  GROUP BY uid
              )
            """,
            (user_id, user_id),
        )
    db.commit()
    return cur.rowcount or 0


def ensure_schema(db: sqlite3.Connection, stamp: Optional[str] = None) -> sqlite3.Connection:
    ts = stamp or time.strftime("%Y-%m-%d %H:%M:%S")
    db.executescript(
        """
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'user',
            status TEXT NOT NULL DEFAULT 'approved',
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS bot_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            uid TEXT NOT NULL,
            password TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'idle',
            matches_joined INTEGER NOT NULL DEFAULT 0,
            fail_streak INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS bot_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            level TEXT NOT NULL DEFAULT 'INFO',
            message TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS match_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            map_code TEXT NOT NULL DEFAULT '',
            code_type TEXT NOT NULL DEFAULT 'BR',
            match_time REAL NOT NULL DEFAULT 150,
            delay REAL NOT NULL DEFAULT 3,
            rounds INTEGER NOT NULL DEFAULT 1,
            concurrency INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'idle',
            joined INTEGER NOT NULL DEFAULT 0,
            total_bots INTEGER NOT NULL DEFAULT 0,
            points INTEGER NOT NULL DEFAULT 0,
            likes_sent INTEGER NOT NULL DEFAULT 0,
            started_at TEXT,
            started_epoch REAL,
            stopped_at TEXT,
            error TEXT,
            created_at TEXT
        );
        """
    )

    _add_column_if_missing(db, "bot_accounts", "matches_joined", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(db, "bot_accounts", "fail_streak", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(db, "bot_accounts", "last_error", "TEXT")
    _add_column_if_missing(db, "match_runs", "map_code", "TEXT NOT NULL DEFAULT ''")
    _add_column_if_missing(db, "match_runs", "code_type", "TEXT NOT NULL DEFAULT 'BR'")
    _add_column_if_missing(db, "match_runs", "match_time", "REAL NOT NULL DEFAULT 150")
    _add_column_if_missing(db, "match_runs", "delay", "REAL NOT NULL DEFAULT 3")
    _add_column_if_missing(db, "match_runs", "rounds", "INTEGER NOT NULL DEFAULT 1")
    _add_column_if_missing(db, "match_runs", "concurrency", "INTEGER NOT NULL DEFAULT 1")
    _add_column_if_missing(db, "match_runs", "likes_sent", "INTEGER NOT NULL DEFAULT 0")
    _add_column_if_missing(db, "match_runs", "started_at", "TEXT")
    _add_column_if_missing(db, "match_runs", "started_epoch", "REAL")
    _add_column_if_missing(db, "match_runs", "stopped_at", "TEXT")
    _add_column_if_missing(db, "match_runs", "error", "TEXT")
    _add_column_if_missing(db, "match_runs", "created_at", "TEXT")

    db.execute(
        "INSERT OR IGNORE INTO settings(key, value) VALUES('registration_open', '1')"
    )
    db.execute(
        "UPDATE match_runs SET created_at = COALESCE(created_at, started_at, ?)",
        (ts,),
    )
    deduplicate_accounts(db)
    db.commit()
    return db


def __getattr__(name: str) -> Any:
    def _noop(*args: Any, **kwargs: Any) -> Any:
        return args[0] if args else None
    return _noop
