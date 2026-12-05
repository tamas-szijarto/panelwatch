"""Favorite matching and alert evaluation (Pro).

Matching mirrors the browser logic of index.html (favMatch): creators are looked up in the writer / artist / cover
credits, characters in the title, key-issue note, analyst notes and comparable title; accent-insensitive, whole words.
"""

from __future__ import annotations

import datetime as dt
import html
import logging
import re
import sqlite3
import unicodedata
from typing import Any, Iterable, Optional

from .config import Settings
from .mailer import Mail
from .plans import at_least, metric
from .security import now

log = logging.getLogger("panelwatch.alerts")

THRESHOLD_KINDS = ("hype", "invest", "art", "overall")
RULE_KINDS = ("favorites",) + THRESHOLD_KINDS
KIND_LABEL = {"favorites": "Favorite", "hype": "Hype", "invest": "Invest", "art": "Art", "overall": "Overall score"}
EMAIL_RETRY_DAYS = 14


def fold(text: Any) -> str:
    s = unicodedata.normalize("NFKD", str(text or ""))
    return "".join(ch for ch in s if not unicodedata.combining(ch)).lower().strip()


def contains_name(hay: str, name: str) -> bool:
    n = fold(name)
    if not n:
        return False
    return re.search(r"(^|[^a-z0-9])" + re.escape(n) + r"([^a-z0-9]|$)", fold(hay)) is not None


def match_favorites(comic: dict[str, Any], creators: Iterable[str], characters: Iterable[str]) -> list[str]:
    credits = " | ".join(str(x or "") for x in [
        comic.get("writer"), comic.get("artist"), comic.get("creators"), comic.get("covers"), *(comic.get("suggested_variants") or [])
    ])
    story = " | ".join(str(comic.get(k) or "") for k in ("title", "first_appearance", "notes", "comp_title"))
    return [n for n in creators if contains_name(credits, n)] + [n for n in characters if contains_name(story, n)]


# ---- Rules ----------------------------------------------------------------------------------------------------

def get_rules(conn: sqlite3.Connection, user_id: int) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM alert_rules WHERE user_id = ? ORDER BY kind", (user_id,)).fetchall()
    return [
        {"kind": r["kind"], "threshold": r["threshold"], "on_page": bool(r["on_page"]), "email": bool(r["email"]), "enabled": bool(r["enabled"])}
        for r in rows
    ]


def validate_rules(raw: Any) -> list[dict[str, Any]]:
    """Raises ValueError with a user-facing message."""
    if not isinstance(raw, list) or len(raw) > len(RULE_KINDS):
        raise ValueError("rules must be a list")
    seen: set = set()
    out = []
    for r in raw:
        if not isinstance(r, dict) or r.get("kind") not in RULE_KINDS:
            raise ValueError("unknown alert kind")
        kind = r["kind"]
        if kind in seen:
            raise ValueError(f"duplicate rule: {kind}")
        seen.add(kind)
        threshold = None
        if kind in THRESHOLD_KINDS:
            try:
                threshold = float(r.get("threshold"))
            except (TypeError, ValueError):
                raise ValueError(f"{KIND_LABEL[kind]} threshold must be a number from 1 to 10")
            if not (1 <= threshold <= 10):
                raise ValueError(f"{KIND_LABEL[kind]} threshold must be between 1 and 10")
            threshold = round(threshold * 2) / 2  # half-point steps
        out.append({
            "kind": kind, "threshold": threshold,
            "on_page": bool(r.get("on_page", True)), "email": bool(r.get("email", False)), "enabled": bool(r.get("enabled", True)),
        })
    return out


def save_rules(conn: sqlite3.Connection, user_id: int, rules: list[dict[str, Any]], comics: list[dict[str, Any]]) -> None:
    """Replaces the user's rules. Issues that already match the new rules are recorded silently (baseline), so
    switching an alert on never floods the user with the whole catalogue: only later matches notify."""
    t = now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("DELETE FROM alert_rules WHERE user_id = ?", (user_id,))
        for r in rules:
            conn.execute(
                "INSERT INTO alert_rules (user_id, kind, threshold, on_page, email, enabled, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, r["kind"], r["threshold"], int(r["on_page"]), int(r["email"]), int(r["enabled"]), t),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    record_matches(conn, user_id, comics, baseline=True)


def _favorites(conn: sqlite3.Connection, user_id: int) -> tuple:
    rows = conn.execute("SELECT type, name FROM favorites WHERE user_id = ? ORDER BY name_fold", (user_id,)).fetchall()
    return [r["name"] for r in rows if r["type"] == "creators"], [r["name"] for r in rows if r["type"] == "characters"]


def _describe(kind: str, comic: dict[str, Any], matched: list[str], threshold: Optional[float]) -> str:
    if kind == "favorites":
        return "Features your favorite " + ", ".join(matched)
    return f"{KIND_LABEL[kind]} {metric(comic, kind):g}/10 (your threshold: {threshold:g})"


def record_matches(conn: sqlite3.Connection, user_id: int, comics: list[dict[str, Any]], baseline: bool = False) -> int:
    """Stores an alert event per (rule, issue) that matches and has not been recorded before. Returns the new count."""
    rules = [r for r in get_rules(conn, user_id) if r["enabled"]]
    if not rules:
        return 0
    creators, characters = _favorites(conn, user_id)
    t = now()
    created = 0
    for comic in comics:
        cid = comic.get("id")
        if not cid:
            continue
        for rule in rules:
            kind = rule["kind"]
            matched: list[str] = []
            if kind == "favorites":
                if not (creators or characters):
                    continue
                matched = match_favorites(comic, creators, characters)
                if not matched:
                    continue
            else:
                value = metric(comic, kind)
                if value <= 0 or value < float(rule["threshold"]):
                    continue
            cur = conn.execute(
                """INSERT OR IGNORE INTO alert_events
                   (user_id, kind, comic_id, title, message, baseline, want_page, want_email, created_at, read_at, emailed_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (user_id, kind, cid, str(comic.get("title") or "")[:200], _describe(kind, comic, matched, rule["threshold"]),
                 int(baseline), int(rule["on_page"]), int(rule["email"]), t,
                 t if baseline else None, t if baseline else None),
            )
            if not baseline:
                created += cur.rowcount
    return created


# ---- Delivery -------------------------------------------------------------------------------------------------

def _digest(settings: Settings, rows: list) -> Mail:
    n = len(rows)
    noun = "issue" if n == 1 else "issues"
    lines = [f"- {r['title']}: {r['message']} [{KIND_LABEL.get(r['kind'], r['kind'])}]" for r in rows]
    text = (
        f"PanelWatch found {n} new {noun} matching your alerts:\n\n" + "\n".join(lines) +
        f"\n\nOpen PanelWatch: {settings.base_url}/\nChange or turn off alerts: {settings.base_url}/#profile\n"
    )
    items = "".join(f"<li><strong>{html.escape(r['title'])}</strong> &ndash; {html.escape(r['message'])}</li>" for r in rows)
    body = (
        f"<p>PanelWatch found {n} new {noun} matching your alerts:</p><ul>{items}</ul>"
        f"<p><a href=\"{html.escape(settings.base_url)}/\">Open PanelWatch</a> &middot; "
        f"<a href=\"{html.escape(settings.base_url)}/#profile\">Change or turn off alerts</a></p>"
    )
    return Mail(to="", subject=f"PanelWatch alert: {n} new {'match' if n == 1 else 'matches'}", text=text, html=body)


def send_pending_emails(conn: sqlite3.Connection, settings: Settings, mailer) -> int:
    """One digest per Pro user for all not-yet-mailed email alerts. Failed sends stay pending and are retried."""
    since = now() - EMAIL_RETRY_DAYS * 86400
    users = conn.execute(
        """SELECT DISTINCT u.id, u.email, u.plan FROM alert_events e JOIN users u ON u.id = e.user_id
           WHERE e.want_email = 1 AND e.emailed_at IS NULL AND e.baseline = 0 AND e.created_at > ?""",
        (since,),
    ).fetchall()
    sent = 0
    for u in users:
        if not at_least(u["plan"], "pro"):
            continue
        rows = conn.execute(
            """SELECT * FROM alert_events WHERE user_id = ? AND want_email = 1 AND emailed_at IS NULL AND baseline = 0
               AND created_at > ? ORDER BY created_at, id""",
            (u["id"], since),
        ).fetchall()
        mail = _digest(settings, rows)
        mail.to = u["email"]
        try:
            mailer.send(mail)
        except Exception:  # noqa: BLE001 - one bad mailbox must not stop the others
            log.exception("alert e-mail to user %s failed; will retry on the next run", u["id"])
            continue
        marks = ",".join("?" for _ in rows)
        conn.execute(f"UPDATE alert_events SET emailed_at = ? WHERE id IN ({marks})", (now(), *[r["id"] for r in rows]))
        sent += 1
    return sent


def evaluate_all(conn: sqlite3.Connection, settings: Settings, mailer, comics: list[dict[str, Any]]) -> dict:
    """Called after every dataset upload: evaluates all Pro users' rules, then mails the digests."""
    users = conn.execute(
        "SELECT id FROM users WHERE plan = 'pro' AND id IN (SELECT user_id FROM alert_rules WHERE enabled = 1)"
    ).fetchall()
    new_events = 0
    for u in users:
        new_events += record_matches(conn, u["id"], comics)
    emails = send_pending_emails(conn, settings, mailer)
    return {"users": len(users), "new_events": new_events, "emails": emails}


# ---- On-page feed ---------------------------------------------------------------------------------------------

def list_events(conn: sqlite3.Connection, user_id: int, limit: int = 50) -> dict[str, Any]:
    rows = conn.execute(
        """SELECT id, kind, comic_id, title, message, created_at, read_at FROM alert_events
           WHERE user_id = ? AND want_page = 1 AND baseline = 0 ORDER BY created_at DESC, id DESC LIMIT ?""",
        (user_id, limit),
    ).fetchall()
    unread = conn.execute(
        "SELECT COUNT(*) FROM alert_events WHERE user_id = ? AND want_page = 1 AND baseline = 0 AND read_at IS NULL", (user_id,)
    ).fetchone()[0]
    return {
        "unread": unread,
        "events": [
            {"id": r["id"], "kind": r["kind"], "comic_id": r["comic_id"], "title": r["title"], "message": r["message"],
             "created_at": dt.datetime.fromtimestamp(r["created_at"], dt.timezone.utc).isoformat(), "read": r["read_at"] is not None}
            for r in rows
        ],
    }


def mark_read(conn: sqlite3.Connection, user_id: int, ids: Optional[list]) -> None:
    if ids is None:
        conn.execute("UPDATE alert_events SET read_at = ? WHERE user_id = ? AND read_at IS NULL", (now(), user_id))
        return
    ids = [int(i) for i in ids][:200]
    if ids:
        marks = ",".join("?" for _ in ids)
        conn.execute(
            f"UPDATE alert_events SET read_at = ? WHERE user_id = ? AND read_at IS NULL AND id IN ({marks})", (now(), user_id, *ids)
        )
