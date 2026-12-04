#!/usr/bin/env python3
"""
Deterministic weekly picks (no AI calls).

Three picks are chosen from the already scored issues, each one a different issue:
- overall: best combined profile, with art weighted highest (1.5x),
- art:     best pure art play (art score first, hype as a tie-breaker),
- sleeper: best non-Big-Two / low-print-run candidate by invest + art with modest hype.
"""

from __future__ import annotations

from typing import Any, Optional

ART_WEIGHT = 1.5
BIG_TWO = ("marvel", "dc")
SLEEPER_MAX_HYPE = 7  # a "sleeper" should not already be a consensus hype book


def _n(comic: dict[str, Any], key: str) -> float:
    try:
        return float(comic.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def overall_score(comic: dict[str, Any]) -> float:
    return _n(comic, "hype") + _n(comic, "invest") + ART_WEIGHT * _n(comic, "art")


def _is_big_two(comic: dict[str, Any]) -> bool:
    pub = str(comic.get("publisher") or "").lower()
    return any(pub == k or pub.startswith(k + " ") or pub.startswith(k + "comics") for k in BIG_TWO)


def _is_low_print_run(comic: dict[str, Any]) -> bool:
    tier = str(comic.get("scarcity_tier") or "").lower()
    return "low" in tier or "alacsony" in tier  # "alacsony": runs stored before the English switch


def _pick(candidates: list[dict[str, Any]], key, used: set[str]) -> Optional[dict[str, Any]]:
    pool = [c for c in candidates if c.get("id") and c["id"] not in used]
    # Stable tie-break on id so reruns on identical data give identical picks.
    return max(pool, key=lambda c: (key(c), str(c["id"])), default=None) if pool else None


def _art_txt(comic: dict[str, Any], prefix: str = ", ") -> str:
    """Empty for issues analysed before the art pillar existed (no art value)."""
    return f"{prefix}Art {comic['art']}/10" if comic.get("art") else ""


def _entry(comic: dict[str, Any], reason: str) -> dict[str, Any]:
    return {"id": comic["id"], "title": comic.get("title", ""), "reason": reason}


def weekly_picks(comics: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Returns {"overall": {...}, "art": {...}, "sleeper": {...}}; keys are omitted when no issue qualifies."""
    picks: dict[str, dict[str, Any]] = {}
    used: set[str] = set()

    best = _pick(comics, overall_score, used)
    if best:
        used.add(best["id"])
        picks["overall"] = _entry(
            best,
            f"Strongest overall profile: Hype {best.get('hype')}/10, Invest {best.get('invest')}/10{_art_txt(best)}",
        )

    # No art pick until at least one issue actually has an art score.
    art = _pick([c for c in comics if _n(c, "art") > 0], lambda c: (_n(c, "art"), _n(c, "hype") + _n(c, "invest")), used)
    if art:
        used.add(art["id"])
        picks["art"] = _entry(art, f"Best pure art play: Art {art.get('art')}/10 ({art.get('artist') or '—'})")

    def sleeper_key(c: dict[str, Any]) -> tuple:
        return (
            not _is_big_two(c),
            _is_low_print_run(c),
            _n(c, "hype") <= SLEEPER_MAX_HYPE,
            _n(c, "invest") + _n(c, "art"),
        )

    sleeper = _pick(comics, sleeper_key, used)
    if sleeper:
        used.add(sleeper["id"])
        picks["sleeper"] = _entry(
            sleeper,
            f"Sleeper pick: Invest {sleeper.get('invest')}/10{_art_txt(sleeper)}, {sleeper.get('scarcity_tier') or 'unknown print run'}",
        )
    return picks
