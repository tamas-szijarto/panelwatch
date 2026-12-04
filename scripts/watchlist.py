#!/usr/bin/env python3
"""
Personal watchlist alerts.

data/watchlist.json (committed in the repo, exported from the web UI) lists favorite
creators, characters and followed issue ids. The weekly run uses it to send personal
notifications: new #1s from favorites, and FOC reminders for followed issues.
Matching mirrors the web UI: accent- and case-insensitive whole-word matching.
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

MAX_ENTRIES = 300
MAX_LEN = 60


def load_watchlist(path: Path) -> dict[str, list[str]]:
    empty: dict[str, list[str]] = {"creators": [], "characters": [], "issues": []}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return empty
    if not isinstance(raw, dict):
        return empty
    out = {}
    for key in empty:
        vals = raw.get(key) if isinstance(raw.get(key), list) else []
        out[key] = [str(v).strip()[:MAX_LEN] for v in vals if isinstance(v, str) and v.strip()][:MAX_ENTRIES]
    return out


def fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode().lower()


def contains_name(hay: str, name: str) -> bool:
    n = fold(name).strip()
    if len(n) < 2:
        return False
    return re.search(rf"(^|[^a-z0-9]){re.escape(n)}([^a-z0-9]|$)", fold(hay)) is not None


def match(comic: dict[str, Any], wl: dict[str, list[str]]) -> dict[str, Any]:
    credits = " | ".join(
        [comic.get("writer", ""), comic.get("artist", ""), comic.get("covers", "")]
        + list(comic.get("suggested_variants") or [])
    )
    story = " | ".join(
        [comic.get("title", ""), comic.get("first_appearance", ""), comic.get("notes", ""), comic.get("comp_title", "")]
    )
    creators = [n for n in wl["creators"] if contains_name(credits, n)]
    characters = [n for n in wl["characters"] if contains_name(story, n)]
    return {
        "creators": creators,
        "characters": characters,
        "followed": comic.get("id") in wl["issues"],
        "any": bool(creators or characters),
    }


def watch_alerts(
    comics: list[dict[str, Any]], wl: dict[str, list[str]], previous_ids: set[str], warn_days: int
) -> dict[str, list[dict[str, Any]]]:
    """New favorite matches (first seen this run) and followed issues with a close FOC."""
    new_favs, foc_due = [], []
    for c in comics:
        m = match(c, wl)
        if m["any"] and c["id"] not in previous_ids:
            new_favs.append({**c, "_why": m["creators"] + m["characters"]})
        days = c.get("foc_days_left")
        if (m["followed"] or m["any"]) and days is not None and 0 <= days <= warn_days:
            foc_due.append(c)
    return {"new_favorites": new_favs, "foc_due": foc_due}


def alert_lines(alerts: dict[str, list[dict[str, Any]]]) -> list[str]:
    lines: list[str] = []
    if alerts["new_favorites"]:
        lines.append("❤ New #1 from your favorites:")
        lines += [
            f"• {c['title']} ({c['publisher']}, {c['release_date']}) – {', '.join(c['_why'])}"
            for c in alerts["new_favorites"][:15]
        ]
    if alerts["foc_due"]:
        if lines:
            lines.append("")
        lines.append("🔔 Followed issue, upcoming FOC:")
        lines += [
            f"• {c['title']} ({c['publisher']}) – FOC {c['foc_date']}, {c['foc_days_left']} days left"
            for c in alerts["foc_due"][:15]
        ]
    return lines
