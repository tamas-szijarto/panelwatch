"""Passwordless sign-in (e-mail magic link) and cookie sessions."""

from __future__ import annotations

import re
import sqlite3
from typing import Optional

from .config import Settings
from .mailer import Mail
from .security import hash_token, new_token, now

EMAIL_RE = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$")
SESSION_COOKIE = "pw_session"


def normalize_email(raw: str) -> Optional[str]:
    email = (raw or "").strip().lower()
    if len(email) > 254 or not EMAIL_RE.match(email):
        return None
    return email


def request_login(conn: sqlite3.Connection, settings: Settings, mailer, email: str) -> bool:
    """Creates a one-time sign-in link and mails it. Returns False when rate limited (the API still answers 200
    so that the endpoint does not reveal anything about the address)."""
    t = now()
    recent = conn.execute(
        "SELECT COUNT(*) FROM login_tokens WHERE email = ? AND created_at > ?", (email, t - 3600)
    ).fetchone()[0]
    if recent >= settings.login_requests_per_hour:
        return False
    token = new_token()
    conn.execute(
        "INSERT INTO login_tokens (token_hash, email, expires_at, created_at) VALUES (?, ?, ?, ?)",
        (hash_token(token), email, t + settings.login_token_minutes * 60, t),
    )
    # The token travels in the URL fragment: it is never sent to a server by the browser (no logs, no Referer)
    # and mail scanners that prefetch the link do not consume it; the page posts it to /api/auth/verify.
    link = f"{settings.base_url}/#login={token}"
    mailer.send(Mail(
        to=email,
        subject="Your PanelWatch sign-in link",
        text=(
            f"Open this link to sign in to PanelWatch (valid for {settings.login_token_minutes} minutes, one use):\n\n"
            f"{link}\n\nIf you did not ask for this, you can ignore this e-mail."
        ),
    ))
    return True


def verify_login(conn: sqlite3.Connection, settings: Settings, token: str) -> Optional[tuple[str, sqlite3.Row]]:
    """Consumes a magic-link token. Returns (session_token, user) or None."""
    t = now()
    h = hash_token(token or "")
    conn.execute("BEGIN IMMEDIATE")
    try:
        row = conn.execute(
            "SELECT email FROM login_tokens WHERE token_hash = ? AND used_at IS NULL AND expires_at > ?", (h, t)
        ).fetchone()
        if not row:
            conn.execute("ROLLBACK")
            return None
        conn.execute("UPDATE login_tokens SET used_at = ? WHERE token_hash = ?", (t, h))
        email = row["email"]
        conn.execute("INSERT OR IGNORE INTO users (email, created_at) VALUES (?, ?)", (email, t))
        user = conn.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        session = new_token()
        conn.execute(
            "INSERT INTO sessions (token_hash, user_id, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (hash_token(session), user["id"], t + settings.session_days * 86400, t),
        )
        conn.execute("DELETE FROM login_tokens WHERE expires_at < ?", (t - 86400,))
        conn.execute("DELETE FROM sessions WHERE expires_at < ?", (t,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return session, user


def user_for_session(conn: sqlite3.Connection, session_token: Optional[str]) -> Optional[sqlite3.Row]:
    if not session_token:
        return None
    return conn.execute(
        "SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = ? AND s.expires_at > ?",
        (hash_token(session_token), now()),
    ).fetchone()


def end_session(conn: sqlite3.Connection, session_token: Optional[str]) -> None:
    if session_token:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (hash_token(session_token),))
