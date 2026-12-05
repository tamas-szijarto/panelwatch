"""Plans, entitlements and server-side data redaction.

This is the single source of truth for what each plan includes. The browser only mirrors the `features`
dict it receives from /api/me for UI purposes; the data itself is stripped here, before it leaves the server.

  free   shows only issue titles, no filters
  basic  1.99/month: everything except favorites and FOC (final order cutoff) data
  pro    2.99/month: everything, personal profile, favorites and alerts (on the page and by e-mail)
"""

from __future__ import annotations

import copy
import datetime as dt
from typing import Any, Optional

PLANS = ("free", "basic", "pro")
RANK = {p: i for i, p in enumerate(PLANS)}

PRICES = {"basic": 1.99, "pro": 2.99}  # per month, shown in the UI; the real charge comes from the Stripe Price

# Stripe subscription statuses that keep the paid plan. `past_due` is a grace period while Stripe retries the card.
ACTIVE_STATUSES = {"active", "trialing", "past_due"}

FEATURES: dict[str, dict[str, bool]] = {
    "free": dict(details=False, filters=False, picks=False, trends=False, foc=False, favorites=False, profile=False, alerts=False),
    "basic": dict(details=True, filters=True, picks=True, trends=True, foc=False, favorites=False, profile=False, alerts=False),
    "pro": dict(details=True, filters=True, picks=True, trends=True, foc=True, favorites=True, profile=True, alerts=True),
}


def normalize_plan(plan: Optional[str]) -> str:
    return plan if plan in RANK else "free"


def features_for(plan: str) -> dict[str, bool]:
    return dict(FEATURES[normalize_plan(plan)])


def allows(plan: str, feature: str) -> bool:
    return bool(FEATURES[normalize_plan(plan)].get(feature, False))


def at_least(plan: str, minimum: str) -> bool:
    return RANK[normalize_plan(plan)] >= RANK[minimum]


# ---- Data redaction -------------------------------------------------------------------------------------------

FREE_COMIC_KEYS = ("id", "title")


def _strip_foc(comic: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in comic.items() if not k.startswith("foc_") and k != "foc"}
    lp = out.get("later_printings")
    if isinstance(lp, list):
        out["later_printings"] = [
            {k: v for k, v in p.items() if not k.startswith("foc")} if isinstance(p, dict) else p for p in lp
        ]
    return out


def _foc_passed(comic: dict[str, Any], today: dt.date) -> bool:
    raw = comic.get("foc_date")
    if not isinstance(raw, str):
        return False
    try:
        return dt.date.fromisoformat(raw[:10]) < today
    except ValueError:
        return False


def redact_dataset(data: dict[str, Any], plan: str, today: Optional[dt.date] = None) -> dict[str, Any]:
    """Returns a copy of the releases dataset containing only what `plan` is entitled to.

    Issues whose FOC has passed are dropped for every plan (the same rule the UI always applied); this is decided
    on the full data first, so Basic users (who never see FOC dates) do not get stale issues either.
    """
    plan = normalize_plan(plan)
    today = today or dt.datetime.now(dt.timezone.utc).date()
    comics = [c for c in data.get("comics", []) if isinstance(c, dict) and not _foc_passed(c, today)]

    meta = {k: data[k] for k in ("schemaVersion", "updatedAt", "windowStart", "windowEnd", "note") if k in data}
    meta["totalCount"] = len(comics)
    meta["plan"] = plan

    if plan == "free":
        meta["comics"] = [{k: c[k] for k in FREE_COMIC_KEYS if k in c} for c in comics]
        return meta

    out = copy.deepcopy({k: v for k, v in data.items() if k != "comics"})
    out.update(meta)
    if plan == "basic":
        for k in [k for k in out if k.startswith("foc")]:  # focWarnDays, focWarnings, focExpiredRemovedCount
            del out[k]
        out["comics"] = [_strip_foc(copy.deepcopy(c)) for c in comics]
        picks = out.get("picks")
        if isinstance(picks, dict):  # keep only picks that still point at a listed issue
            listed = {c["id"] for c in out["comics"] if "id" in c}
            out["picks"] = {k: v for k, v in picks.items() if isinstance(v, dict) and v.get("id") in listed}
    else:
        out["comics"] = copy.deepcopy(comics)
        if isinstance(out.get("picks"), dict):
            listed = {c["id"] for c in comics if "id" in c}
            out["picks"] = {k: v for k, v in out["picks"].items() if isinstance(v, dict) and v.get("id") in listed}
    return out


# ---- Scores used by alert thresholds --------------------------------------------------------------------------

ART_WEIGHT = 1.5  # same weighting as scripts/picks.py


def _num(comic: dict[str, Any], key: str) -> float:
    try:
        return float(comic.get(key) or 0)
    except (TypeError, ValueError):
        return 0.0


def overall_10(comic: dict[str, Any]) -> float:
    """Overall score on the familiar 1-10 scale: weighted average of hype, invest and art (art counts 1.5x).

    Issues analysed before the art score existed are averaged over hype and invest only.
    """
    hype, invest, art = _num(comic, "hype"), _num(comic, "invest"), _num(comic, "art")
    if art > 0:
        return round((hype + invest + ART_WEIGHT * art) / (2 + ART_WEIGHT), 2)
    return round((hype + invest) / 2, 2)


def metric(comic: dict[str, Any], kind: str) -> float:
    return overall_10(comic) if kind == "overall" else _num(comic, kind)
