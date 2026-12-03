#!/usr/bin/env python3
"""
PanelWatch v3.3 — UPC/ISBN + Multi-CDN Cover & Variant Harvester + Frontier AI
-------------------------------------------------------------------------------
1. 17-Digit UPC/ISBN & Variant Harvester: Extracts all 17-digit UPC codes printed
   under each #1 solicitation on comicreleases.com (e.g., 84428401389501011,
   84428401389501021...) and resolves every Cover A + Variant B/C/D/E image
   directly from Penguin Random House Cover CDN (`images1.penguinrandomhouse.com/cover/{upc}`)
   and League of Comic Geeks S3 CDN (`s3.amazonaws.com/comicgeeks/comics/covers/large-{id}.jpg`).
2. Exact-Only FOC Date Extraction (`foc_date`): Extracts Final Order Cutoff dates
   ONLY when explicitly stated in the solicitation text (never estimated).
3. Frontier Skilled Market & Key Analyst (`gemini-4-hydrogen` -> `gemini-3-flash`
   -> `gemini-3.1-flash-lite`) adding Print-Run Scarcity Tiers, Comparable Past
   Sales, and ranked `suggested_variants`.
"""

from __future__ import annotations

import calendar
import hashlib
import itertools
import json
import os
import re
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Literal, Optional
from urllib.parse import quote_plus, urljoin

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "releases.json"
POST_CACHE_PATH = ROOT / "data" / "post_cache.json"

BASE_URL = "https://www.comicreleases.com"
SOLICITATIONS_INDEX = "https://www.comicreleases.com/category/solicitations/"

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

REDDIT_HEADERS = {
    "User-Agent": "linux:panelwatch-comic-tracker:v3.3 (by /u/panelwatch_bot)",
    "Accept": "application/json",
}

LITE_MODELS = [
    os.getenv("GEMINI_EXTRACTOR_MODEL", "gemini-3.5-flash-lite"),
    "gemini-3.1-flash-lite",
]
_lite_cycle = itertools.cycle(LITE_MODELS)

FRONTIER_MODELS = [
    os.getenv("GEMINI_ANALYST_MODEL", "gemini-4-hydrogen"),
    "gemini-3-flash",
    "gemini-3.1-flash-lite",
]

MAX_LATEST_POSTS = int(os.getenv("PANELWATCH_MAX_POSTS", "12"))
DEEP_DIVE_THRESHOLD = int(os.getenv("PANELWATCH_DEEP_DIVE_THRESHOLD", "6"))
MAX_DEEP_DIVE_CANDIDATES = int(os.getenv("PANELWATCH_MAX_DEEP_DIVES", "24"))

IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|webp)(?:[?#].*)?$", re.IGNORECASE)
UPC17_RE = re.compile(r"\b\d{17}\b")


def next_lite_model() -> str:
    return next(_lite_cycle)


def upgrade_wp_image_url(url: str) -> str:
    """Strips WordPress resized thumbnail suffixes (e.g. -300x450.jpg -> .jpg) and Photon resize params."""
    if not url:
        return ""
    cleaned = re.sub(r"[?&](?:resize|w|h|fit)=[^&]+", "", url)
    cleaned = cleaned.rstrip("?&")
    return re.sub(r"-\d{2,4}x\d{2,4}(?=\.(?:jpe?g|png|webp)(?:[?#].*)?$)", "", cleaned, flags=re.IGNORECASE)


def proxy_image_url(url: str) -> str:
    """Returns a hotlink-safe, fast cached thumbnail URL via images.weserv.nl."""
    if not url or not url.startswith("http"):
        return ""
    stripped = re.sub(r"^https?://", "", url)
    return f"https://wsrv.nl/?url={quote_plus(stripped)}&w=480&output=webp"


def verify_image_url_live(url: str, timeout: int = 8, min_bytes: int = 4500) -> bool:
    """
    Verifies that a candidate cover URL returns HTTP 200, an image MIME type,
    and is larger than tiny 'Image Not Available' placeholders (>4.5 KB).
    """
    if not url or not url.startswith("http"):
        return False
    try:
        req = urllib.request.Request(url, headers=HEADERS, method="HEAD")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            clen = int(resp.headers.get("Content-Length") or 0)
            if resp.status == 200 and "image/" in ctype:
                if clen == 0 or clen >= min_bytes:
                    return True
                return False
    except Exception:
        pass
    try:
        req = urllib.request.Request(url, headers={**HEADERS, "Range": "bytes=0-8192"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            body = resp.read()
            return resp.status in (200, 206) and "image/" in ctype and len(body) >= min_bytes
    except Exception:
        return False


def sanitize_exact_foc_date(raw_foc: str) -> str:
    """Allows ONLY strict YYYY-MM-DD dates; strips any estimated or non-ISO strings."""
    if not raw_foc:
        return ""
    val = raw_foc.strip()
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", val):
        return ""
    try:
        date.fromisoformat(val)
        return val
    except ValueError:
        return ""


def call_gemini_resilient(
    client: genai.Client,
    model_candidates: list[str],
    min_pace_sec: float = 2.5,
    max_retries: int = 2,
    **kwargs,
):
    last_exc: Optional[Exception] = None
    for model_name in model_candidates:
        for attempt in range(max_retries):
            try:
                time.sleep(min_pace_sec)
                return client.models.generate_content(model=model_name, **kwargs)
            except Exception as exc:
                last_exc = exc
                err = str(exc)
                if any(
                    code in err
                    for code in (
                        "429",
                        "RESOURCE_EXHAUSTED",
                        "503",
                        "UNAVAILABLE",
                        "500",
                        "502",
                        "504",
                        "overloaded",
                        "high demand",
                        "DEADLINE_EXCEEDED",
                        "timeout",
                    )
                ):
                    wait_sec = 4 * (attempt + 1)
                    print(
                        f"  [Busy {model_name}] Attempt {attempt + 1}/{max_retries} ({err[:85]}); retrying in {wait_sec}s..."
                    )
                    time.sleep(wait_sec)
                    continue
                if "404" in err or "NOT_FOUND" in err or "400" in err:
                    print(f"  [Fallback] {model_name} unavailable, switching model...")
                    break
                raise
        print(f"  [Rotate] Switching past {model_name} -> next model...")
    if last_exc:
        raise last_exc
    raise RuntimeError("All candidate Gemini models failed.")


class PageParser(HTMLParser):
    """Extracts links, any static images, and clean text (preserving 17-digit UPC codes)."""

    def __init__(self, base_url: str = BASE_URL) -> None:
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

    def _pick_best_src_from_attrs(self, attr_dict: dict[str, str]) -> str:
        for key in (
            "data-orig-file",
            "data-large-file",
            "data-full-url",
            "data-lazy-src",
            "data-src",
            "src",
        ):
            val = attr_dict.get(key, "").strip()
            if val and not val.startswith("data:image"):
                return val
        for s_key in ("data-lazy-srcset", "data-srcset", "srcset"):
            srcset = attr_dict.get(s_key, "").strip()
            if srcset:
                candidates = [s.strip().split(" ")[0] for s in srcset.split(",") if s.strip()]
                if candidates:
                    return candidates[-1]
        return ""

    def _record_image(self, raw_src: str, alt: str = "") -> None:
        if not raw_src or raw_src.startswith("data:image"):
            return
        lower = raw_src.lower()
        if any(
            skip in lower
            for skip in (
                "logo",
                "avatar",
                "icon",
                "gravatar",
                "pixel",
                "emoji",
                ".svg",
                "banner",
                "ads",
                "header",
                "footer",
                "share",
                "button",
            )
        ):
            return
        orig_url = urljoin(self.base_url, raw_src.strip())
        if not IMAGE_EXT_RE.search(orig_url):
            return
        hd_url = upgrade_wp_image_url(orig_url)
        dedupe_key = hd_url.lower()
        if dedupe_key in self._seen_img_keys:
            return
        self._seen_img_keys.add(dedupe_key)
        self._order_counter += 1
        entry = {
            "idx": self._order_counter,
            "src": orig_url,
            "hd_src": hd_url,
            "alt": alt.strip(),
            "order": self._order_counter,
        }
        self.images.append(entry)
        self.images_by_idx[self._order_counter] = entry
        self._text_chunks.append(
            f"\n[IMG_{self._order_counter:03d}: {orig_url} | ALT: {alt.strip()}]\n"
        )

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_dict = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style", "nav", "footer", "aside"):
            self._skip_depth += 1
            return

        if tag == "a" and self._skip_depth == 0:
            href = attr_dict.get("href", "")
            self._cur_link = {"href": href, "text": ""}
            self.links.append(self._cur_link)
            if href and IMAGE_EXT_RE.search(href):
                self._record_image(href, attr_dict.get("title", "") or attr_dict.get("aria-label", ""))

        if tag in ("img", "source") and self._skip_depth == 0:
            src = self._pick_best_src_from_attrs(attr_dict)
            self._record_image(src, attr_dict.get("alt", "") or attr_dict.get("title", ""))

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


def fetch_url(url: str, timeout: int = 20, custom_headers: Optional[dict[str, str]] = None) -> str:
    req = urllib.request.Request(url, headers=custom_headers or HEADERS)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", errors="replace")


def window_end_date(today: date, months_ahead: int = 2) -> date:
    y, m = today.year, today.month + months_ahead
    while m > 12:
        y += 1
        m -= 12
    return date(y, m, calendar.monthrange(y, m)[1])


# ==============================================================================
# Concurrent Free Web Intelligence Harvester
# ==============================================================================


def harvest_free_comic_buzz(titles: list[str]) -> dict[str, str]:
    buzz_map: dict[str, list[str]] = {t: [] for t in titles}

    rss_feeds = [
        ("BleedingCool", "https://bleedingcool.com/comics/feed/"),
        ("ComicsBeat", "https://www.comicsbeat.com/feed/"),
        ("CBR", "https://www.cbr.com/feed/category/comics/"),
    ]
    reddit_subs = ("ComicBookSpeculation", "comicbookcollecting")

    rss_headlines: list[str] = []
    reddit_posts: list[str] = []

    def _fetch_rss(item: tuple[str, str]) -> list[str]:
        source_name, feed_url = item
        out: list[str] = []
        xml_text = fetch_url(feed_url, timeout=12)
        root = ET.fromstring(xml_text)
        for elem in root.findall(".//item/title")[:60]:
            if elem.text:
                out.append(f"{source_name}: {elem.text.strip()}")
        return out

    def _fetch_reddit(sub: str) -> list[str]:
        out: list[str] = []
        raw = fetch_url(
            f"https://old.reddit.com/r/{sub}/hot.json?limit=50",
            timeout=12,
            custom_headers=REDDIT_HEADERS,
        )
        data = json.loads(raw)
        for child in data.get("data", {}).get("children", []):
            pdata = child.get("data", {})
            title = pdata.get("title", "")
            score = pdata.get("score", 0)
            if title:
                out.append(f"[r/{sub} ↑{score}] {title}")
        return out

    with ThreadPoolExecutor(max_workers=5) as pool:
        rss_futures = {pool.submit(_fetch_rss, f): f[0] for f in rss_feeds}
        red_futures = {pool.submit(_fetch_reddit, s): s for s in reddit_subs}

        for fut in as_completed(rss_futures):
            name = rss_futures[fut]
            try:
                rss_headlines.extend(fut.result())
            except Exception as exc:
                print(f"[Web Intel] {name} RSS skipped: {exc}")

        for fut in as_completed(red_futures):
            sub = red_futures[fut]
            try:
                reddit_posts.extend(fut.result())
            except Exception as exc:
                print(f"[Web Intel] Reddit r/{sub} skipped: {exc}")

    print(
        f"[Web Intel] Harvested {len(rss_headlines)} RSS headlines & {len(reddit_posts)} Reddit posts."
    )

    for full_title in titles:
        clean_series = full_title.replace("#1", "").strip().lower()
        if len(clean_series) < 3:
            continue
        for h in rss_headlines:
            if clean_series in h.lower():
                buzz_map[full_title].append(h)
        for rp in reddit_posts:
            if clean_series in rp.lower():
                buzz_map[full_title].append(rp)

    return {
        t: (" | ".join(notes[:3]) if notes else "No live RSS/Reddit spike yet")
        for t, notes in buzz_map.items()
    }


# ==============================================================================
# Pydantic Schemas
# ==============================================================================


class ExtractedDebut(BaseModel):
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
        description="EXACT Final Order Cutoff (FOC) date in YYYY-MM-DD format ONLY IF EXPLICITLY PRINTED in the solicitation text (e.g., 'FOC: 11/16/2026'). NEVER estimate or calculate; return empty string '' if not explicitly stated.",
    )
    price: float = Field(
        description="Cover price in USD as float, e.g. 4.99. Default 4.99 if missing."
    )
    writer: str = Field(description="Writer name(s), comma-separated")
    artist: str = Field(description="Interior artist / penciler name(s), comma-separated")
    covers: str = Field(description="Main cover artist and notable variant artists")
    upc_codes: List[str] = Field(
        default_factory=list,
        description="ALL 17-digit UPC/ISBN numbers listed inside or directly below this comic's solicitation block in exact order (e.g., ['84428401389501011', '84428401389501041', '84428401389501021'])",
    )
    variant_upc_pairs: List[str] = Field(
        default_factory=list,
        description="Explicit 'Cover Label => 17-digit UPC' pairs when listed together in the solicitation (e.g. ['Cover A (Main) => 84428401389501011', 'Cover B (Chris Mooneyham) => 84428401389501021', '1:25 Jenny Frison => 84428401389501031'])",
    )
    suggested_variants: List[str] = Field(
        default_factory=list,
        description="Specific standout variants to hunt (e.g., ['Cover B (Chris Mooneyham)', '1:25 Jenny Frison B&W Virgin', 'Glow in the Dark Variant'])",
    )
    cover_image: str = Field(
        default="",
        description="Primary [IMG_XXX: URL] matching this comic #1 (Cover A), or empty string",
    )
    cover_images: List[str] = Field(
        default_factory=list,
        description="ALL [IMG_XXX: URL] URLs belonging to this comic #1",
    )
    image_indices: List[int] = Field(
        default_factory=list,
        description="Integer indices XXX from every [IMG_XXX: ...] tag belonging to this comic #1",
    )
    ratio: str = Field(
        description="Incentive ratio variants mentioned (e.g., '1:25, 1:50, 1:100'), or empty string if none"
    )
    first_appearance_hint: str = Field(
        description="Exact details of any 1st appearance, debut, origin, or 'new foe/hero' codeword in blurb, or 'none'"
    )
    is_true_series_launch: bool = Field(
        description="True ONLY if this is a brand new ongoing or limited/mini-series #1. False for one-shots, annuals, facsimiles, reprints, director's cuts, or TPBs."
    )
    blurb_summary: str = Field(
        description="Concise 1-2 sentence English summary of the solicitation pitch"
    )


class PublisherSolicitationBatch(BaseModel):
    publisher: str
    debuts: List[ExtractedDebut]


class BatchTriageItem(BaseModel):
    cid: str = Field(description="Exact comic ID provided in input")
    creator_tier_points: int = Field(ge=-1, le=3)
    franchise_hook_points: int = Field(ge=-1, le=3)
    key_catalyst_points: int = Field(ge=0, le=3)
    variant_ratio_points: int = Field(ge=0, le=2)
    baseline_hype: int = Field(ge=1, le=10)
    baseline_invest: int = Field(ge=1, le=10)
    scarcity_tier: Literal["Alacsony példányszám", "Közepes példányszám", "Magas példányszám"] = Field(
        description="Estimated initial print-run scarcity tier based on publisher & title type"
    )
    requires_deep_dive: bool
    triage_reason_hu: str = Field(
        description="Concise 1-2 sentence Hungarian summary citing the specific catalysts."
    )


class BatchTriageResponse(BaseModel):
    items: List[BatchTriageItem]


class SkilledAnalystItem(BaseModel):
    cid: str = Field(description="Exact comic ID provided in input")
    hype_score: int = Field(ge=1, le=10)
    invest_score: int = Field(ge=1, le=10)
    confidence: Literal["low", "medium", "high"]
    scarcity_tier: Literal["Alacsony példányszám", "Közepes példányszám", "Magas példányszám"]
    comp_title_hu: str = Field(
        description="1-line Hungarian market comparable (e.g., 'Hasonló pálya: Something is Killing the Children #1 — indie horror alacsony első nyomással')"
    )
    skills_triggered: List[str]
    first_appearance_verified: str = Field(
        description="Confirmed character debut/key status in Hungarian"
    )
    suggested_variants_ranked: List[str] = Field(
        default_factory=list,
        description="Top 1-3 specific cover/variant recommendations (e.g. ['Cover A (Main)', '1:25 Peach Momoko Variant'])",
    )
    variant_arbitrage_hu: str = Field(
        description="Short Hungarian tip on which cover/ratio variant to watch"
    )
    analyst_notes_hu: str = Field(
        description="Concise 2-3 sentence Hungarian market & creative analysis explaining why it earned these exact scores."
    )


class BatchSkilledAnalystResponse(BaseModel):
    evaluations: List[SkilledAnalystItem]


def load_previous_state() -> dict[str, dict]:
    if not OUT.exists():
        return {}
    try:
        data = json.loads(OUT.read_text(encoding="utf-8"))
        return {c["id"]: c for c in data.get("comics", []) if c.get("id")}
    except Exception:
        return {}


def load_post_cache() -> dict[str, dict]:
    if not POST_CACHE_PATH.exists():
        return {}
    try:
        return json.loads(POST_CACHE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_post_cache(cache: dict[str, dict]) -> None:
    try:
        POST_CACHE_PATH.parent.mkdir(exist_ok=True)
        POST_CACHE_PATH.write_text(
            json.dumps(cache, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:
        print(f"[Cache Warning] Could not save post_cache.json: {exc}")


def scout_solicitation_posts(today: date, max_latest_posts: int = 12) -> list[dict[str, str]]:
    """Scrapes pages 1-3 of comicreleases.com/category/solicitations/ for current-cycle posts."""
    discovered: dict[str, dict[str, str]] = {}
    valid_ym: set[str] = set()
    y, m = today.year, today.month
    for _ in range(3):
        valid_ym.add(f"/{y}/{m:02d}/")
        m -= 1
        if m < 1:
            m = 12
            y -= 1

    for page_num in range(1, 4):
        idx_url = (
            SOLICITATIONS_INDEX
            if page_num == 1
            else f"{SOLICITATIONS_INDEX}page/{page_num}/"
        )
        try:
            html = fetch_url(idx_url, timeout=20)
            parser = PageParser(idx_url)
            parser.feed(html)
            for link in parser.links:
                href = urljoin(BASE_URL, link["href"]).split("#")[0]
                text = " ".join(link["text"].split())
                if not href.startswith(BASE_URL):
                    continue
                if any(
                    seg in href
                    for seg in ("/category/", "/tag/", "/author/", "/page/", "/wp-")
                ):
                    continue
                if "solicitation" not in href.lower() and "solicitation" not in text.lower():
                    continue
                if not any(ym in href for ym in valid_ym):
                    continue
                if href not in discovered or len(text) > len(discovered[href]["title"]):
                    discovered[href] = {"url": href, "title": text or href}
                if len(discovered) >= max_latest_posts:
                    return list(discovered.values())
        except Exception as exc:
            print(f"[Scout] Page {page_num} skipped: {exc}")

    return list(discovered.values())


def _extract_upcs_near_title(title: str, clean_text: str) -> list[str]:
    """Extracts all 17-digit UPCs inside a comic's solicitation block before the next issue block."""
    if not clean_text:
        return []
    base_title = re.sub(r"#\s*1\b", "", title).strip()
    if len(base_title) < 2:
        return []
    m = re.search(re.escape(base_title) + r"\s*#\s*1\b", clean_text, re.IGNORECASE)
    if not m:
        m = re.search(re.escape(base_title), clean_text, re.IGNORECASE)
    if not m:
        return []
    start = m.start()
    after = clean_text[start : min(len(clean_text), start + 4500)]
    writer_matches = list(re.finditer(r"\bWriter\(s\):", after))
    if len(writer_matches) >= 2:
        cut_pos = max(0, writer_matches[1].start() - 120)
        after = after[:cut_pos]
    seen: set[str] = set()
    ordered: list[str] = []
    for code in UPC17_RE.findall(after):
        if code not in seen:
            seen.add(code)
            ordered.append(code)
    return ordered


def _extract_variant_labels_near_title(title: str, clean_text: str) -> list[str]:
    """Parses explicit 'Variant Covers:' lines from comicreleases.com block to name Cover B, C, 1:25, etc."""
    if not clean_text:
        return []
    base_title = re.sub(r"#\s*1\b", "", title).strip()
    m = re.search(re.escape(base_title) + r"\s*#\s*1\b", clean_text, re.IGNORECASE)
    if not m:
        return []
    after = clean_text[m.start() : min(len(clean_text), m.start() + 3500)]
    writer_matches = list(re.finditer(r"\bWriter\(s\):", after))
    if len(writer_matches) >= 2:
        after = after[: max(0, writer_matches[1].start() - 100)]
    vm = re.search(
        r"Variant\s+Covers?\s*:\s*(.+?)(?=\b(?:Price|On\s+Sale|FOC|UPC|ISBN|Diamond|Lunar|Penguin|Writer)\b|\b\d{17}\b|$)",
        after,
        re.IGNORECASE | re.DOTALL,
    )
    if not vm:
        return []
    raw_block = " ".join(vm.group(1).split())
    parts = [p.strip(" ;,•-") for p in re.split(r"\s*;\s*|\s*\|\s*|(?=\bCover\s+[B-Z]\b)|(?=\b1:\d+\b)", raw_block) if p.strip()]
    return [p[:64] for p in parts if len(p) >= 3][:10]


def _upc_cover_label(upc: str, idx: int, explicit_map: dict[str, str], parsed_variants: list[str]) -> str:
    """Decodes Cover A / Variant B, C, D... using explicit pairs, parsed variant list, or 17-digit UPC suffix."""
    if upc in explicit_map:
        return explicit_map[upc]
    if len(upc) == 17 and upc[14:16].isdigit():
        cov_num = int(upc[14:16])
        if cov_num == 1:
            return "Cover A (Main)"
        if 2 <= cov_num <= 26:
            letter = chr(64 + cov_num)
            var_idx = cov_num - 2
            if 0 <= var_idx < len(parsed_variants):
                v_txt = parsed_variants[var_idx]
                return v_txt if v_txt.lower().startswith("cover") else f"Cover {letter} — {v_txt}"
            return f"Cover {letter} (UPC ...{upc[-4:]})"
    if idx == 1:
        return "Cover A (Main)"
    if 0 <= (idx - 2) < len(parsed_variants):
        return parsed_variants[idx - 2]
    return f"Variant #{idx}"


def _variant_match_score(label: str, suggested_variants: list[str]) -> tuple[bool, str]:
    """Checks if a resolved cover image matches one of the AI-recommended variants."""
    if not label or not suggested_variants:
        return False, ""
    lbl_low = label.lower()
    if lbl_low.startswith("cover a"):
        return False, ""
    for sv in suggested_variants:
        sv_low = sv.lower()
        # Match by ratio (1:25, 1:50), cover letter (Cover B, Cover C), or artist surname (len >= 5)
        ratios = re.findall(r"1:\d+", sv_low)
        if any(r in lbl_low for r in ratios):
            return True, sv
        cov_letters = re.findall(r"\bcover\s+[b-z]\b", sv_low)
        if any(cl in lbl_low for cl in cov_letters):
            return True, sv
        tokens = [t for t in re.findall(r"[a-z]{5,}", sv_low) if t not in ("cover", "variant", "virgin", "ratio", "incentive", "black", "white")]
        if any(t in lbl_low for t in tokens):
            return True, sv
    return False, ""


def resolve_covers_from_upcs_and_locg(
    title: str,
    publisher: str,
    upc_codes: list[str],
    explicit_upc_map: Optional[dict[str, str]] = None,
    parsed_variants: Optional[list[str]] = None,
    suggested_variants: Optional[list[str]] = None,
) -> list[dict]:
    """
    Resolves exact Cover A + Variant B/C/D/E images using:
    1. Penguin Random House Cover CDN (`https://images1.penguinrandomhouse.com/cover/{upc}`)
       for EVERY 17-digit UPC code in the solicitation (Cover A + all variants).
    2. League of Comic Geeks S3 Cover CDN (`https://s3.amazonaws.com/comicgeeks/comics/covers/large-{id}.jpg`)
       including variant sub-links & cover labels when PRH lacks an image.
    """
    explicit_map = explicit_upc_map or {}
    p_vars = parsed_variants or []
    s_vars = suggested_variants or []
    gallery: list[dict] = []
    seen_urls: set[str] = set()

    def _add_verified(url: str, label: str, fallback: str = "") -> bool:
        if not url or url.lower() in seen_urls:
            return False
        if not verify_image_url_live(url):
            return False
        seen_urls.add(url.lower())
        is_rec, rec_reason = _variant_match_score(label, s_vars)
        gallery.append(
            {
                "url": url,
                "fallback": fallback or proxy_image_url(url),
                "proxy": proxy_image_url(url),
                "label": label,
                "is_recommended": is_rec,
                "rec_tag": rec_reason,
            }
        )
        return True

    sorted_upcs = sorted(
        upc_codes[:10],
        key=lambda u: int(u[14:16]) if len(u) == 17 and u[14:16].isdigit() else 99,
    )

    if sorted_upcs:
        def _probe_upc(pair: tuple[int, str]) -> Optional[tuple[int, str, str, str]]:
            idx, upc = pair
            label = _upc_cover_label(upc, idx, explicit_map, p_vars)
            u1 = f"https://images1.penguinrandomhouse.com/cover/{upc}"
            u2 = f"https://images.randomhouse.com/cover/{upc}"
            if verify_image_url_live(u1):
                return (idx, u1, u2, label)
            if verify_image_url_live(u2):
                return (idx, u2, u1, label)
            return None

        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(_probe_upc, list(enumerate(sorted_upcs, start=1))))
        for res in results:
            if res:
                _, primary_u, fb_u, lbl = res
                if primary_u.lower() not in seen_urls:
                    seen_urls.add(primary_u.lower())
                    is_rec, rec_reason = _variant_match_score(lbl, s_vars)
                    gallery.append(
                        {
                            "url": primary_u,
                            "fallback": fb_u,
                            "proxy": proxy_image_url(primary_u),
                            "label": lbl,
                            "is_recommended": is_rec,
                            "rec_tag": rec_reason,
                        }
                    )

    # Also query League of Comic Geeks to harvest variant covers + variant titles
    if len(gallery) <= 1:
        queries = []
        if sorted_upcs:
            queries.append(sorted_upcs[0])
        clean_title = re.sub(r"\s+", " ", title).strip()
        if clean_title:
            queries.append(clean_title)

        comic_page_urls: list[str] = []
        for q in queries:
            if comic_page_urls:
                break
            try:
                search_url = f"https://leagueofcomicgeeks.com/search?keyword={quote_plus(q)}"
                s_html = fetch_url(search_url, timeout=12)
                for m in re.finditer(
                    r'href=["\'](https?://leagueofcomicgeeks\.com/comic/(\d+)/[^"\']+|/comic/(\d+)/[^"\']+)["\']',
                    s_html,
                ):
                    rel = m.group(1)
                    full = urljoin("https://leagueofcomicgeeks.com", rel)
                    if full not in comic_page_urls:
                        comic_page_urls.append(full)
            except Exception:
                pass

        locg_entries: list[tuple[str, str]] = []
        seen_ids: set[str] = set()
        for page_url in comic_page_urls[:2]:
            m_id = re.search(r"/comic/(\d+)/([^/?#]+)", page_url)
            if m_id and m_id.group(1) not in seen_ids:
                seen_ids.add(m_id.group(1))
                locg_entries.append((m_id.group(1), "Cover A (Main)"))
            try:
                c_html = fetch_url(page_url, timeout=12)
                for m_var in re.finditer(r'/comic/(\d+)/([a-z0-9-]+)', c_html, re.IGNORECASE):
                    vid, slug = m_var.group(1), m_var.group(2)
                    if vid not in seen_ids:
                        seen_ids.add(vid)
                        # Extract human-readable variant suffix from slug
                        nice_lbl = slug.replace("-", " ").title()
                        locg_entries.append((vid, nice_lbl[:48]))
                for m_s3 in re.finditer(
                    r"https://s3\.amazonaws\.com/comicgeeks/comics/covers/(?:large|medium)-(\d+)\.jpg",
                    c_html,
                ):
                    sid = m_s3.group(1)
                    if sid not in seen_ids:
                        seen_ids.add(sid)
                        v_idx = len(locg_entries) - 1
                        lbl = p_vars[v_idx] if 0 <= v_idx < len(p_vars) else f"Variant Cover #{len(locg_entries) + 1}"
                        locg_entries.append((sid, lbl))
            except Exception:
                pass

        for idx, (cid_num, raw_lbl) in enumerate(locg_entries[:10], start=1):
            s3_large = f"https://s3.amazonaws.com/comicgeeks/comics/covers/large-{cid_num}.jpg"
            s3_med = f"https://s3.amazonaws.com/comicgeeks/comics/covers/medium-{cid_num}.jpg"
            lbl = "Cover A (Main)" if len(gallery) == 0 else raw_lbl
            _add_verified(s3_large, lbl, fallback=s3_med)

    return gallery[:10]


def match_cover_gallery(
    debut: ExtractedDebut,
    parser: PageParser,
    clean_text: str = "",
) -> tuple[str, str, list[dict]]:
    """
    Returns (primary_cover_url, fallback_cover_url, gallery_list) combining:
    1. All 17-digit UPC/ISBN codes & Variant labels from the solicitation -> PRH & LoCG Cover CDNs
    2. Explicit image_indices / cover_images on comicreleases.com
    """
    gallery: list[dict] = []
    seen_urls: set[str] = set()

    explicit_upc_map: dict[str, str] = {}
    for pair_str in debut.variant_upc_pairs or []:
        if "=>" in pair_str:
            lbl_part, upc_part = pair_str.split("=>", 1)
            u_clean = re.sub(r"\D", "", upc_part)
            if len(u_clean) == 17 and lbl_part.strip():
                explicit_upc_map[u_clean] = lbl_part.strip()

    parsed_variants = _extract_variant_labels_near_title(debut.title, clean_text)

    combined_upcs: list[str] = []
    for u in (debut.upc_codes or []) + list(explicit_upc_map.keys()) + _extract_upcs_near_title(debut.title, clean_text):
        u_clean = re.sub(r"\D", "", u)
        if len(u_clean) == 17 and u_clean not in combined_upcs:
            combined_upcs.append(u_clean)

    resolved = resolve_covers_from_upcs_and_locg(
        debut.title,
        debut.publisher,
        combined_upcs,
        explicit_upc_map=explicit_upc_map,
        parsed_variants=parsed_variants,
        suggested_variants=debut.suggested_variants,
    )
    for item in resolved:
        if item["url"].lower() not in seen_urls:
            seen_urls.add(item["url"].lower())
            gallery.append(item)

    if len(gallery) <= 1:
        def _add_page_img(raw_url: str, alt: str = "") -> None:
            if not raw_url or not raw_url.startswith("http"):
                return
            orig = raw_url.strip()
            hd = upgrade_wp_image_url(orig)
            if hd.lower() in seen_urls:
                return
            seen_urls.add(hd.lower())
            lbl = (
                alt.strip()[:42]
                if alt.strip()
                else ("Cover A (Main)" if len(gallery) == 0 else f"Variant #{len(gallery) + 1}")
            )
            is_rec, rec_reason = _variant_match_score(lbl, debut.suggested_variants or [])
            gallery.append(
                {
                    "url": hd,
                    "fallback": orig if orig != hd else proxy_image_url(hd),
                    "proxy": proxy_image_url(hd),
                    "label": lbl,
                    "is_recommended": is_rec,
                    "rec_tag": rec_reason,
                }
            )

        for img_idx in debut.image_indices or []:
            entry = parser.images_by_idx.get(int(img_idx))
            if entry:
                _add_page_img(entry["src"], entry.get("alt", ""))
        if debut.cover_image:
            _add_page_img(debut.cover_image, "Cover A (Main)")
        for raw_u in debut.cover_images or []:
            _add_page_img(raw_u)

    gallery = gallery[:10]
    if gallery:
        return gallery[0]["url"], gallery[0].get("fallback", gallery[0]["url"]), gallery
    return "", "", []


def extract_debuts_with_agent(
    client: genai.Client,
    post_url: str,
    post_title: str,
    clean_text: str,
    win_start: date,
    win_end: date,
) -> list[ExtractedDebut]:
    prompt = f"""
You are a comic book solicitation parser for PanelWatch.
Analyze the following solicitation post from comicreleases.com:
Post Title: {post_title}
Post URL: {post_url}
Target Release Window: {win_start.isoformat()} to {win_end.isoformat()}

Extract ONLY brand-new #1 comic book series launches (ongoing or mini-series).
STRICT EXCLUSIONS (set is_true_series_launch=false or omit):
- One-shots, Annuals, Specials, Giant-Size issues
- Facsimile Editions, Reprints, Second/Third Printings, Director's Cuts
- Trade Paperbacks (TPB), Hardcovers (HC), Omnibuses, Compendiums, Manga volumes

Normalize every series title to end with ' #1'.
CRITICAL UPC & VARIANT INSTRUCTIONS:
- Below each comic's blurb on comicreleases.com, there is a list of 17-digit UPC/ISBN numbers (one for Cover A and one for each Variant Cover, e.g. `84428401389501011`, `84428401389501041`, `84428401389501021`).
- Extract ALL 17-digit UPC/ISBN numbers belonging to that #1 comic into `upc_codes`!
- Extract specific standout variants from `Variant Covers:` into `suggested_variants` (e.g. `['Cover B (Chris Mooneyham)', '1:25 Jenny Frison B&W Virgin']`).
- Extract `foc_date` ONLY IF an exact Final Order Cutoff (FOC) date is explicitly printed in the solicitation text (YYYY-MM-DD); otherwise ''.

SOLICITATION TEXT:
{clean_text[:65000]}
"""
    primary = next_lite_model()
    ordered = [primary] + [m for m in LITE_MODELS if m != primary]
    response = call_gemini_resilient(
        client,
        model_candidates=ordered,
        min_pace_sec=2.5,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PublisherSolicitationBatch,
            temperature=0.1,
        ),
    )
    batch = PublisherSolicitationBatch.model_validate_json(response.text)
    valid = []
    for d in batch.debuts:
        if d.is_true_series_launch:
            d.foc_date = sanitize_exact_foc_date(d.foc_date)
            valid.append(d)
    return valid


# ==============================================================================
# Tier 1: Batch Additive Triage (Dual Flash-Lite Pool)
# ==============================================================================


def batch_triage_debuts(
    client: genai.Client, candidates: list[tuple[str, ExtractedDebut, str]]
) -> dict[str, BatchTriageItem]:
    results: dict[str, BatchTriageItem] = {}
    batch_size = 15

    for i in range(0, len(candidates), batch_size):
        chunk = candidates[i : i + batch_size]
        items_text = []
        for cid, d, _ in chunk:
            items_text.append(
                f"- ID: {cid} | Title: {d.title} | Publisher: {d.publisher} | "
                f"Writer: {d.writer} | Artist: {d.artist} | Ratio: {d.ratio or 'none'} | "
                f"Covers: {d.covers} | 1stAppClue: {d.first_appearance_hint} | Blurb: {d.blurb_summary}"
            )

        prompt = f"""
You are a comic book speculation triage agent. Evaluate each #1 comic below using ADDITIVE CATALYST POINTS so scores spread realistically across 1-10 (never lump items at 5/10!).

ADDITIVE FORMULA:
1. creator_tier_points (-1 to +3): +3 superstar (Hickman, Tynion IV, Snyder, Zdarsky, Williamson, Peach Momoko, Jed MacKay, Geoff Johns), +2 proven hitmaker, +1 solid, 0 unknown, -1 weak.
2. franchise_hook_points (-1 to +3): +3 flagship/event relaunch, +2 standout indie high-concept or major hero solo, +1 solid spin-off, 0 routine, -1 tie-in noise.
3. key_catalyst_points (0 to +3): +3 confirmed major 1st appearance, +2 strong new character/villain codeword or creator-owned indie #1 scarcity, +1 minor debut, 0 none.
4. variant_ratio_points (0 to +2): +2 for 1:100+ or hyped virgin cover, +1 for 1:25/1:50 incentive, 0 none.

Compute:
- baseline_hype = clamp(3 + creator_tier_points + franchise_hook_points, 1, 10)
- baseline_invest = clamp(2 + key_catalyst_points + variant_ratio_points + max(0, creator_tier_points - 1), 1, 10)
- scarcity_tier: 'Alacsony példányszám' (indie / Image / BOOM! / DSTLRY / Vault / Mad Cave), 'Közepes példányszám' (mid-tier / IDW / Dark Horse / Dynamite / Marvel-DC secondary), or 'Magas példányszám' (flagship Marvel/DC launches).
- requires_deep_dive = true if baseline_hype >= 6 OR baseline_invest >= 6 OR key_catalyst_points >= 1 OR variant_ratio_points >= 1.
- Write `triage_reason_hu` in concise Hungarian (1-2 sentences).

CANDIDATES:
{chr(10).join(items_text)}
"""
        primary = next_lite_model()
        ordered = [primary] + [m for m in LITE_MODELS if m != primary]
        resp = call_gemini_resilient(
            client,
            model_candidates=ordered,
            min_pace_sec=2.5,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=BatchTriageResponse,
                temperature=0.2,
            ),
        )
        parsed = BatchTriageResponse.model_validate_json(resp.text)
        for item in parsed.items:
            results[item.cid] = item

        print(
            f"[Batch Triage] Scored {min(i + batch_size, len(candidates))}/{len(candidates)} candidates..."
        )

    return results


# ==============================================================================
# Tier 2: Frontier Skilled Analyst
# ==============================================================================


def batch_skilled_market_analyst(
    client: genai.Client,
    deep_candidates: list[tuple[str, ExtractedDebut, BatchTriageItem, Optional[dict]]],
    live_buzz_map: dict[str, str],
) -> dict[str, SkilledAnalystItem]:
    evaluations: dict[str, SkilledAnalystItem] = {}
    batch_size = 8

    for i in range(0, len(deep_candidates), batch_size):
        chunk = deep_candidates[i : i + batch_size]
        block_lines = []
        for cid, d, triage, prev in chunk:
            mem = ""
            if prev and not (prev.get("hype") == 5 and prev.get("invest") == 5):
                mem = f" | PrevScores: H={prev.get('hype')}, I={prev.get('invest')}"
            buzz = live_buzz_map.get(d.title, "No live RSS/Reddit spike yet")
            block_lines.append(
                f"ID: {cid}\n"
                f"  Title: {d.title} ({d.publisher}, Release={d.release_date}, FOC={d.foc_date or 'N/A'}, ${d.price:.2f})\n"
                f"  Creators: Writer={d.writer}, Artist={d.artist}\n"
                f"  Covers/Ratios: {d.covers} | Ratio={d.ratio or 'none'}\n"
                f"  Clue: {d.first_appearance_hint} | TriageBaseline: H={triage.baseline_hype}, I={triage.baseline_invest}{mem}\n"
                f"  LiveWebIntel: {buzz}\n"
                f"  Blurb: {d.blurb_summary}"
            )

        analyst_prompt = f"""
You are a Skilled Comic Book Speculation & Market Agent powered by frontier reasoning.
Evaluate each of the {len(chunk)} #1 comic debuts below across four specialized skills:

1. [KeyIssueForensics]: Decode solicitation codewords ('new foe', 'origin revealed', 'changes everything') and verify cameo/full 1st appearance significance.
2. [CreatorPedigree]: Evaluate secondary-market track record of the writer/artist (boost indie #1s by hitmakers due to lower print runs and faster sellouts).
3. [VariantArbitrage]: Assess ratio incentives (1:25, 1:50, 1:100+) and sought-after cover artists (Peach Momoko, Jeehyung Lee, J. Scott Campbell, Artgerm, Jenny Frison, etc.), and pick the best `suggested_variants_ranked` covers to target.
4. [FOCVelocity]: Incorporate LiveWebIntel (Bleeding Cool / ComicsBeat / Reddit signals), print-run scarcity (`scarcity_tier`), and provide a 1-line Hungarian market comp (`comp_title_hu`).

SCORING CALIBRATION (STRICT — NEVER DEFAULT TO 5/10; SPREAD ACROSS 2-10):
- 2-3: Weak buzz / no key status / oversupplied tie-in.
- 4-5: Routine launch / minor reader interest.
- 6-7: Strong creative team, solid indie #1 scarcity, or 1:25-1:50 ratio appeal.
- 8-9: Major 1st full appearance catalyst, superstar launch, or hot 1:100+ variant.
- 10: Blockbuster key debut with confirmed sellout / collector frenzy.

COMICS TO ANALYZE:
{chr(10).join(block_lines)}

For EACH comic ID, return:
- hype_score (1-10) and invest_score (1-10)
- confidence ('high', 'medium', 'low')
- scarcity_tier ('Alacsony példányszám' | 'Közepes példányszám' | 'Magas példányszám')
- comp_title_hu (1-line Hungarian past-sale comparable)
- skills_triggered (list of triggered skill names)
- first_appearance_verified (Hungarian summary)
- suggested_variants_ranked (list of 1-3 top cover/variant picks to buy or watch)
- variant_arbitrage_hu (Hungarian cover/ratio tip)
- analyst_notes_hu (2-3 sentence Hungarian market analysis explaining why it earned these exact scores)
"""
        batch_num = i // batch_size + 1
        print(
            f"[Skilled Analyst] Frontier batch {batch_num} ({len(chunk)} issues via {FRONTIER_MODELS})..."
        )
        try:
            resp = call_gemini_resilient(
                client,
                model_candidates=FRONTIER_MODELS,
                min_pace_sec=4.0,
                max_retries=1,
                contents=analyst_prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    response_schema=BatchSkilledAnalystResponse,
                    temperature=0.25,
                ),
            )
            parsed = BatchSkilledAnalystResponse.model_validate_json(resp.text)
            for ev in parsed.evaluations:
                evaluations[ev.cid] = ev
        except Exception as exc:
            print(
                f"  [Warning] Frontier batch {batch_num} degraded gracefully to Tier-1 Triage scores: {exc}"
            )

    return evaluations


# ==============================================================================
# Breakout Alerting (Discord / Telegram)
# ==============================================================================


def send_breakout_alerts(comics: list[dict]) -> None:
    breakouts = [
        c
        for c in comics
        if (c.get("hype", 0) >= 8 and c.get("invest", 0) >= 8)
        or c.get("hype_delta", 0) >= 2
        or c.get("invest_delta", 0) >= 2
    ]
    if not breakouts:
        return

    lines = ["🔥 **PanelWatch AI v3.3 — Kiemelt #1 Megjelenések & Trending Riadó** 🔥\n"]
    for c in breakouts[:8]:
        delta_str = f" (📈 +{c['hype_delta']} Hype)" if c.get("hype_delta", 0) > 0 else ""
        foc_str = f" | ⏰ FOC: {c['foc_date']}" if c.get("foc_date") else ""
        lines.append(
            f"• **{c['title']}** ({c['publisher']}) — Hype: **{c['hype']}/10** | Invest: **{c['invest']}/10**{delta_str}{foc_str}\n"
            f"  _{c.get('notes', '')}_"
        )
    message = "\n".join(lines)

    discord_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if discord_url:
        try:
            req = urllib.request.Request(
                discord_url,
                data=json.dumps({"content": message[:1950]}).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "PanelWatch-Bot"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=15)
            print(f"[Alert] Sent {len(breakouts)} breakout picks to Discord.")
        except Exception as exc:
            print(f"[Alert Error] Discord webhook failed: {exc}")

    tg_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    tg_chat = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if tg_token and tg_chat:
        try:
            tg_url = f"https://api.telegram.org/bot{tg_token}/sendMessage"
            req = urllib.request.Request(
                tg_url,
                data=json.dumps(
                    {"chat_id": tg_chat, "text": message[:4000], "parse_mode": "Markdown"}
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=15)
            print(f"[Alert] Sent {len(breakouts)} breakout picks to Telegram.")
        except Exception as exc:
            print(f"[Alert Error] Telegram notification failed: {exc}")


def stable_id(publisher: str, title: str, release_date: str) -> str:
    digest = hashlib.sha256(
        f"{publisher}|{title}|{release_date}".encode("utf-8")
    ).hexdigest()[:12]
    return f"pw_{digest}"


def main() -> None:
    t0 = time.monotonic()
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY environment variable is missing. "
            "Add it to GitHub Repository Secrets (Settings -> Secrets and variables -> Actions)."
        )

    client = genai.Client(api_key=api_key, http_options={"timeout": 60000})
    today = date.today()
    win_end = window_end_date(today, months_ahead=2)
    previous_state = load_previous_state()
    post_cache = load_post_cache()

    print(f"[PanelWatch v3.3 Agent] Window: {today.isoformat()} -> {win_end.isoformat()}")
    print(f"[Memory] Loaded {len(previous_state)} comics & {len(post_cache)} cached posts.")

    posts = scout_solicitation_posts(today, MAX_LATEST_POSTS)
    print(f"[Scout] Discovered {len(posts)} latest solicitation posts. Fetching concurrently...")

    fetched_html: dict[str, str] = {}
    errors: list[dict] = []
    with ThreadPoolExecutor(max_workers=6) as pool:
        fut_map = {pool.submit(fetch_url, p["url"]): p for p in posts}
        for fut in as_completed(fut_map):
            p = fut_map[fut]
            try:
                fetched_html[p["url"]] = fut.result()
            except Exception as exc:
                print(f"  [Fetch Error] {p['title']}: {exc}")
                errors.append({"publisher": p["title"], "url": p["url"], "error": str(exc)[:240]})

    extracted_items: list[tuple[ExtractedDebut, str, str, str, list[dict[str, str]]]] = []
    cache_hits = 0

    for idx, post in enumerate(posts, start=1):
        post_url = post["url"]
        post_title = post["title"]
        html = fetched_html.get(post_url)
        if not html:
            continue

        parser = PageParser(post_url)
        parser.feed(html)
        clean_text = parser.get_clean_text()
        content_hash = hashlib.sha256(clean_text.encode("utf-8")).hexdigest()

        cached_entry = post_cache.get(post_url)
        if cached_entry and cached_entry.get("sha256") == content_hash and cached_entry.get("schema") == 36:
            cache_hits += 1
            cached_debuts = [ExtractedDebut.model_validate(d) for d in cached_entry.get("debuts", [])]
            print(f"[Extractor {idx}/{len(posts)}] CACHE HIT ({len(cached_debuts)} #1s): {post_title}")
            for d in cached_debuts:
                primary_cov, fallback_cov, gallery = match_cover_gallery(d, parser, clean_text)
                d.foc_date = sanitize_exact_foc_date(d.foc_date)
                extracted_items.append((d, post_url, primary_cov, fallback_cov, gallery))
            continue

        print(f"[Extractor {idx}/{len(posts)}] Parsing: {post_title}")
        try:
            debuts = extract_debuts_with_agent(
                client=client,
                post_url=post_url,
                post_title=post_title,
                clean_text=clean_text,
                win_start=today,
                win_end=win_end,
            )
            cov_total = 0
            for d in debuts:
                primary_cov, fallback_cov, gallery = match_cover_gallery(d, parser, clean_text)
                cov_total += len(gallery)
                extracted_items.append((d, post_url, primary_cov, fallback_cov, gallery))

            print(
                f"  -> Found {len(debuts)} #1 candidates ({cov_total} cover & variant images resolved)"
            )

            post_cache[post_url] = {
                "schema": 36,
                "sha256": content_hash,
                "updated_at": today.isoformat(),
                "debuts": [d.model_dump() for d in debuts],
            }
        except Exception as exc:
            print(f"  [Error] {post_title}: {exc}")
            errors.append(
                {"publisher": post_title, "url": post_url, "error": str(exc)[:240]}
            )

    save_post_cache(post_cache)

    all_comics: dict[str, dict] = {}
    to_triage: list[tuple[str, ExtractedDebut, str]] = []
    cover_lookup: dict[str, tuple[str, str, list[dict[str, str]]]] = {}
    reused_count = 0

    for debut, source_url, primary_cov, fallback_cov, gallery in extracted_items:
        try:
            rel_dt = date.fromisoformat(debut.release_date)
            if rel_dt > win_end:
                continue
        except ValueError:
            debut.release_date = today.isoformat()

        cid = stable_id(debut.publisher, debut.title, debut.release_date)
        cover_lookup[cid] = (primary_cov, fallback_cov, gallery)
        if cid in all_comics or any(x[0] == cid for x in to_triage):
            continue

        prev = previous_state.get(cid)
        is_uncalibrated_five = prev is not None and (
            prev.get("hype") == 5 and prev.get("invest") == 5
        )
        recently_analyzed = False
        if prev and prev.get("checked_at") and not is_uncalibrated_five:
            try:
                last_dt = date.fromisoformat(prev["checked_at"])
                if (today - last_dt).days < 6 and prev.get(
                    "verification_status"
                ) == "skilled_agent_analyzed":
                    recently_analyzed = True
            except ValueError:
                pass

        if recently_analyzed and prev:
            reused_count += 1
            existing_gallery = prev.get("cover_gallery") or []
            all_comics[cid] = {
                **prev,
                "foc_date": debut.foc_date or sanitize_exact_foc_date(prev.get("foc_date", "")),
                "cover_image": primary_cov or prev.get("cover_image", ""),
                "cover_fallback": fallback_cov or prev.get("cover_fallback", ""),
                "cover_gallery": gallery or existing_gallery,
                "suggested_variants": prev.get("suggested_variants") or debut.suggested_variants,
                "times_seen": prev.get("times_seen", 1) + 1,
                "hype_delta": 0,
                "invest_delta": 0,
            }
        else:
            to_triage.append((cid, debut, source_url))

    triage_map = batch_triage_debuts(client, to_triage) if to_triage else {}

    deep_candidates: list[tuple[str, ExtractedDebut, BatchTriageItem, Optional[dict]]] = []
    for cid, debut, _ in to_triage:
        triage = triage_map.get(cid)
        if not triage:
            continue
        if (
            triage.requires_deep_dive
            or triage.baseline_hype >= DEEP_DIVE_THRESHOLD
            or triage.baseline_invest >= DEEP_DIVE_THRESHOLD
        ):
            deep_candidates.append((cid, debut, triage, previous_state.get(cid)))

    deep_candidates.sort(
        key=lambda x: (x[2].baseline_hype + x[2].baseline_invest, x[2].baseline_invest),
        reverse=True,
    )
    deep_candidates = deep_candidates[:MAX_DEEP_DIVE_CANDIDATES]

    live_buzz_map = (
        harvest_free_comic_buzz([d.title for _, d, _, _ in deep_candidates])
        if deep_candidates
        else {}
    )

    analyst_map = (
        batch_skilled_market_analyst(client, deep_candidates, live_buzz_map)
        if deep_candidates
        else {}
    )

    for cid, debut, source_url in to_triage:
        prev = previous_state.get(cid)
        prev_hype = prev.get("hype") if prev else None
        prev_invest = prev.get("invest") if prev else None
        is_uncalibrated_five = prev is not None and (prev_hype == 5 and prev_invest == 5)
        times_seen = (prev.get("times_seen", 1) + 1) if prev else 1
        primary_cov, fallback_cov, gallery = cover_lookup.get(cid, ("", "", []))

        triage = triage_map.get(cid)
        deep_eval = analyst_map.get(cid)

        if deep_eval:
            hype_score = deep_eval.hype_score
            invest_score = deep_eval.invest_score
            confidence = deep_eval.confidence
            scarcity_tier = deep_eval.scarcity_tier
            comp_title = deep_eval.comp_title_hu
            skills_triggered = deep_eval.skills_triggered
            first_app = deep_eval.first_appearance_verified
            suggested_variants = (
                deep_eval.suggested_variants_ranked or debut.suggested_variants
            )
            # Re-tag gallery items with Frontier Analyst's final ranked variant picks
            for g_item in gallery:
                is_rec, rec_reason = _variant_match_score(g_item.get("label", ""), suggested_variants)
                if is_rec:
                    g_item["is_recommended"] = True
                    g_item["rec_tag"] = rec_reason
            variant_tip = deep_eval.variant_arbitrage_hu
            notes_hu = deep_eval.analyst_notes_hu
            ver_status = "skilled_agent_analyzed"
        elif triage:
            hype_score = triage.baseline_hype
            invest_score = triage.baseline_invest
            confidence = "medium"
            scarcity_tier = triage.scarcity_tier
            comp_title = ""
            skills_triggered = ["AdditiveTriage"]
            first_app = (
                debut.first_appearance_hint
                if debut.first_appearance_hint.lower() != "none"
                else "Nincs kiemelt első megjelenés"
            )
            suggested_variants = debut.suggested_variants or (
                [f"Incentive ({debut.ratio})"] if debut.ratio else ["Cover A (Main)"]
            )
            variant_tip = (
                f"Incentive: {debut.ratio}" if debut.ratio else "Standard A borító"
            )
            notes_hu = triage.triage_reason_hu
            ver_status = "triaged_candidate"
        else:
            hype_score = 4
            invest_score = 3
            confidence = "low"
            scarcity_tier = "Közepes példányszám"
            comp_title = ""
            skills_triggered = ["FallbackBaseline"]
            first_app = "Nincs adat"
            suggested_variants = debut.suggested_variants or ["Cover A (Main)"]
            variant_tip = "Standard A borító"
            notes_hu = debut.blurb_summary
            ver_status = "triaged_candidate"

        hype_delta = (
            (hype_score - prev_hype)
            if (prev_hype is not None and not is_uncalibrated_five)
            else 0
        )
        invest_delta = (
            (invest_score - prev_invest)
            if (prev_invest is not None and not is_uncalibrated_five)
            else 0
        )

        all_comics[cid] = {
            "id": cid,
            "title": debut.title,
            "publisher": debut.publisher,
            "date": debut.release_date,
            "release_date": debut.release_date,
            "foc_date": debut.foc_date,
            "price": debut.price,
            "writer": debut.writer,
            "artist": debut.artist,
            "covers": debut.covers,
            "cover_image": primary_cov,
            "cover_fallback": fallback_cov,
            "cover_gallery": gallery,
            "suggested_variants": suggested_variants,
            "ratio": debut.ratio,
            "hype": hype_score,
            "invest": invest_score,
            "hype_score": hype_score,
            "investment_score": invest_score,
            "hype_delta": hype_delta,
            "invest_delta": invest_delta,
            "times_seen": times_seen,
            "scores_confidence": confidence,
            "scarcity_tier": scarcity_tier,
            "comp_title": comp_title,
            "skills_triggered": skills_triggered,
            "variant_tip": variant_tip,
            "status": prev.get("status", "review") if prev else "review",
            "verification_status": ver_status,
            "paid": prev.get("paid", "") if prev else "",
            "notes": notes_hu,
            "source": source_url,
            "source_url": source_url,
            "sourceType": "ComicReleases Solicitations + Frontier Skilled Agent v3.3",
            "checked_at": today.isoformat(),
            "first_appearance": first_app,
            "actual_sales": prev.get("actual_sales", []) if prev else [],
            "reviewRequired": True,
            "demo": False,
        }

    ranked_comics = sorted(
        all_comics.values(),
        key=lambda c: (
            c["hype"] + c["invest"] + max(0, c.get("hype_delta", 0)),
            c["hype"],
        ),
        reverse=True,
    )

    payload = {
        "schemaVersion": 3,
        "updatedAt": datetime.now(timezone.utc)
        .astimezone()
        .strftime("%Y-%m-%dT%H:%M:%S%z"),
        "windowStart": today.isoformat(),
        "windowEnd": win_end.isoformat(),
        "source": "ComicReleases.com Solicitations + Gemini Frontier Skilled Agent v3.3",
        "candidateCount": len(ranked_comics),
        "deepDivedCount": len(analyst_map),
        "reusedFromMemoryCount": reused_count,
        "postCacheHits": cache_hits,
        "errors": errors,
        "comics": ranked_comics,
        "note": "PanelWatch v3.3 — 17-jegyű UPC/ISBN alapú fő- és variáns borító galéria (PRH & LoCG CDN), exact FOC dátumok és piaci elemzések.",
    }

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    elapsed = time.monotonic() - t0
    print(
        f"[Done in {elapsed:.1f}s] Wrote {len(ranked_comics)} #1 issues "
        f"(deep-dived: {len(analyst_map)}, post-cache hits: {cache_hits}, memory-reused: {reused_count}, errors: {len(errors)})"
    )

    send_breakout_alerts(ranked_comics)


if __name__ == "__main__":
    main()