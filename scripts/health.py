#!/usr/bin/env python3
"""
Source health check.

The pipeline depends on scraped pages (comicreleases.com, PRH Comics, Lunar Distribution)
that can change layout without notice; a broken parser then silently returns 0 results.
Each run records per-source counts and compares them with the previous run.
"""

from __future__ import annotations

from typing import Any, Optional

# metric -> (label, minimum healthy value when the source is enabled)
METRICS: dict[str, tuple[str, int]] = {
    "solicitation_posts": ("comicreleases.com solicitation posts", 1),
    "pages_fetched": ("solicitation pages fetched", 1),
    "debuts_extracted": ("#1 candidates extracted", 1),
    "prh_products": ("PRH Comics FOC products", 1),
    "lunar_products": ("Lunar Distribution FOC products", 1),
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
                {"metric": metric, "level": "fail", "message": f"{label}: {value} (the page probably changed or is unreachable)"}
            )
        elif isinstance(before, int) and before >= 10 and value < before * DROP_RATIO:
            problems.append(
                {"metric": metric, "level": "warn", "message": f"{label}: {value} (previous run: {before}) – sharp drop"}
            )
    return problems


def alert_lines(problems: list[dict[str, Any]]) -> list[str]:
    if not problems:
        return []
    return ["⚠️ PanelWatch source check:"] + [
        f"• {'HIBA' if p['level'] == 'fail' else 'Figyelem'}: {p['message']}" for p in problems
    ]
