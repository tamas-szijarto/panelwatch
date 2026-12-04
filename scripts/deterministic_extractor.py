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
from html.parser import HTMLParser
from typing import List, Optional
from urllib.parse import urljoin

from pydantic import BaseModel, Field

EXCLUDED_TITLE_RE = re.compile(
    r"\b(?:collect(?:s|ing|ed)?|reprint(?:s|ing)?|volume|vol\.|one-?shot|annual|special|giant-?size|facsimile|reprint|"
    r"(?:2nd|second|3rd|third|4th|fourth|5th|fifth)\s+print(?:ing)?|"
    r"director'?s?\s+cut|tpb|trade\s+paperback|hardcover|hc\b|omnibus|"
    r"compendium|box\s+set|manga|graphic\s+novel)\b",
    re.IGNORECASE,
)
ISSUE_ONE_RE = re.compile(
    r"^(?:\[[^\]]+\]\s*|\d+[.)]\s*)?(?P<series>.+?)\s*(?:#\s*1(?:\b|(?=_))|\(\s*#?\s*1\s*\)|No\.?\s*1\b)(?P<tail>.*)$",
    re.IGNORECASE,
)
PRICE_RE = re.compile(r"\$\s*(\d+(?:\.\d{1,2})?)")
FOC_RE = re.compile(
    r"\b(?:FOC|Final\s+Order\s+Cutoff)(?:\s+Date)?\s*[:\-–]\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
RELEASE_DATE_RE = re.compile(
    r"\b(?:On[\s-]+Sale(?:\s+Date)?|In[\s-]+Stores?(?:\s+Date)?|Release(?:\s+Date)?|Solicited\s+for)\s*[:\-–]\s*([A-Za-z]+\s+\d{1,2},?\s+\d{4}|\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})\b",
    re.IGNORECASE,
)
RATIO_RE = re.compile(r"\b1\s*:\s*(?:10|15|20|25|30|40|50|75|100|150|200|250|500)\b")
UPC17_RE = re.compile(r"\b\d{17}\b")
IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp)(?:[?#].*)?$", re.IGNORECASE)


class ExtractedDebut(BaseModel):
    """Structured representation of a #1 series debut extracted from solicitation text."""

    title: str = Field(
        description="Series title normalized to end with ' #1', e.g., 'Absolute Batman #1'"
    )
    publisher: str = Field(
        description="Normalized publisher name, e.g., Marvel, DC, Image, BOOM!, IDW, Dark Horse, Dynamite, Oni Press, DSTLRY, Mad Cave, Vault"
    )
    release_date: str = Field(
        description="ISO date YYYY-MM-DD if stated in solicitation, otherwise best estimate in YYYY-MM-DD"
    )
    foc_date: str = Field(
        default="",
        description="EXACT Final Order Cutoff (FOC) date in YYYY-MM-DD format ONLY IF EXPLICITLY PRINTED in the solicitation text.",
    )
    price: float = Field(
        default=4.99,
        description="Cover price in USD as float, e.g. 4.99. Default 4.99 if missing.",
    )
    writer: str = Field(description="Writer name(s), comma-separated")
    artist: str = Field(description="Interior artist / penciler name(s), comma-separated")
    covers: str = Field(description="Main cover artist and notable variant artists")
    upc_codes: List[str] = Field(
        default_factory=list,
        description="ALL 17-digit UPC/ISBN numbers listed inside or directly below this comic's solicitation block in exact order",
    )
    variant_upc_pairs: List[str] = Field(
        default_factory=list,
        description="Explicit 'Cover Label => 17-digit UPC' pairs when listed together in the solicitation",
    )
    suggested_variants: List[str] = Field(
        default_factory=list,
        description="Specific standout variants to hunt",
    )
    cover_image: str = Field(default="", description="Primary [IMG_XXX: URL] matching Cover A")
    cover_images: List[str] = Field(default_factory=list, description="ALL [IMG_XXX: URL] URLs")
    image_indices: List[int] = Field(default_factory=list, description="Integer indices XXX")
    ratio: str = Field(default="", description="Incentive ratio variants mentioned, or empty string")
    first_appearance_hint: str = Field(
        default="none", description="First appearance or debut details, or 'none'"
    )
    is_true_series_launch: bool = Field(
        default=True, description="True ONLY for a new ongoing or mini-series #1"
    )
    kind: str = Field(default="series", description="'series' for a new ongoing/limited series, 'one-shot' for a standalone issue")
    creators: str = Field(default="", description="Credits whose roles are unknown (distributor listings)")
    origin: str = Field(default="aggregator", description="'aggregator' (solicitation page) or 'distributor' (PRH / Lunar)")
    source_url: str = Field(default="", description="Where a distributor-listed issue can be looked up")
    blurb_summary: str = Field(default="", description="Concise 1-2 sentence English summary")


class SolicitationPageParser(HTMLParser):
    """Lightweight HTML parser for solicitation pages without importing collect.py."""

    def __init__(self, base_url: str = "https://www.comicreleases.com") -> None:
        super().__init__()
        self.base_url = base_url
        self.links: list[dict[str, str]] = []
        self.images: list[dict[str, str]] = []
        self.images_by_idx: dict[int, dict[str, str]] = {}
        self._seen_img_keys: set[str] = set()
        self._cur_link: Optional[dict[str, str]] = None
        self._text_chunks: list[str] = []
        self._skip_depth = 0
        self._order_counter = 0

    def _upgrade_wp_url(self, url: str) -> str:
        cleaned = re.sub(r"[?&](?:resize|w|h|fit)=[^&]+", "", url).rstrip("?&")
        return re.sub(
            r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)(?:[?#].*)?$)",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )

    def _record_image(self, raw_src: str, alt: str = "") -> None:
        if not raw_src or raw_src.startswith("data:image"):
            return
        full_url = urljoin(self.base_url, raw_src.strip())
        if not IMAGE_EXT_RE.search(full_url):
            return
        hd_url = self._upgrade_wp_url(full_url)
        key = hd_url.lower()
        if key in self._seen_img_keys:
            return
        self._seen_img_keys.add(key)
        self._order_counter += 1
        entry = {"idx": self._order_counter, "src": full_url, "hd_src": hd_url, "alt": alt.strip()}
        self.images.append(entry)
        self.images_by_idx[self._order_counter] = entry
        self._text_chunks.append(f"\n[IMG_{self._order_counter:03d}: {full_url} | ALT: {alt.strip()}]\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_dict = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style", "nav", "footer", "aside"):
            self._skip_depth += 1
            return
        if tag == "a" and self._skip_depth == 0:
            self._cur_link = {"href": attr_dict.get("href", ""), "text": ""}
            self.links.append(self._cur_link)
        if tag in ("img", "source") and self._skip_depth == 0:
            src = attr_dict.get("data-orig-file") or attr_dict.get("data-src") or attr_dict.get("src") or ""
            self._record_image(src, attr_dict.get("alt", ""))
        if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr", "figure", "figcaption"):
            self._text_chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._cur_link is not None:
            self._cur_link["text"] += data
        self._text_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "nav", "footer", "aside") and self._skip_depth > 0:
            self._skip_depth -= 1
            return
        if tag == "a":
            self._cur_link = None

    def get_clean_text(self) -> str:
        raw = "".join(self._text_chunks)
        lines = [" ".join(line.split()) for line in raw.splitlines()]
        return "\n".join(line for line in lines if line)


def _sanitize_foc_iso(raw_foc: str) -> str:
    val = (raw_foc or "").strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        return ""
    try:
        date.fromisoformat(val)
        return val
    except ValueError:
        return ""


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
    # Post title/URL are authoritative; block text is only a fallback, and
    # needles must match whole words (so "awa" does not match "await").
    slug_aliases = [("dc", "DC"), ("image", "Image"), ("boom", "BOOM!"), ("titan", "Titan")]
    for hay, needles in (
        (f"{post_title} {post_url}".lower(), known + slug_aliases),
        (block_text[:400].lower(), known),
    ):
        for needle, label in needles:
            pattern = "(?<![a-z0-9])" + r"[\s-]+".join(map(re.escape, needle.split())) + "(?![a-z0-9])"
            if re.search(pattern, hay):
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
        rf"(?:^|\n|\s)(?:{joined})\s*[:\-–]\s*(.+?)(?=\n|\b(?:Writer\(s\)|Writers?|Artist\(s\)|Artists?|Penciler|Cover\(s\)|Covers?|Variant\s+Covers?|Price|On\s+Sale|FOC|UPC|ISBN)\b|$)",
        block,
        re.IGNORECASE,
    )
    return " ".join(m.group(1).split()).strip(" ;,") if m else ""


def _infer_month_fallback_date(post_title: str, post_url: str, win_start: date) -> date:
    hay = f"{post_title} {post_url}".lower()
    m_ym = re.search(r"/(\d{4})/(\d{4})-(\d{2})/", hay)
    if m_ym:
        yr, mo = int(m_ym.group(2)), int(m_ym.group(3))
        if 1 <= mo <= 12:
            try:
                return date(yr, mo, 15)
            except ValueError:
                pass
    for m_name, m_num in MONTH_MAP.items():
        if m_name in hay:
            m_yr = re.search(rf"{m_name}[\s\-]+(\d{{4}})", hay)
            yr = int(m_yr.group(1)) if m_yr else (win_start.year + (1 if m_num < win_start.month else 0))
            try:
                return date(yr, m_num, 15)
            except ValueError:
                pass
    return win_start


FIELD_LINE_RE = re.compile(
    r"^(?:Writer|Artist|Penciler|Cover\s+Artist|Cover|Written)\b", re.IGNORECASE
)
COVER_BY_RE = re.compile(r"^COVER\s+([A-Z])\s+BY\s+(.+)$", re.IGNORECASE)
ONE_SHOT_RE = re.compile(r"\bone[\s-]?shot\b", re.IGNORECASE)
# A one-shot is recognised by its format line ("32 PGS./ONE-SHOT/Rated T"), a "(ONE-SHOT)" tag or a
# line saying just "ONE-SHOT". A prose mention ("the follow-up to the one-shot") is not enough.
ONE_SHOT_FORMAT_RE = re.compile(
    r"\bPGS\.?\s*/\s*one[\s-]?shot\b|\(\s*one[\s-]?shot\s*\)|^\s*one[\s-]?shot\s*$", re.IGNORECASE
)


SCHEDULE_HEADER_RE = re.compile(
    r"^FOC\s+(\d{1,2}/\d{1,2}/\d{2,4})\s*,\s*ON[\s-]*SALE\s+(\d{1,2}/\d{1,2}/\d{2,4})\s*$",
    re.IGNORECASE,
)


def _parse_release_schedule(lines: list[str], fallback: date) -> tuple[dict[str, tuple[str, str]], set[int]]:
    """
    Parses publisher release-schedule lists ("FOC 12/07/26, ON-SALE 01/13/27" followed by
    one title per line). Returns {normalized title: (foc_iso, on_sale_iso)} and the line
    indexes belonging to the schedule, so they are not mistaken for solicitation entries.
    """
    sched: dict[str, tuple[str, str]] = {}
    sched_lines: set[int] = set()
    cur: Optional[tuple[str, str]] = None
    for i, ln in enumerate(lines):
        s = ln.strip()
        m = SCHEDULE_HEADER_RE.match(s)
        if m:
            cur = (_parse_loose_date(m.group(1), fallback), _parse_loose_date(m.group(2), fallback))
            sched_lines.add(i)
            continue
        if cur is None:
            continue
        if s.startswith("[IMG_") or len(s) > 100 or not re.search(r"#\s*\d", s):
            cur = None
            continue
        sched_lines.add(i)
        sched[_title_key(s)] = cur
    return sched, sched_lines


def _title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9#]+", "", title.lower().replace("–", "-").replace("—", "-"))


def _issue_header_indexes(lines: list[str]) -> list[int]:
    """Lines that open any solicitation entry (title line followed by Writer/Artist fields)."""
    out: list[int] = []
    for i, ln in enumerate(lines):
        s = ln.strip()
        if not s or len(s) > 140 or s.startswith("[IMG_") or FIELD_LINE_RE.match(s):
            continue
        if i + 1 < len(lines) and FIELD_LINE_RE.match(lines[i + 1].strip()):
            out.append(i)
    return out


def _normalize_series_title(raw_line: str) -> str:
    """Normalizes a matched #1 solicitation line into 'Series Title #1'."""
    m = ISSUE_ONE_RE.match(raw_line.strip())
    if not m:
        return ""
    series = " ".join((m.group("series") or "").split()).strip(" :\\-–—|•")
    tail = (m.group("tail") or "").strip()
    if re.match(
        r"^(?:[\s\-–—:|]*(?:cover\s+[a-z0-9]+|1:\d+|variant|foil|virgin|sketch|incentive))\b",
        tail,
        re.IGNORECASE,
    ):
        return ""
    if len(series) < 2:
        return ""
    return f"{series} #1"


def extract_debuts_deterministically(
    post_url: str,
    post_title: str,
    clean_text: str,
    parser: object,
    win_start: date,
    win_end: date,
) -> list[ExtractedDebut]:
    """
    Purely deterministic parser that identifies #1 series launches from solicitation blocks.
    Does not call any AI model.
    """
    _ = (parser, win_end)
    if not clean_text or len(clean_text) < 120:
        return []

    lines = clean_text.splitlines()
    candidate_starts: list[tuple[int, str]] = []
    fallback_dt = _infer_month_fallback_date(post_title, post_url, win_start)
    schedule, schedule_lines = _parse_release_schedule(lines, fallback_dt)

    for idx, line in enumerate(lines):
        if idx in schedule_lines:
            continue
        s = line.strip()
        if len(s) > 140 or len(s) < 4:
            continue
        if s.startswith("[IMG_"):
            continue
        if EXCLUDED_TITLE_RE.search(s):
            continue
        norm_title = _normalize_series_title(s)
        if not norm_title:
            continue
        candidate_starts.append((idx, norm_title))

    if not candidate_starts:
        return []

    debuts: list[ExtractedDebut] = []
    seen_titles: set[str] = set()

    header_idxs = _issue_header_indexes(lines)

    for pos_i, (start_idx, norm_title) in enumerate(candidate_starts):
        # A block ends at the next entry of ANY kind (not only the next #1), otherwise
        # text, writers and cover images of neighbouring non-#1 books leak into this one.
        next_starts = [candidate_starts[pos_i + 1][0]] if pos_i + 1 < len(candidate_starts) else []
        next_starts += [h for h in header_idxs if h > start_idx]
        next_starts += [h for h in schedule_lines if h > start_idx]
        end_idx = min(next_starts) if next_starts else len(lines)
        block_lines = lines[start_idx : min(end_idx, start_idx + 90)]
        # Drop a trailing section heading such as "Midnight Universe" that precedes the next entry.
        if len(block_lines) > 1 and len(block_lines[-1].split()) <= 4 and not block_lines[-1].startswith("[IMG_"):
            block_lines = block_lines[:-1]
        block = "\n".join(block_lines)

        is_one_shot = any(ONE_SHOT_FORMAT_RE.search(ln) for ln in block_lines[:12])

        title_key = norm_title.lower()
        if title_key in seen_titles:
            continue

        writer = _extract_field(
            block, ["Writer(s)", "Writers", "Writer", "Written by", "Story", "Script"]
        )
        artist = _extract_field(
            block,
            ["Artist(s)", "Artists", "Artist", "Penciler(s)", "Penciler", "Pencils", "Art", "Illustrations"],
        )
        covers = _extract_field(
            block, ["Cover Artist(s)", "Cover Artists", "Cover Artist", "Cover(s)", "Covers", "Cover"]
        )
        cover_by = [
            (m_cb.group(1).upper(), " ".join(m_cb.group(2).split()))
            for m_cb in (COVER_BY_RE.match(ln.strip()) for ln in block_lines)
            if m_cb
        ]
        variant_raw = _extract_field(block, ["Variant Covers", "Variant Cover", "Variants"])

        # A real solicitation entry carries credits, a price or a UPC; bare title lists don't.
        has_metadata = bool(writer or artist or "$" in block or UPC17_RE.search(block))
        if not has_metadata:
            continue

        seen_titles.add(title_key)
        publisher = _infer_publisher(post_title, post_url, block)

        price_m = PRICE_RE.search(block)
        price = float(price_m.group(1)) if price_m else 4.99

        rel_m = RELEASE_DATE_RE.search(block)
        rel_date = _parse_loose_date(rel_m.group(1), fallback_dt) if rel_m else fallback_dt.isoformat()

        foc_m = FOC_RE.search(block)
        foc_date = _sanitize_foc_iso(_parse_loose_date(foc_m.group(1), fallback_dt)) if foc_m else ""

        # Publisher release schedule gives exact FOC / on-sale dates per title.
        sched_hit = schedule.get(_title_key(norm_title))
        if sched_hit:
            foc_date = foc_date or _sanitize_foc_iso(sched_hit[0])
            if not rel_m:
                rel_date = sched_hit[1]

        upcs = list(dict.fromkeys(UPC17_RE.findall(block)))
        ratios = sorted(set(RATIO_RE.findall(block)), key=lambda r: int(r.split(":")[1]))
        ratio_str = ", ".join(ratios)

        suggested_variants = (
            [
                v.strip(" ;,•-")
                for v in re.split(r"\s*;\s*|\s*\|\s*|(?=\b1:\d+\b)", variant_raw)
                if len(v.strip(" ;,•-")) >= 3
            ][:8]
            if variant_raw
            else []
        )

        if cover_by:
            cover_variants = [f"Cover {letter}: {who}" for letter, who in cover_by]
            # Incentive-ratio covers are the ones worth hunting: list them first.
            cover_variants.sort(key=lambda v: 0 if RATIO_RE.search(v) else 1)
            suggested_variants = (suggested_variants + cover_variants)[:8]
            covers = "; ".join(x for x in [covers] + [who for _, who in cover_by] if x)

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
                kind="one-shot" if is_one_shot else "series",
                blurb_summary=blurb_summary,
            )
        )

    return debuts