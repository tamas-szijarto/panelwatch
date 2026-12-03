#!/usr/bin/env python3
"""
Weekly history, post-release validation and prediction accuracy for PanelWatch.

data/history.json keeps one compact snapshot per issue per run date (scores, model, FOC,
triage demand), so trends survive manual re-runs and issues stay tracked after release.

Post-release validation: when a distributor (PRH / Lunar) solicits a 2nd/3rd printing of
a #1, the original sold out -- the strongest free, machine-readable demand signal. Issues
released at least VALIDATION_MIN_AGE_DAYS ago are scored against their last pre-release
AI hype score to measure how well PanelWatch predicts demand.
"""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Optional

HISTORY_SCHEMA = 1
MAX_SNAPSHOTS = 26  # ~6 months of weekly runs
KEEP_DAYS_AFTER_RELEASE = 200
VALIDATION_MIN_AGE_DAYS = 60  # 2nd printings are usually solicited within ~2 months


def load_history(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("issues"), dict):
            return data
    except Exception:
        pass
    return {"schema": HISTORY_SCHEMA, "issues": {}}


def save_history(path: Path, history: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(history, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")


def previous_snapshot(history: dict[str, Any], cid: str, today: date) -> Optional[dict]:
    """Latest snapshot from an earlier run date (so same-day re-runs don't reset deltas)."""
    snaps = (history["issues"].get(cid) or {}).get("snapshots") or []
    earlier = [s for s in snaps if s.get("d", "") < today.isoformat()]
    return earlier[-1] if earlier else None


def record_snapshots(history: dict[str, Any], comics: list[dict[str, Any]], today: date) -> None:
    d = today.isoformat()
    for c in comics:
        entry = history["issues"].setdefault(
            c["id"], {"first_seen": d, "snapshots": [], "outcome": None}
        )
        entry.update(
            title=c.get("title", ""),
            publisher=c.get("publisher", ""),
            release_date=c.get("release_date", ""),
            series_key=c.get("series_key", ""),
        )
        snap = {
            "d": d,
            "hype": c.get("hype"),
            "invest": c.get("invest"),
            "model": c.get("analyst_model", ""),
            "foc": c.get("foc_date", ""),
            "demand": (c.get("triage") or {}).get("demand"),
        }
        snaps = [s for s in entry["snapshots"] if s.get("d") != d] + [snap]
        entry["snapshots"] = sorted(snaps, key=lambda s: s["d"])[-MAX_SNAPSHOTS:]


def trend(history: dict[str, Any], cid: str, n: int = 8) -> list[dict[str, Any]]:
    snaps = (history["issues"].get(cid) or {}).get("snapshots") or []
    return [{"d": s["d"], "hype": s.get("hype"), "invest": s.get("invest")} for s in snaps[-n:]]


def prune(history: dict[str, Any], today: date) -> int:
    cutoff = (today - timedelta(days=KEEP_DAYS_AFTER_RELEASE)).isoformat()
    stale = [cid for cid, e in history["issues"].items() if (e.get("release_date") or "9999") < cutoff]
    for cid in stale:
        del history["issues"][cid]
    return len(stale)


def validate_outcomes(history: dict[str, Any], printing_index: dict[str, dict], today: date) -> list[dict]:
    """
    Marks issues whose distributor listing now includes a later printing. Returns the
    newly detected sell-outs (for alerts / logs).
    """
    found: list[dict] = []
    for cid, e in history["issues"].items():
        if e.get("outcome"):
            continue
        hit = printing_index.get(e.get("series_key") or "")
        printings = (hit or {}).get("printings") or []
        if not printings:
            continue
        released = (e.get("release_date") or "9999") <= today.isoformat()
        e["outcome"] = {
            "later_printing": printings[0]["label"],
            "detected": today.isoformat(),
            "source": printings[0].get("source", ""),
            "pre_release": not released,
        }
        found.append({"id": cid, "title": e.get("title"), **e["outcome"]})
    return found


def _last_pre_release_ai_snapshot(e: dict[str, Any]) -> Optional[dict]:
    rel = e.get("release_date") or ""
    ai = [s for s in e.get("snapshots") or [] if s.get("model") and s.get("d", "") <= rel]
    return ai[-1] if ai else None


def accuracy_report(history: dict[str, Any], today: date, min_age_days: int = VALIDATION_MIN_AGE_DAYS) -> dict:
    """
    Sell-out rate (later printing) per predicted hype bucket for issues released at least
    `min_age_days` ago. A good predictor shows a clearly higher rate in the 'high' bucket.
    """
    cutoff = (today - timedelta(days=min_age_days)).isoformat()
    buckets = {"high": [0, 0], "mid": [0, 0], "low": [0, 0]}  # [issues, sold out]
    for e in history["issues"].values():
        if not e.get("release_date") or e["release_date"] > cutoff:
            continue
        snap = _last_pre_release_ai_snapshot(e)
        if not snap or snap.get("hype") is None:
            continue
        hype = int(snap["hype"])
        b = "high" if hype >= 8 else "mid" if hype >= 6 else "low"
        buckets[b][0] += 1
        buckets[b][1] += 1 if e.get("outcome") else 0
    total = sum(v[0] for v in buckets.values())
    rows = {
        k: {"issues": n, "sold_out": s, "rate": round(s / n, 2) if n else None}
        for k, (n, s) in buckets.items()
    }
    note = ""
    if total >= 5:
        parts = [
            f"{k} hype ({'>=8' if k == 'high' else '6-7' if k == 'mid' else '<=5'}): "
            f"{r['sold_out']}/{r['issues']} got a later printing"
            for k, r in rows.items()
            if r["issues"]
        ]
        note = "Calibration from past PanelWatch predictions: " + "; ".join(parts) + "."
    return {"evaluated": total, "buckets": rows, "min_age_days": min_age_days, "calibration_note": note}
