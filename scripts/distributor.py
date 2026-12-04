#!/usr/bin/env python3
"""
Distributor-led discovery.

PRH Comics and Lunar Distribution list every #1 the shops can order, with the exact FOC and
in-store dates, creators, price and cover images. This module turns those listings into
candidates for #1s that the solicitation scraper (comicreleases.com) does not carry, after
dropping what is not a new book worth tracking: bundles, merchandise, variant-only or limited
editions, old-year reissues, magazines and collected volumes.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Optional

from deterministic_extractor import ExtractedDebut

# Not a new book: bundles, merchandise, collected/reissued formats, convention or limited editions.
_SKIP_TITLE_RE = re.compile(
    r"\bBUNDLES?\b|\bSTART HERE\b|\(NET\)|\bPIECE\b|\bASST\b|\bASSORT|\bDISPLAY\b|\bPOSTER\b|\bSTANDEE\b|\bSTATUE\b"
    r"|\bMAGAZINE\b|\bEDITION\b|\bUNCIRCULATED\b|\bVOL(?:UME)?\.?\s+(?:\d+|[IVX]+)\b|\bTPB?\b|\bHC\b|\bOMNIBUS\b"
)
_YEAR_RE = re.compile(r"\((\d{4})\)")
_ROLE_RE = re.compile(r"\((W|A|CA|CA/A|A/CA|P|I|C)\)\s*")


def parse_lunar_creators(raw: str) -> dict[str, str]:
    """'(W) A, B (A) C (CA) D' -> {'W': 'A, B', 'A': 'C', 'CA': 'D'}."""
    parts = _ROLE_RE.split(raw or "")
    out: dict[str, str] = {}
    for role, text in zip(parts[1::2], parts[2::2]):
        out.setdefault(role, " ".join(text.split()).strip(" ,"))
    return out


def trackable(entry: dict[str, Any], today: date) -> bool:
    """True for a series that looks like a genuinely new #1 (series, mini-series or one-shot)."""
    listing = entry.get("listing") or {}
    title = str(listing.get("title") or "")
    raw_title = str(entry.get("title") or "")
    if not title or entry.get("reprint") or entry.get("only_later_printings") or not entry.get("instore"):
        return False
    if _SKIP_TITLE_RE.search(title.upper()) or _SKIP_TITLE_RE.search(raw_title.upper()):
        return False
    years = [int(y) for y in _YEAR_RE.findall(raw_title)]
    if any(y < today.year for y in years):
        return False  # '(2021)' / '(2012)' #1s are reissues or bundle items
    # Convention / retailer exclusives list covers B..Z without a Cover A.
    if listing.get("has_letters") and not listing.get("has_cover_a"):
        return False
    return True


def _aliases(key: str, known: set[str]) -> bool:
    """A distributor key matches a known series when equal or one extends the other ('...FLIPBOOK')."""
    if key in known:
        return True
    return any(len(k) >= 8 and (key.startswith(k) or k.startswith(key)) for k in known)


def build_debuts(index: dict[str, dict[str, Any]], known_keys: set[str], today: date) -> list[ExtractedDebut]:
    """ExtractedDebut candidates for distributor-listed #1s whose series key is not in `known_keys`."""
    out: list[ExtractedDebut] = []
    for key, entry in sorted(index.items()):
        if _aliases(key, known_keys) or not trackable(entry, today):
            continue
        listing = entry["listing"]
        lunar = parse_lunar_creators(listing.get("creators", ""))
        writer = lunar.get("W", "")
        artist = lunar.get("A") or lunar.get("CA/A") or lunar.get("A/CA") or ""
        cover_artist = lunar.get("CA") or lunar.get("CA/A") or lunar.get("A/CA") or ""
        creators = listing.get("authors") or ", ".join(x for x in (writer, artist, cover_artist) if x)
        images = entry.get("cover_images") or []
        out.append(
            ExtractedDebut(
                title=listing["title"],
                publisher=listing.get("publisher") or "Independent",
                release_date=entry.get("instore") or "",
                foc_date=entry.get("foc") or "",
                price=float(listing.get("price") or 0) or 4.99,
                writer=writer or "Unknown",
                artist=artist or "Unknown",
                covers=cover_artist or "Cover A",
                creators=creators,
                suggested_variants=[],
                cover_image=images[0]["url"] if images else "",
                cover_images=[i["url"] for i in images],
                ratio=", ".join(sorted(set(re.findall(r"1:\d+", " ".join(entry.get("ratio_variants") or []))),
                                       key=lambda r: int(r.split(":")[1]))),
                blurb_summary="",
                kind="one-shot" if entry.get("one_shot") else "series",
                origin="distributor",
                source_url=listing.get("link", ""),
            )
        )
    return out
