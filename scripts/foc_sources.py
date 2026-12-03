#!/usr/bin/env python3
"""
Distributor FOC (Final Order Cutoff) sources for PanelWatch.

Lunar Distribution (DC, Image, Vault, Mad Cave, Titan and many indies) publishes its
weekly FOC product lists publicly at https://www.lunardistribution.com/?foc=MM/DD/YYYY.
Every product tile carries the exact distributor FOC and in-store date, which is more
reliable than the publisher solicitation (dates often shift after solicitation).

Penguin Random House Comics (Marvel, BOOM!, Dark Horse, IDW, Oni...) loads its FOC title
lists through an authenticated retailer API, so it is not scraped; Marvel's FOC dates come
from the publisher's own release schedule in the solicitation post instead.
"""

from __future__ import annotations

import html
import re
import time
from datetime import date, timedelta
from html.parser import HTMLParser
from typing import Callable, Optional

LUNAR_BASE = "https://www.lunardistribution.com/"
LUNAR_SOURCE = "Lunar Distribution"

_ISSUE_ONE_RE = re.compile(r"^(?P<series>.+?)\s*#\s*1(?!\d)(?P<rest>.*)$")
_RATIO_RE = re.compile(r"\b(?:INC\s+)?1\s*:\s*(\d{2,4})\b")
# Retailer-only products, signed/graded exclusives and multi-issue packs are not covers.
_ONE_SHOT_RE = re.compile(r"\bONE[\s-]?SHOT\b")
_REPRINT_RE = re.compile(r"\b(?:FACSIMILE|REPRINT|\d+(?:ND|RD|TH)\s+PTG|PRINTING)\b")
_SKIP_RE = re.compile(r"\b(?:BUNDLE|PACK|SIGNED|CGC|REMARK|DF\s|BLIND\s+BAG|SET)\b")


def series_key(title: str) -> Optional[str]:
    """
    Normalizes a #1 title to a match key: 'The Swamp Thing: Hallowed Ground #1' and
    'SWAMP THING HALLOWED GROUND #1 (OF 6) CVR A ...' both become 'SWAMPTHINGHALLOWEDGROUND'.
    Returns None for titles that are not a #1 issue.
    """
    t = html.unescape(title or "").upper().replace("’", "'")
    m = _ISSUE_ONE_RE.match(t.strip())
    if not m:
        return None
    key = re.sub(r"[^A-Z0-9]+", "", m.group("series"))
    if key.startswith("THE"):
        key = key[3:]
    return key or None


def _us_date(raw: str) -> str:
    m = re.match(r"\s*(\d{1,2})/(\d{1,2})/(\d{4})", raw or "")
    if not m:
        return ""
    try:
        return date(int(m.group(3)), int(m.group(1)), int(m.group(2))).isoformat()
    except ValueError:
        return ""


class _LunarProductParser(HTMLParser):
    """Collects the data-* attributes of every Lunar product tile."""

    def __init__(self) -> None:
        super().__init__()
        self.products: list[dict[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        if tag != "div":
            return
        a = {k: (v or "") for k, v in attrs}
        if "productdetail" not in a.get("class", "") or not a.get("data-title"):
            return
        self.products.append(
            {
                "title": a.get("data-title", "").strip(),
                "foc": _us_date(a.get("data-foc", "")),
                "instore": _us_date(a.get("data-instore", "")),
                "code": a.get("data-code", ""),
            }
        )


def parse_lunar_products(page_html: str) -> list[dict[str, str]]:
    parser = _LunarProductParser()
    parser.feed(page_html)
    return parser.products


def _cover_label(rest: str) -> str:
    """'(OF 5) CVR I INC 1:25 RAFAEL ALBUQUERQUE CARD STOCK VAR' -> 'CVR I INC 1:25 RAFAEL ...'"""
    rest = re.sub(r"\((?:OF\s+\d+|MR|NET|RES)\)", "", rest).strip(" -")
    return " ".join(rest.split())


def build_foc_index(products: list[dict[str, str]]) -> dict[str, dict]:
    """
    Groups #1 products by series key. FOC / in-store use the main (CVR A) product when
    present, otherwise the most common value. Ratio variants are listed, rarest first.
    """
    grouped: dict[str, list[dict[str, str]]] = {}
    for p in products:
        title_u = html.unescape(p["title"]).upper()
        if _SKIP_RE.search(title_u) or not p["foc"]:
            continue
        key = series_key(title_u)
        if key:
            grouped.setdefault(key, []).append({**p, "title": title_u})

    index: dict[str, dict] = {}
    for key, items in grouped.items():
        main = next((i for i in items if re.search(r"\bCVR\s+A\b", i["title"])), None)

        def _mode(field: str) -> str:
            vals = [i[field] for i in items if i[field]]
            return max(set(vals), key=vals.count) if vals else ""

        foc = (main or {}).get("foc") or _mode("foc")
        instore = (main or {}).get("instore") or _mode("instore")
        variants: list[tuple[int, str]] = []
        seen: set[str] = set()
        for i in items:
            m = _ISSUE_ONE_RE.match(i["title"])
            label = _cover_label(m.group("rest")) if m else ""
            if not label or label in seen or re.search(r"\bCVR\s+A\b", label):
                continue
            seen.add(label)
            r = _RATIO_RE.search(label)
            variants.append((int(r.group(1)) if r else 0, label))
        variants.sort(key=lambda v: -v[0])
        titles = [i["title"] for i in items]
        index[key] = {
            # Distributor classification: a one-shot or a facsimile/reprint is not a new series.
            "one_shot": any(_ONE_SHOT_RE.search(t) for t in titles),
            "reprint": all(_REPRINT_RE.search(t) for t in titles),
            "foc": foc,
            "instore": instore,
            "title": (main or items[0])["title"],
            "variants": [label for _, label in variants],
            "ratio_variants": [label for ratio, label in variants if ratio],
            "source": LUNAR_SOURCE,
        }
    return index


def lunar_foc_mondays(today: date, weeks_back: int = 4, weeks_ahead: int = 12) -> list[date]:
    """FOC weeks to check: a few past weeks (to detect already-expired FOCs) and upcoming ones."""
    this_monday = today - timedelta(days=today.weekday())
    return [this_monday + timedelta(weeks=w) for w in range(-weeks_back, weeks_ahead + 1)]


def fetch_lunar_foc_index(
    today: date,
    fetch: Callable[..., str],
    weeks_back: int = 4,
    weeks_ahead: int = 12,
    pause_s: float = 0.5,
) -> dict[str, dict]:
    """Downloads Lunar's weekly FOC pages and returns {series_key: foc info}. Never raises."""
    products: dict[str, dict[str, str]] = {}
    ok_pages = 0
    for monday in lunar_foc_mondays(today, weeks_back, weeks_ahead):
        url = f"{LUNAR_BASE}?foc={monday.month:02d}/{monday.day:02d}/{monday.year}"
        try:
            for p in parse_lunar_products(fetch(url, timeout=25)):
                products.setdefault(p["code"] or f"{p['title']}|{p['foc']}", p)
            ok_pages += 1
        except Exception as exc:
            print(f"[FOC] Lunar {monday.isoformat()} skipped: {exc}")
        time.sleep(pause_s)
    index = build_foc_index(list(products.values()))
    print(f"[FOC] Lunar Distribution: {ok_pages} weeks read, {len(products)} products, {len(index)} #1 series")
    return index
