#!/usr/bin/env python3
"""
PanelWatch — Fast & Resilient Frontier Skilled AI Agent
-------------------------------------------------------
1. Dual Flash-Lite Pool (`gemini-3.5-flash-lite` + `gemini-3.1-flash-lite`, 15 RPM / 500 RPD each)
   with fast 2.5s pacing + immediate fail-fast model rotation on 503/429.
2. Latest-Only Solicitation Scout: Scrapes `comicreleases.com/category/solicitations/`
   and filters strictly by URL publication year/month (`/YYYY/MM/`) so pinned/old
   2022-2025 archive links are ignored and ALL publishers' newest solicitations are captured.
3. Frontier Skilled Market & Key Analyst (`gemini-4-hydrogen` -> `gemini-3-flash`
   -> `gemini-3.1-flash-lite`) with 60s hard request timeout & unbuffered live CI logs.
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
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Literal, Optional
from urllib.parse import urljoin

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

# Ensure live line-by-line logs in GitHub Actions
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(line_buffering=True)

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "releases.json"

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
    "User-Agent": "linux:panelwatch-comic-tracker:v2.2 (by /u/panelwatch_bot)",
    "Accept": "application/json",
}

# Dual Flash-Lite pool (30 RPM / 1,000 RPD combined)
LITE_MODELS = [
    os.getenv("GEMINI_EXTRACTOR_MODEL", "gemini-3.5-flash-lite"),
    "gemini-3.1-flash-lite",
]
_lite_cycle = itertools.cycle(LITE_MODELS)

# Fast-rotating Frontier + Flash reasoning pool (no long stall loops)
FRONTIER_MODELS = [
    os.getenv("GEMINI_ANALYST_MODEL", "gemini-4-hydrogen"),
    "gemini-3-flash",
    "gemini-3.1-flash-lite",
]

MAX_LATEST_POSTS = int(os.getenv("PANELWATCH_MAX_POSTS", "15"))
DEEP_DIVE_THRESHOLD = int(os.getenv("PANELWATCH_DEEP_DIVE_THRESHOLD", "6"))
MAX_DEEP_DIVE_CANDIDATES = int(os.getenv("PANELWATCH_MAX_DEEP_DIVES", "24"))


def next_lite_model() -> str:
    return next(_lite_cycle)


def call_gemini_resilient(
    client: genai.Client,
    model_candidates: list[str],
    min_pace_sec: float = 2.5,
    max_retries: int = 2,
    **kwargs,
):
    """Paces requests and fails fast across models on 503/429/404 so CI never stalls."""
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
                        f"  [Busy {model_name}] Attempt {attempt + 1}/{max_retries} ({err[:90]}); retrying in {wait_sec}s..."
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
    """Extracts links, cover images, and clean readable text from WordPress solicitation pages."""

    def __init__(self, base_url: str = BASE_URL) -> None:
        super().__init__()
        self.base_url = base_url
        self.links: list[dict[str, str]] = []
        self.images: list[dict[str, str]] = []
        self._cur_link: Optional[dict[str, str]] = None
        self._text_chunks: list[str] = []
        self._skip_depth = 0
        self._in_main_content = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        attr_dict = {k: (v or "") for k, v in attrs}
        if tag in ("script", "style", "nav", "footer", "aside"):
            self._skip_depth += 1
            return

        classes = attr_dict.get("class", "")
        if (
            tag in ("article", "main")
            or "entry-content" in classes
            or "post-content" in classes
        ):
            self._in_main_content = True

        if tag == "a" and self._skip_depth == 0:
            self._cur_link = {"href": attr_dict.get("href", ""), "text": ""}
            self.links.append(self._cur_link)

        if tag == "img" and self._skip_depth == 0 and self._in_main_content:
            src = (
                attr_dict.get("data-orig-file")
                or attr_dict.get("data-large-file")
                or attr_dict.get("data-src")
                or attr_dict.get("data-lazy-src")
                or attr_dict.get("src")
                or ""
            )
            if not src and attr_dict.get("srcset"):
                src = attr_dict["srcset"].split(",")[0].strip().split(" ")[0]
            if src and not any(
                skip in src.lower()
                for skip in ("logo", "avatar", "icon", "gravatar", "pixel", "emoji", ".svg")
            ):
                full_src = urljoin(self.base_url, src)
                alt = attr_dict.get("alt", "").strip()
                self.images.append({"src": full_src, "alt": alt})
                self._text_chunks.append(f"\n[COVER_IMAGE_URL: {full_src} | ALT: {alt}]\n")

        if tag in ("p", "div", "br", "li", "h1", "h2", "h3", "h4", "tr"):
            self._text_chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._cur_link is not None:
            self._cur_link["text"] += data
        if self._in_main_content or not self._text_chunks:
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
# Free Web Intelligence Harvester
# ==============================================================================


def harvest_free_comic_buzz(titles: list[str]) -> dict[str, str]:
    buzz_map: dict[str, list[str]] = {t: [] for t in titles}

    rss_feeds = [
        ("BleedingCool", "https://bleedingcool.com/comics/feed/"),
        ("ComicsBeat", "https://www.comicsbeat.com/feed/"),
        ("CBR", "https://www.cbr.com/feed/category/comics/"),
    ]
    rss_headlines: list[str] = []
    for source_name, feed_url in rss_feeds:
        try:
            xml_text = fetch_url(feed_url, timeout=12)
            root = ET.fromstring(xml_text)
            for item in root.findall(".//item/title")[:60]:
                if item.text:
                    rss_headlines.append(f"{source_name}: {item.text.strip()}")
        except Exception as exc:
            print(f"[Web Intel] {source_name} RSS skipped: {exc}")

    reddit_posts: list[str] = []
    for sub in ("ComicBookSpeculation", "comicbookcollecting"):
        try:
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
                    reddit_posts.append(f"[r/{sub} ↑{score}] {title}")
        except Exception as exc:
            print(f"[Web Intel] Reddit r/{sub} skipped: {exc}")

    print(
        f"[Web Intel] Harvested {len(rss_headlines)} RSS headlines & {len(reddit_posts)} Reddit posts."
    )

    for full_title in titles:
        clean_series = full_title.replace("#1", "").strip().lower()
        if len(clean_series) < 4:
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
    price: float = Field(
        description="Cover price in USD as float, e.g. 4.99. Default 4.99 if missing."
    )
    writer: str = Field(description="Writer name(s), comma-separated")
    artist: str = Field(description="Interior artist / penciler name(s), comma-separated")
    covers: str = Field(description="Main cover artist and notable variant artists")
    suggested_variants: List[str] = Field(
        default_factory=list,
        description="Specific standout variants to hunt (e.g., ['Cover B (Peach Momoko)', '1:25 Incentive Variant', '1:50 Virgin Foil'])",
    )
    cover_image: str = Field(
        default="",
        description="Direct image URL from [COVER_IMAGE_URL: ...] matching this comic #1 if present in text, otherwise empty string",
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


# ==============================================================================
# Skill 0: Stateful Memory
# ==============================================================================


def load_previous_state() -> dict[str, dict]:
    if not OUT.exists():
        return {}
    try:
        data = json.loads(OUT.read_text(encoding="utf-8"))
        return {c["id"]: c for c in data.get("comics", []) if "id" in c}
    except Exception:
        return {}


def scout_solicitation_posts(
    today: date, max_latest_posts: int = MAX_LATEST_POSTS
) -> list[dict[str, str]]:
    """
    Investigates ONLY the latest posts directly on
    https://www.comicreleases.com/category/solicitations/ (pages 1-3),
    filtering by `/YYYY/MM/` in the URL so old 2022-2025 archive links in
    sidebars/category indexes are skipped and only recent publisher
    solicitations (published within the last ~60 days) are analyzed.
    """
    print(f"[Scout] Fetching latest posts from: {SOLICITATIONS_INDEX}")
    discovered: dict[str, dict[str, str]] = {}

    # Compute allowed publication (year, month) tuples: current month + previous 2 months
    allowed_ym: set[tuple[int, int]] = set()
    y, m = today.year, today.month
    for _ in range(3):
        allowed_ym.add((y, m))
        m -= 1
        if m < 1:
            m = 12
            y -= 1

    feed_pages = [
        SOLICITATIONS_INDEX,
        f"{SOLICITATIONS_INDEX}page/2/",
        f"{SOLICITATIONS_INDEX}page/3/",
    ]

    for page_url in feed_pages:
        try:
            html = fetch_url(page_url)
            parser = PageParser(page_url)
            parser.feed(html)
            for link in parser.links:
                href = urljoin(BASE_URL, link["href"]).split("#")[0].split("?")[0]
                text = " ".join(link["text"].split())
                if not href.startswith(BASE_URL):
                    continue
                if any(
                    skip in href.lower()
                    for skip in ("/category/", "/tag/", "/author/", "/page/", "/feed/", "/wp-")
                ):
                    continue
                if "solicitation" not in href.lower() and "solicitation" not in text.lower():
                    continue

                # Enforce recency via WordPress /YYYY/MM/ permalink structure
                ym_match = re.search(r"/(\d{4})/(\d{2})/", href)
                if not ym_match:
                    continue
                post_ym = (int(ym_match.group(1)), int(ym_match.group(2)))
                if post_ym not in allowed_ym:
                    continue

                if href not in discovered:
                    discovered[href] = {"url": href, "title": text or href}
                elif text and len(text) > len(discovered[href]["title"]):
                    discovered[href]["title"] = text
        except Exception as exc:
            print(f"[Scout] Skipping {page_url}: {exc}")

    # Sort newest URLs first (/2026/12/ before /2026/11/) and cap at max_latest_posts
    sorted_posts = sorted(discovered.values(), key=lambda p: p["url"], reverse=True)
    return sorted_posts[:max_latest_posts]


def match_cover_image(debut: ExtractedDebut, images: list[dict[str, str]]) -> str:
    """Validates extracted cover_image URL or fuzzy-matches the comic title against post <img> tags."""
    if debut.cover_image and debut.cover_image.startswith("http"):
        return debut.cover_image

    clean_series = re.sub(r"#\s*1\b", "", debut.title).strip().lower()
    tokens = [
        t
        for t in re.findall(r"[a-z0-9]{3,}", clean_series)
        if t not in ("the", "and", "for", "new")
    ]
    if not tokens:
        return ""

    best_url = ""
    best_score = 0
    for img in images:
        hay = f"{img.get('alt', '')} {img.get('src', '')}".lower()
        score = sum(1 for tok in tokens if tok in hay)
        if score > best_score and score >= max(1, len(tokens) // 2):
            best_score = score
            best_url = img["src"]
    return best_url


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
Extract:
- writer, interior artist, cover artists, ratio variants (e.g., 1:25, 1:50), cover price
- suggested_variants: list specific standout variants worth tracking (e.g., ['Cover B (Peach Momoko)', '1:25 Incentive', 'Foil Variant'])
- cover_image: if a [COVER_IMAGE_URL: ...] tag appears near this comic #1, copy its exact URL
- any first appearance clues or publisher codewords ('introduces a terrifying new foe', 'origin revealed', etc.)

SOLICITATION TEXT:
{clean_text[:55000]}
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
    return [d for d in batch.debuts if d.is_true_series_launch]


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
    """Runs deep market & key forensics across the Frontier reasoning pool with fast failover."""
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
                f"  Title: {d.title} ({d.publisher}, {d.release_date}, ${d.price:.2f})\n"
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
3. [VariantArbitrage]: Assess ratio incentives (1:25, 1:50, 1:100+) and sought-after cover artists (Peach Momoko, Jeehyung Lee, J. Scott Campbell, Artgerm, etc.), and pick the best `suggested_variants_ranked` covers to target.
4. [FOCVelocity]: Incorporate the provided LiveWebIntel (Bleeding Cool / ComicsBeat / Reddit signals) and publisher print-run dynamics.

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
# Skill 5: Breakout Alerting (Discord / Telegram)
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

    lines = ["🔥 **PanelWatch AI — Kiemelt #1 Megjelenések & Trending Riadó** 🔥\n"]
    for c in breakouts[:8]:
        delta_str = ""
        if c.get("hype_delta", 0) > 0:
            delta_str = f" (📈 +{c['hype_delta']} Hype)"
        lines.append(
            f"• **{c['title']}** ({c['publisher']}) — Hype: **{c['hype']}/10** | Invest: **{c['invest']}/10**{delta_str}\n"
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

    # 60s hard timeout per API call so a hung connection can never stall CI for 15+ mins
    client = genai.Client(api_key=api_key, http_options={"timeout": 60000})
    today = date.today()
    win_end = window_end_date(today, months_ahead=2)
    previous_state = load_previous_state()

    print(f"[PanelWatch Frontier Agent] Window: {today.isoformat()} -> {win_end.isoformat()}")
    print(f"[Memory] Loaded {len(previous_state)} historical records.")
    print(f"[Quota Pools] Lite: {LITE_MODELS} | Frontier: {FRONTIER_MODELS}")

    posts = scout_solicitation_posts(today, MAX_LATEST_POSTS)
    print(f"[Scout] Discovered {len(posts)} latest solicitation posts.")

    extracted_items: list[tuple[ExtractedDebut, str]] = []
    errors: list[dict] = []

    for idx, post in enumerate(posts, start=1):
        post_url = post["url"]
        post_title = post["title"]
        print(f"[Extractor {idx}/{len(posts)}] Processing: {post_title}")
        try:
            html = fetch_url(post_url)
            parser = PageParser(post_url)
            parser.feed(html)
            clean_text = parser.get_clean_text()

            debuts = extract_debuts_with_agent(
                client=client,
                post_url=post_url,
                post_title=post_title,
                clean_text=clean_text,
                win_start=today,
                win_end=win_end,
            )
            print(
                f"  -> Found {len(debuts)} #1 candidates ({len(parser.images)} cover images detected)"
            )
            for d in debuts:
                d.cover_image = match_cover_image(d, parser.images)
                extracted_items.append((d, post_url))
        except Exception as exc:
            print(f"  [Error] {post_title}: {exc}")
            errors.append(
                {"publisher": post_title, "url": post_url, "error": str(exc)[:240]}
            )

    all_comics: dict[str, dict] = {}
    to_triage: list[tuple[str, ExtractedDebut, str]] = []
    reused_count = 0

    for debut, source_url in extracted_items:
        try:
            rel_dt = date.fromisoformat(debut.release_date)
            if rel_dt > win_end:
                continue
        except ValueError:
            debut.release_date = today.isoformat()

        cid = stable_id(debut.publisher, debut.title, debut.release_date)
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
            all_comics[cid] = {
                **prev,
                "cover_image": debut.cover_image or prev.get("cover_image", ""),
                "suggested_variants": prev.get("suggested_variants")
                or debut.suggested_variants,
                "times_seen": prev.get("times_seen", 1) + 1,
                "hype_delta": 0,
                "invest_delta": 0,
            }
        else:
            to_triage.append((cid, debut, source_url))

    # Tier 1: Batch Additive Triage across dual Flash-Lite pool
    triage_map = batch_triage_debuts(client, to_triage) if to_triage else {}

    # Select top candidates for Tier 2 Frontier Deep-Dive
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

        triage = triage_map.get(cid)
        deep_eval = analyst_map.get(cid)

        if deep_eval:
            hype_score = deep_eval.hype_score
            invest_score = deep_eval.invest_score
            confidence = deep_eval.confidence
            skills_triggered = deep_eval.skills_triggered
            first_app = deep_eval.first_appearance_verified
            suggested_variants = (
                deep_eval.suggested_variants_ranked or debut.suggested_variants
            )
            variant_tip = deep_eval.variant_arbitrage_hu
            notes_hu = deep_eval.analyst_notes_hu
            ver_status = "skilled_agent_analyzed"
        elif triage:
            hype_score = triage.baseline_hype
            invest_score = triage.baseline_invest
            confidence = "medium"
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
            "price": debut.price,
            "writer": debut.writer,
            "artist": debut.artist,
            "covers": debut.covers,
            "cover_image": debut.cover_image,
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
            "skills_triggered": skills_triggered,
            "variant_tip": variant_tip,
            "status": prev.get("status", "review") if prev else "review",
            "verification_status": ver_status,
            "paid": prev.get("paid", "") if prev else "",
            "notes": notes_hu,
            "source": source_url,
            "source_url": source_url,
            "sourceType": "ComicReleases Solicitations + Frontier Skilled Agent",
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
        "schemaVersion": 2,
        "updatedAt": datetime.now(timezone.utc)
        .astimezone()
        .strftime("%Y-%m-%dT%H:%M:%S%z"),
        "windowStart": today.isoformat(),
        "windowEnd": win_end.isoformat(),
        "source": "ComicReleases.com Solicitations + Gemini Frontier Skilled Agent",
        "candidateCount": len(ranked_comics),
        "deepDivedCount": len(analyst_map),
        "reusedFromMemoryCount": reused_count,
        "errors": errors,
        "comics": ranked_comics,
        "note": "Gemini Frontier & Dual Flash-Lite Skilled AI ágens által elemzett #1 megjelenések (Additive Triage + Live RSS/Reddit Intel + Key Forensics + Creator Pedigree + Variant Arbitrage).",
    }

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    elapsed = time.monotonic() - t0
    print(
        f"[Done in {elapsed:.1f}s] Wrote {len(ranked_comics)} #1 issues (frontier deep-dived: {len(analyst_map)}, memory-reused: {reused_count}, errors: {len(errors)})"
    )

    send_breakout_alerts(ranked_comics)


if __name__ == "__main__":
    main()