#!/usr/bin/env python3
"""
Source health check.

The pipeline depends on scraped pages (comicreleases.com, PRH Comics, Lunar Distribution)
that can change layout without notice; a broken parser then silently returns 0 results.
Each run records per-source counts and compares them with the previous run.
"""

from __future__ import annotations

from typing import Any, Optional

# metric -> (Hungarian label, minimum healthy value when the source is enabled)
METRICS: dict[str, tuple[str, int]] = {
    "solicitation_posts": ("comicreleases.com solicitation posztok", 1),
    "pages_fetched": ("letöltött solicitation oldalak", 1),
    "debuts_extracted": ("kinyert #1 jelöltek", 1),
    "prh_products": ("PRH Comics FOC termékek", 1),
    "lunar_products": ("Lunar Distribution FOC termékek", 1),
}
DROP_RATIO = 0.3  # warn when a metric falls below 30% of the previous run


def evaluate(stats: dict[str, Optional[int]], previous: Optional[dict[str, Any]]) -> list[dict[str, Any]]:
    """Returns problems: [{"metric", "level": "fail"|"warn", "message"}]. Disabled sources (None) are skipped."""
    prev_stats = (previous or {}).get("stats") or {}
    problems: list[dict[str, Any]] = []
    for metric, (label, minimum) in METRICS.items():
        value = stats.get(metric)
        if value is None:
            continue
        before = prev_stats.get(metric)
        if value < minimum:
            problems.append(
                {"metric": metric, "level": "fail", "message": f"{label}: {value} (valószínűleg megváltozott az oldal vagy elérhetetlen)"}
            )
        elif isinstance(before, int) and before >= 10 and value < before * DROP_RATIO:
            problems.append(
                {"metric": metric, "level": "warn", "message": f"{label}: {value} (előző futás: {before}) – erős visszaesés"}
            )
    return problems


def alert_lines(problems: list[dict[str, Any]]) -> list[str]:
    if not problems:
        return []
    return ["⚠️ PanelWatch forrás-ellenőrzés:"] + [
        f"• {'HIBA' if p['level'] == 'fail' else 'Figyelem'}: {p['message']}" for p in problems
    ]
