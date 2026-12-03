#!/usr/bin/env python3
"""
Deterministic Solicitation Extractor for PanelWatch
----------------------------------------------------
Extracts true #1 comic book series launches from comicreleases.com solicitation
HTML/text using structured rules and regexes without requiring an LLM call.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Optional

from scripts.collect import ExtractedDebut, PageParser, sanitize_exact_foc_date

EXCLUDED_TITLE_RE = re.compile(
    r"\b(?:one-?shot|annual|special|giant-?size|facsimile|reprint|"
    r"(?:2nd|second|3rd|third|4th|fourth|5th|fifth)\s+print(?:ing)?|"
    r"director'?s?\s+cut|tpb|trade\s+paperback|hardcover|hc\b|omnibus|"
    r"compendium|box\s+set|manga|graphic\s+novel)\b",
    re.IGNORECASE,
)

ISSUE_ONE_RE = re.compile(r"^(?P<series>.+?)\s+#\s*1(?:\s*[:\-–—(].*)?$", re.IGNORECASE)
PRICE_RE = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)")
FOC_RE = re.compile(
    r"\bFOC(?:\s+Date)?\s*[:\-]\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
RELEASE_DATE_RE = re.compile(
    r"\b(?:On\s+Sale|In\s+Stores|Release(?:\s+Date)?)\s*[:\-]\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
RATIO_RE = re.compile(r"\b1\s*:\s*(?:10|15|20|25|30|40|50|75|100|150|200|250|500)\b")
UPC17_RE = re.compile(r"\b\d{17}\b")

MONTH_MAP = {
    "january": 1,
    "february": 2,
    "march": 3,
    "april": 4,
    "may": 5,
    "june": 6,
    "july": 7,
    "august": 8,
    "september": 9,
    "october": 10,
    "november": 11,
    "december": 12,
}


def _infer_publisher(post_title: str, post_url: str, block_text: str) -> str:
    hay = f"{post_title} {post_url} {block_text[:400]}".lower()
    known = [
        ("boom! studios", "BOOM!"),
        ("boom!", "BOOM!"),
        ("dc comics", "DC"),
        ("marvel", "Marvel"),
        ("image comics", "Image"),
        ("dark horse", "Dark Horse"),
        ("idw", "IDW"),
        ("dynamite", "Dynamite"),
        ("oni press", "Oni Press"),
        ("dstlry", "DSTLRY"),
        ("mad cave", "Mad Cave"),
        ("vault", "Vault"),
        ("ablaze", "Ablaze"),
        ("aftershock", "AfterShock"),
        ("awa", "AWA"),
    ]
    for needle, label in known:
        if needle in hay:
            return label
    return "Independent"


def _parse_loose_date(raw: str, fallback_date: date) -> str:
    raw = raw.strip().rstrip(",")
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        return raw
    m_slash = re.fullmatch(r"(\d{1,2})/(\d{1,2})/(\d{2,4})", raw)
    if m_slash:
        mo, dy, yr = int(m_slash.group(1)), int(m_slash.group(2)), int(m_slash.group(3))
        if yr < 100:
            yr += 2000
        try:
            return date(yr, mo, dy).isoformat()
        except ValueError:
            pass
    m_named = re.fullmatch(r"([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{4})", raw)
    if m_named:
        mo = MONTH_MAP.get(m_named.group(1).lower())
        dy, yr = int(m_named.group(2)), int(m_named.group(3))
        if mo:
            try:
                return date(yr, mo, dy).isoformat()
            except ValueError:
                pass
    return fallback_date.isoformat()


def _extract_field(block: str, labels: list[str]) -> str:
    joined = "|".join(re.escape(lbl) for lbl in labels)
    m = re.search(
        rf"\b(?:{joined})\s*[:\-]\s*(.+?)(?=\n|\b(?:Writer\(s\)|Writers?|Artist\(s\)|Artists?|Penciler|Cover\(s\)|Covers?|Variant\s+Covers?|Price|On\s+Sale|FOC|UPC|ISBN)\b|$)",
        block,
        re.IGNORECASE,
    )
    return " ".join(m.group(1).split()).strip(" ;,") if m else ""


def _infer_month_fallback_date(post_title: str, post_url: str, win_start: date) -> date:
    hay = f"{post_title} {post_url}".lower()
    for m_name, m_num in MONTH_MAP.items():
        if m_name in hay:
            m_yr = re.search(rf"{m_name}[\s\-]+(\d{{4}})", hay)
            yr = int(m_yr.group(1)) if m_yr else (win_start.year + (1 if m_num < win_start.month else 0))
            day = min(15, 28)
            try:
                return date(yr, m_num, day)
            except ValueError:
                pass
    return win_start


def extract_debuts_deterministically(
    post_url: str,
    post_title: str,
    clean_text: str,
    parser: PageParser,
    win_start: date,
    win_end: date,
) -> list[ExtractedDebut]:
    """
    Deterministic parser that identifies #1 series launches from solicitation blocks.
    Returns an empty list if the layout does not contain clear #1 blocks so the
    caller can fall back to the LLM extractor.
    """
    if not clean_text or len(clean_text) < 200:
        return []

    lines = clean_text.splitlines()
    candidate_starts: list[tuple[int, str]] = []

    for idx, line in enumerate(lines):
        s = line.strip()
        if len(s) > 120 or len(s) < 4:
            continue
        if s.startswith("[IMG_"):
            continue
        m = ISSUE_ONE_RE.match(s)
        if not m:
            continue
        if EXCLUDED_TITLE_RE.search(s):
            continue
        series_clean = " ".join(m.group("series").split())
        if len(series_clean) < 2:
            continue
        candidate_starts.append((idx, f"{series_clean} #1"))

    if not candidate_starts:
        return []

    fallback_dt = _infer_month_fallback_date(post_title, post_url, win_start)
    debuts: list[ExtractedDebut] = []
    seen_titles: set[str] = set()

    for pos_i, (start_idx, norm_title) in enumerate(candidate_starts):
        end_idx = candidate_starts[pos_i + 1][0] if pos_i + 1 < len(candidate_starts) else len(lines)
        block = "\n".join(lines[start_idx : min(end_idx, start_idx + 80)])

        title_key = norm_title.lower()
        if title_key in seen_titles:
            continue

        writer = _extract_field(block, ["Writer(s)", "Writers", "Writer", "Written by"])
        artist = _extract_field(
            block, ["Artist(s)", "Artists", "Artist", "Penciler(s)", "Penciler", "Art"]
        )
        covers = _extract_field(block, ["Cover(s)", "Covers", "Cover"])
        variant_raw = _extract_field(block, ["Variant Covers", "Variant Cover", "Variants"])

        if not writer and not artist and not covers and "$" not in block:
            continue

        seen_titles.add(title_key)
        publisher = _infer_publisher(post_title, post_url, block)

        price_m = PRICE_RE.search(block)
        price = float(price_m.group(1)) if price_m else 4.99

        rel_m = RELEASE_DATE_RE.search(block)
        rel_date = _parse_loose_date(rel_m.group(1), fallback_dt) if rel_m else fallback_dt.isoformat()

        foc_m = FOC_RE.search(block)
        foc_date = sanitize_exact_foc_date(_parse_loose_date(foc_m.group(1), fallback_dt)) if foc_m else ""

        upcs = list(dict.fromkeys(UPC17_RE.findall(block)))
        ratios = sorted(set(RATIO_RE.findall(block)), key=lambda r: int(r.split(":")[1]))
        ratio_str = ", ".join(ratios)

        suggested_variants = [
            v.strip(" ;,•-")
            for v in re.split(r"\s*;\s*|\s*\|\s*|(?=\b1:\d+\b)", variant_raw)
            if len(v.strip(" ;,•-")) >= 3
        ][:8] if variant_raw else []

        img_indices: list[int] = []
        cover_urls: list[str] = []
        for m_img in re.finditer(r"\[IMG_(\d{3}):\s*(https?://[^\s|\]]+)", block):
            img_idx = int(m_img.group(1))
            img_url = m_img.group(2).strip()
            if img_idx not in img_indices:
                img_indices.append(img_idx)
            if img_url not in cover_urls:
                cover_urls.append(img_url)

        first_app_m = re.search(
            r"([^.!?\n]*(?:\b1st\s+appearance\b|\bfirst\s+appearance\b|\bnew\s+(?:foe|villain|hero|character)\b|\borigin\s+revealed\b)[^.!?\n]*[.!?]?)",
            block,
            re.IGNORECASE,
        )
        first_app_hint = " ".join(first_app_m.group(1).split())[:180] if first_app_m else "none"

        prose_lines = [
            ln.strip()
            for ln in block.splitlines()[1:]
            if ln.strip()
            and not ln.strip().startswith("[IMG_")
            and not re.match(
                r"^(?:Writer|Artist|Penciler|Cover|Variant|Price|On\s+Sale|FOC|UPC|ISBN)\b",
                ln.strip(),
                re.IGNORECASE,
            )
            and not UPC17_RE.fullmatch(ln.strip())
        ]
        blurb_summary = " ".join(prose_lines)[:260] or f"{norm_title} solicited from {publisher}."

        debuts.append(
            ExtractedDebut(
                title=norm_title,
                publisher=publisher,
                release_date=rel_date,
                foc_date=foc_date,
                price=price,
                writer=writer or "Unknown",
                artist=artist or "Unknown",
                covers=covers or "Cover A",
                upc_codes=upcs,
                variant_upc_pairs=[],
                suggested_variants=suggested_variants,
                cover_image=cover_urls[0] if cover_urls else "",
                cover_images=cover_urls,
                image_indices=img_indices,
                ratio=ratio_str,
                first_appearance_hint=first_app_hint,
                is_true_series_launch=True,
                blurb_summary=blurb_summary,
            )
        )

    return debuts