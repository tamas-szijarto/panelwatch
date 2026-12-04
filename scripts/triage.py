#!/usr/bin/env python3
"""
Fast pre-screening of #1 candidates with the Gemini Decisions API (gemini-decision-1).

Decision 1 returns calibrated probabilities with zero output tokens and has a generous free
tier (200 RPM / 10,000 RPD), so every candidate is triaged before the scarce generative
quota (gemini-4-hydrogen: 20 requests/day) is spent:

- new_series: is it a genuinely new book: an ongoing / limited series or a one-shot (not a reprint ...)?
- key_issue:  does the solicitation announce a first appearance or another key event?
- demand:     expected collector / speculator demand on a 0..4 rubric.

The results order the AI deep dives, drop obvious non-series, and give a better baseline
score when no generative model is available.
"""

from __future__ import annotations

import hashlib
import os
import time
from typing import Any, Optional

DECISION_MODEL = "gemini-decision-1"
DECISION_RPM = 200
MAX_TRIAGE_PER_RUN = int(os.getenv("PANELWATCH_MAX_TRIAGE", "300"))
# Drop a candidate only when Decision 1 is quite sure it is not a new series.
DROP_NEW_SERIES_BELOW = float(os.getenv("PANELWATCH_TRIAGE_DROP", "0.15"))
USE_TRIAGE = os.getenv("PANELWATCH_TRIAGE", "1") != "0"

DEMAND_LEVELS = [
    "Very low: little collector or reader interest expected.",
    "Low: niche audience, modest interest.",
    "Moderate: solid interest typical of a mainstream #1.",
    "High: strong buzz, notable creators, characters or variant demand.",
    "Very high: event-level launch or a likely hot speculator book.",
]

QUESTIONS: dict[str, dict[str, Any]] = {
    "new_series": {
        "type": "noul",
        "instructions": "Is this #1 issue a genuinely new book: the launch of a new ongoing or limited series, or a new standalone one-shot?",
        "criteria": {
            "true_description": "A new ongoing series, a new limited or mini-series, a relaunched title with a new #1 and a new story, or a new standalone one-shot with original content.",
            "false_description": "A reprint, facsimile edition, collected edition, trade paperback, annual, giant-size or anthology reprint.",
        },
    },
    "key_issue": {
        "type": "noul",
        "instructions": "Does the solicitation announce a first appearance of a new character, a new identity or costume, an origin story, or another major key event?",
        "criteria": {
            "true_description": "A first appearance, new character, new identity or costume, origin, or major key event is announced.",
            "false_description": "No new character, first appearance or key event is mentioned.",
        },
    },
    "demand": {
        "type": "score",
        "instructions": "How strong is the likely collector and speculator demand for this #1 issue?",
        "criteria": DEMAND_LEVELS,
    },
}

_last_call = 0.0
_calls = 0
_disabled = False


def triage_input(debut: Any) -> str:
    """Only the fields the questions need (the docs advise against unrelated content)."""
    parts = [
        f"Title: {debut.title}",
        f"Format: {getattr(debut, 'kind', 'series')}",
        f"Publisher: {debut.publisher}",
        f"Writer: {debut.writer}",
        f"Artist: {debut.artist}",
        *([f"Credits: {debut.creators}"] if getattr(debut, "creators", "") and debut.writer == "Unknown" else []),
        f"Covers: {debut.covers}",
        f"Incentive ratio variants: {debut.ratio or 'none'}",
        f"Key / first appearance clue: {debut.first_appearance_hint}",
        f"Solicitation text: {debut.blurb_summary}",
    ]
    return "\n".join(p[:600] for p in parts)


def input_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _answer_value(answer: Any, field: str) -> Optional[float]:
    val = getattr(answer, field, None)
    if val is None and isinstance(answer, dict):
        val = answer.get(field)
    return float(val) if val is not None else None


def triage_debut(client: Any, debut: Any, cached: Optional[dict] = None) -> Optional[dict]:
    """
    Returns {"new_series", "key_issue", "demand", "hash", "model"} or None when the Decisions
    API is unavailable. Reuses `cached` when the input text is unchanged. Never raises.
    """
    global _last_call, _calls, _disabled
    text = triage_input(debut)
    h = input_hash(text)
    if isinstance(cached, dict) and cached.get("hash") == h and cached.get("model") == DECISION_MODEL:
        return cached
    if client is None or _disabled or not USE_TRIAGE or _calls >= MAX_TRIAGE_PER_RUN:
        return None
    wait = _last_call + 60.0 / DECISION_RPM + 0.05 - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()
    _calls += 1
    try:
        result = client.decisions.create(model=DECISION_MODEL, input=text, questions=QUESTIONS)
        answers = result.answers
        out = {
            "new_series": round(_answer_value(answers["new_series"], "noul"), 3),
            "key_issue": round(_answer_value(answers["key_issue"], "noul"), 3),
            "demand": round(_answer_value(answers["demand"], "score"), 2),
            "hash": h,
            "model": DECISION_MODEL,
        }
        return out
    except Exception as exc:
        err = str(exc)
        if "429" in err or "404" in err or "403" in err or "PERMISSION" in err:
            _disabled = True
            print(f"[Triage] {DECISION_MODEL} disabled for this run ({err[:80]}).")
        else:
            print(f"[Triage] {debut.title}: {err[:80]}")
        return None


def priority_bonus(triage: Optional[dict]) -> float:
    """Extra sort weight for the AI queue: demand (0..4) and key-issue probability."""
    if not triage:
        return 0.0
    return 1.5 * float(triage.get("demand") or 0) + 2.0 * float(triage.get("key_issue") or 0)


def is_probably_not_new_series(triage: Optional[dict]) -> bool:
    return bool(triage) and float(triage.get("new_series", 1.0)) <= DROP_NEW_SERIES_BELOW


def baseline_scores(triage: Optional[dict], hype: int, invest: int) -> tuple[int, int]:
    """Blends the deterministic baseline with Decision 1 demand / key signals."""
    if not triage:
        return hype, invest
    demand = float(triage.get("demand") or 0)  # 0..4
    key = float(triage.get("key_issue") or 0)
    hype_t = round(2 + demand * 2)  # 2..10
    invest_t = round(2 + demand * 1.6 + key * 2)
    clamp = lambda v: max(1, min(10, v))  # noqa: E731
    return clamp(round((hype + hype_t) / 2)), clamp(round((invest + invest_t) / 2))


def stats() -> dict[str, int]:
    return {"calls": _calls, "disabled": int(_disabled)}
