"""SQLite storage. One connection per request; WAL mode; tiny forward-only migration list."""

from __future__ import annotations

import sqlite3
from pathlib import Path

MIGRATIONS = [
    # 1: accounts, sessions, magic links
    """
    CREATE TABLE users (
        id INTEGER PRIMARY KEY,
        email TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL DEFAULT '',
        plan TEXT NOT NULL DEFAULT 'free',
        sub_status TEXT NOT NULL DEFAULT '',
        stripe_customer_id TEXT,
        stripe_subscription_id TEXT,
        current_period_end INTEGER,
        cancel_at_period_end INTEGER NOT NULL DEFAULT 0,
        stripe_event_ts INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL
    );
    CREATE UNIQUE INDEX users_customer ON users(stripe_customer_id) WHERE stripe_customer_id IS NOT NULL;
    CREATE TABLE login_tokens (
        token_hash TEXT PRIMARY KEY,
        email TEXT NOT NULL,
        expires_at INTEGER NOT NULL,
        used_at INTEGER,
        created_at INTEGER NOT NULL
    );
    CREATE INDEX login_tokens_email ON login_tokens(email, created_at);
    CREATE TABLE sessions (
        token_hash TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        expires_at INTEGER NOT NULL,
        created_at INTEGER NOT NULL
    );
    CREATE INDEX sessions_user ON sessions(user_id);
    CREATE TABLE stripe_events (
        id TEXT PRIMARY KEY,
        received_at INTEGER NOT NULL
    );
    """,
    # 2: Pro profile: favorites and alert rules / events
    """
    CREATE TABLE favorites (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        type TEXT NOT NULL CHECK (type IN ('creators', 'characters')),
        name TEXT NOT NULL,
        name_fold TEXT NOT NULL,
        created_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, type, name_fold)
    );
    CREATE TABLE alert_rules (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        kind TEXT NOT NULL CHECK (kind IN ('favorites', 'hype', 'invest', 'art', 'overall')),
        threshold REAL,
        on_page INTEGER NOT NULL DEFAULT 1,
        email INTEGER NOT NULL DEFAULT 0,
        enabled INTEGER NOT NULL DEFAULT 1,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, kind)
    );
    CREATE TABLE alert_events (
        id INTEGER PRIMARY KEY,
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        comic_id TEXT NOT NULL,
        title TEXT NOT NULL,
        message TEXT NOT NULL,
        baseline INTEGER NOT NULL DEFAULT 0,
        want_page INTEGER NOT NULL DEFAULT 1,
        want_email INTEGER NOT NULL DEFAULT 0,
        created_at INTEGER NOT NULL,
        read_at INTEGER,
        emailed_at INTEGER,
        UNIQUE (user_id, kind, comic_id)
    );
    CREATE INDEX alert_events_user ON alert_events(user_id, created_at);
    """,
    # 3: per-account Interested / Wanted marks (starred, subscribed, want_covers, user_note per issue)
    """
    CREATE TABLE marks (
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        comic_id TEXT NOT NULL,
        data TEXT NOT NULL,
        updated_at INTEGER NOT NULL,
        PRIMARY KEY (user_id, comic_id)
    );
    """,
]


def connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=15, isolation_level=None, check_same_thread=False)  # autocommit; explicit BEGIN where needed
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    return conn


def migrate(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        for version, sql in enumerate(MIGRATIONS, start=1):
            if version <= current:
                continue
            conn.execute("BEGIN")
            try:
                for stmt in [s for s in sql.split(";\n") if s.strip()]:
                    conn.execute(stmt)
                conn.execute(f"PRAGMA user_version = {version}")
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
    finally:
        conn.close()
