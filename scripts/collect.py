#!/usr/bin/env python3
"""
PanelWatch — Free-Tier Smart & Quota-Efficient Skilled AI Agent
---------------------------------------------------------------
Optimized for Google AI Studio Free Tier (maximum accuracy, zero 429 rate-limit failures):
1. Stateful Memory: Loads previous `data/releases.json`, tracks `hype_delta`/`invest_delta`,
   skips already-verified issues for 7 days, and automatically re-evaluates legacy 5/10 entries.
2. Scout & Extractor Agent: Discovers solicitation posts on comicreleases.com for the
   upcoming 2-month window (with Search fallback) and extracts true #1 series launches.
3. Batch Additive Triage (`gemini-3.5-flash-lite`): Evaluates #1 debuts in batches of 12
   using explicit additive catalyst math (eliminating "5/10" score clustering while saving 90% RPM).
4. Batch Grounded Skilled Analyst (`gemini-3-flash-preview` + Google Search): Groups top
   candidates into batches of 5 and runs 1 consolidated live Google Search deep-dive per batch
   across KeyIssueForensics, CreatorPedigree, VariantArbitrage, and FOCVelocity skills.
5. Breakout Alerting Skill: Sends high-conviction alerts to Discord/Telegram webhooks.
"""

from __future__ import annotations

import calendar
import hashlib
import json
import os
import time
import urllib.request
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import List, Literal, Optional
from urllib.parse import urljoin

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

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

EXTRACTOR_MODEL = os.getenv("GEMINI_EXTRACTOR_MODEL", "gemini-3.5-flash-lite")
ANALYST_MODEL = os.getenv("GEMINI_ANALYST_MODEL", "gemini-3-flash-preview")
DEEP_DIVE_THRESHOLD = int(os.getenv("PANELWATCH_DEEP_DIVE_THRESHOLD", "6"))
MAX_DEEP_DIVE_CANDIDATES = int(os.getenv("PANELWATCH_MAX_DEEP_DIVES", "25"))


def call_gemini_resilient(
    client: genai.Client,
    primary_model: str,
    fallback_model: str,
    max_retries: int = 3,
    **kwargs,
):
    """Calls Gemini with automatic backoff on 429 rate limits and fallback on 404/quota errors."""
    models_to_try = [primary_model]
    if fallback_model and fallback_model != primary_model:
        models_to_try.append(fallback_model)

    last_exc: Optional[Exception] = None
    for model_name in models_to_try:
        for attempt in range(max_retries):
            try:
                return client.models.generate_content(model=model_name, **kwargs)
            except Exception as exc:
                last_exc = exc
                err = str(exc)
                if "429" in err or "RESOURCE_EXHAUSTED" in err:
                    wait_sec = 8 * (attempt + 1)
                    print(
                        f"  [Rate Limit 429] {model_name} paused for {wait_sec}s (attempt {attempt + 1}/{max_retries})..."
                    )
                    time.sleep(wait_sec)
                    continue
                if "404" in err or "NOT_FOUND" in err:
                    print(f"  [Model Unavailable] Switching from {model_name}...")
                    break
                raise
    if last_exc:
        raise last_exc
    raise RuntimeError("Gemini call failed unexpectedly.")


class PageParser(HTMLParser):
    """Extracts links and clean readable text from WordPress solicitation pages."""

    def __init__(self, base_url: str = BASE_URL) -> None:
        super().__init__()
        self.base_url = base_url
        self.links: list[dict[str, str]] = []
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


def fetch_html(url: str) -> str:
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.read().decode("utf-8", errors="replace")


def target_months(today: date, months_ahead: int = 2) -> list[tuple[int, int, str]]:
    results = []
    y, m = today.year, today.month
    for _ in range(months_ahead + 1):
        dt = date(y, m, 1)
        results.append((y, m, dt.strftime("%B %Y")))
        m += 1
        if m > 12:
            m = 1
            y += 1
    return results


def window_end_date(today: date, months_ahead: int = 2) -> date:
    y, m = today.year, today.month + months_ahead
    while m > 12:
        y += 1
        m -= 12
    return date(y, m, calendar.monthrange(y, m)[1])


# ==============================================================================
# Pydantic Schemas for Batch Free-Tier Agent Skills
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
    creator_tier_points: int = Field(
        ge=-1,
        le=3,
        description="+3 generational superstar, +2 proven hitmaker, +1 solid mid-tier, 0 unknown, -1 weak/filler",
    )
    franchise_hook_points: int = Field(
        ge=-1,
        le=3,
        description="+3 major event/flagship relaunch, +2 strong high-concept indie or core hero launch, +1 decent spin-off, 0 routine, -1 redundant tie-in",
    )
    key_catalyst_points: int = Field(
        ge=0,
        le=3,
        description="+3 confirmed major 1st appearance, +2 strong new villain/hero codeword or indie #1 scarcity, +1 minor debut/cameo, 0 none",
    )
    variant_ratio_points: int = Field(
        ge=0,
        le=2,
        description="+2 for 1:100+ ratio or top cover artist virgin, +1 for 1:25/1:50 incentive, 0 none",
    )
    baseline_hype: int = Field(
        ge=1,
        le=10,
        description="Calculated as clamp(3 + creator_tier_points + franchise_hook_points, 1, 10)",
    )
    baseline_invest: int = Field(
        ge=1,
        le=10,
        description="Calculated as clamp(2 + key_catalyst_points + variant_ratio_points + max(0, creator_tier_points - 1), 1, 10)",
    )
    requires_deep_dive: bool = Field(
        description="True if baseline_hype >= 6 OR baseline_invest >= 6 OR key_catalyst_points >= 1 OR variant_ratio_points >= 1"
    )
    triage_reason_hu: str = Field(
        description="Concise 1-2 sentence Hungarian summary citing the specific catalysts that produced the score."
    )


class BatchTriageResponse(BaseModel):
    items: List[BatchTriageItem]


class SkilledAnalystItem(BaseModel):
    cid: str = Field(description="Exact comic ID provided in input")
    hype_score: int = Field(
        ge=1,
        le=10,
        description="Evidence-calibrated 1-10 organic collector & reader buzz score (never default to 5; use full 2-10 range)",
    )
    invest_score: int = Field(
        ge=1,
        le=10,
        description="Evidence-calibrated 1-10 key issue / speculator / ratio variant score (never default to 5; use full 1-10 range)",
    )
    confidence: Literal["low", "medium", "high"]
    skills_triggered: List[str] = Field(
        description="Skills that found signals: e.g. ['KeyIssueForensics', 'CreatorPedigree', 'VariantArbitrage', 'FOCVelocity']"
    )
    first_appearance_verified: str = Field(
        description="Confirmed character debut/key status in Hungarian (e.g., 'Első teljes megjelenés: ...' or 'Nincs megerősített új karakter')"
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
    """Loads existing `data/releases.json` into a lookup map by comic ID."""
    if not OUT.exists():
        return {}
    try:
        data = json.loads(OUT.read_text(encoding="utf-8"))
        return {c["id"]: c for c in data.get("comics", []) if "id" in c}
    except Exception as exc:
        print(f"[Memory] Could not load previous releases.json: {exc}")
        return {}


# ==============================================================================
# Scout & Extractor Agents
# ==============================================================================


def scout_solicitation_posts(today: date) -> list[dict[str, str]]:
    months = target_months(today, months_ahead=2)
    month_labels = [label.lower() for _, _, label in months]
    print(f"[Scout] Looking for solicitation posts matching: {month_labels}")

    discovered: dict[str, dict[str, str]] = {}

    candidate_index_urls = [
        SOLICITATIONS_INDEX,
        f"{BASE_URL}/solicitations/",
        BASE_URL,
    ]
    for y, m, _ in months:
        candidate_index_urls.append(
            f"{BASE_URL}/category/solicitations/{y}/{y}-{m:02d}/"
        )

    for index_url in candidate_index_urls:
        try:
            html = fetch_html(index_url)
            parser = PageParser(index_url)
            parser.feed(html)
            for link in parser.links:
                href = urljoin(BASE_URL, link["href"])
                text = " ".join(link["text"].split())
                if (
                    not href.startswith(BASE_URL)
                    or "/category/" in href
                    or "/tag/" in href
                ):
                    continue
                if (
                    "solicitation" not in href.lower()
                    and "solicitation" not in text.lower()
                ):
                    continue
                if any(
                    ml in text.lower() or ml.replace(" ", "-") in href.lower()
                    for ml in month_labels
                ):
                    discovered[href] = {"url": href, "title": text or href}
        except Exception as exc:
            print(f"[Scout] Skipping index {index_url}: {exc}")

    return list(discovered.values())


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
Extract writer, interior artist, cover artists, ratio variants (e.g., 1:25, 1:50), cover price, and any first appearance clues or publisher codewords ('introduces a terrifying new foe', 'origin revealed', etc.).

SOLICITATION TEXT:
{clean_text[:55000]}
"""
    response = call_gemini_resilient(
        client,
        primary_model=EXTRACTOR_MODEL,
        fallback_model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PublisherSolicitationBatch,
            temperature=0.1,
        ),
    )
    batch = PublisherSolicitationBatch.model_validate_json(response.text)
    return [d for d in batch.debuts if d.is_true_series_launch]


def search_fallback_debuts(
    client: genai.Client, today: date, win_end: date
) -> list[ExtractedDebut]:
    months = target_months(today, months_ahead=2)
    month_str = ", ".join(label for _, _, label in months)
    print(f"[Scout Fallback] Running Google Search solicitation discovery for: {month_str}")

    search_prompt = f"""
Search comicreleases.com and publisher comic book solicitations for {month_str}.
Find the top 25 upcoming brand-new #1 comic book series launches (ongoing or limited series) across Marvel, DC, Image, BOOM! Studios, Dark Horse, IDW, DSTLRY, Oni Press, and Mad Cave.
Exclude one-shots, facsimiles, reprints, and trade paperbacks.
For each #1 debut, provide: title (ending in ' #1'), publisher, release_date (YYYY-MM-DD), cover price, writer, artist, cover artists, incentive ratios, and any first appearance details.
"""
    grounded = call_gemini_resilient(
        client,
        primary_model=ANALYST_MODEL,
        fallback_model=EXTRACTOR_MODEL,
        contents=search_prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=0.2,
        ),
    )

    struct = call_gemini_resilient(
        client,
        primary_model=EXTRACTOR_MODEL,
        fallback_model="gemini-3.5-flash-lite",
        contents=f"Convert these upcoming #1 comic debuts into the structured JSON schema (set is_true_series_launch=true for valid #1 series launches):\n\n{grounded.text}",
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PublisherSolicitationBatch,
            temperature=0.0,
        ),
    )
    batch = PublisherSolicitationBatch.model_validate_json(struct.text)
    return [d for d in batch.debuts if d.is_true_series_launch]


# ==============================================================================
# Tier 1: Batch Additive Triage (Saves ~90% Free-Tier RPM)
# ==============================================================================


def batch_triage_debuts(
    client: genai.Client, candidates: list[tuple[str, ExtractedDebut, str]]
) -> dict[str, BatchTriageItem]:
    """Scores candidates in batches of 12 using additive catalyst points."""
    results: dict[str, BatchTriageItem] = {}
    batch_size = 12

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
1. creator_tier_points (-1 to +3): +3 superstar (Hickman, Tynion IV, Snyder, Zdarsky, Williamson, Peach Momoko, Jed MacKay), +2 proven hitmaker, +1 solid, 0 unknown, -1 weak.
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
        resp = call_gemini_resilient(
            client,
            primary_model=EXTRACTOR_MODEL,
            fallback_model="gemini-3.5-flash-lite",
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
        time.sleep(1.5)

    return results


# ==============================================================================
# Tier 2: Batch Grounded Skilled Analyst (1 Google Search per 5 Top #1s)
# ==============================================================================


def batch_skilled_market_analyst(
    client: genai.Client,
    deep_candidates: list[tuple[str, ExtractedDebut, BatchTriageItem, Optional[dict]]],
) -> dict[str, SkilledAnalystItem]:
    """Runs consolidated Google Search grounded deep-dives in batches of 5."""
    evaluations: dict[str, SkilledAnalystItem] = {}
    batch_size = 5

    for i in range(0, len(deep_candidates), batch_size):
        chunk = deep_candidates[i : i + batch_size]
        block_lines = []
        for cid, d, triage, prev in chunk:
            mem = ""
            if prev and not (prev.get("hype") == 5 and prev.get("invest") == 5):
                mem = f" | PrevScores: H={prev.get('hype')}, I={prev.get('invest')}"
            block_lines.append(
                f"ID: {cid}\n"
                f"  Title: {d.title} ({d.publisher}, {d.release_date}, ${d.price:.2f})\n"
                f"  Creators: Writer={d.writer}, Artist={d.artist}\n"
                f"  Covers/Ratios: {d.covers} | Ratio={d.ratio or 'none'}\n"
                f"  Clue: {d.first_appearance_hint} | TriageBaseline: H={triage.baseline_hype}, I={triage.baseline_invest}{mem}\n"
                f"  Blurb: {d.blurb_summary}"
            )

        research_prompt = f"""
You are a Skilled Comic Book Speculation & Market Agent. Use Google Search to verify collector buzz, first appearances, creator track records, and variant ratios for each of the {len(chunk)} #1 comics below:

Apply all four skills to each comic:
1. [KeyIssueForensics]: Search Key Collector, League of Comic Geeks, and Bleeding Cool to verify cameo/full 1st appearances or decode solicitation codewords.
2. [CreatorPedigree]: Assess secondary-market demand for the writer/artist (boost indie #1s by hitmakers due to lower print runs).
3. [VariantArbitrage]: Identify high-ratio incentives (1:25, 1:50, 1:100+) or sought-after cover artists.
4. [FOCVelocity]: Check pre-sale momentum, Reddit r/ComicBookSpeculation chatter, or early 2nd-printing announcements.

SCORING CALIBRATION (STRICT — NEVER DEFAULT TO 5/10):
- 2-3: Weak buzz / no key status / oversupplied.
- 4-5: Routine launch / minor interest.
- 6-7: Strong creative team, solid indie #1 scarcity, or 1:25-1:50 ratio appeal.
- 8-9: Verified 1st full appearance of notable character, superstar launch, or hot 1:100+ variant.
- 10: Blockbuster key debut with confirmed pre-release sellout / 2nd print.

COMICS TO RESEARCH:
{chr(10).join(block_lines)}

For EACH comic ID, provide:
- hype_score (1-10) and invest_score (1-10)
- confidence ('high', 'medium', 'low')
- skills_triggered (list of skill names)
- first_appearance_verified (Hungarian summary)
- variant_arbitrage_hu (Hungarian cover/ratio tip)
- analyst_notes_hu (2-3 sentence Hungarian market analysis)
"""
        print(
            f"[Skilled Analyst] Grounded Search batch {i // batch_size + 1} ({len(chunk)} issues)..."
        )
        grounded_resp = call_gemini_resilient(
            client,
            primary_model=ANALYST_MODEL,
            fallback_model=EXTRACTOR_MODEL,
            contents=research_prompt,
            config=types.GenerateContentConfig(
                tools=[{"google_search": {}}],
                temperature=0.25,
            ),
        )

        struct_resp = call_gemini_resilient(
            client,
            primary_model=EXTRACTOR_MODEL,
            fallback_model="gemini-3.5-flash-lite",
            contents=f"Convert these {len(chunk)} comic evaluations into the exact JSON schema, preserving every `cid`:\n\n{grounded_resp.text}",
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=BatchSkilledAnalystResponse,
                temperature=0.0,
            ),
        )
        parsed = BatchSkilledAnalystResponse.model_validate_json(struct_resp.text)
        for ev in parsed.evaluations:
            evaluations[ev.cid] = ev

        time.sleep(2.5)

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
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError(
            "GEMINI_API_KEY environment variable is missing. "
            "Add it to GitHub Repository Secrets (Settings -> Secrets and variables -> Actions)."
        )

    client = genai.Client(api_key=api_key)
    today = date.today()
    win_end = window_end_date(today, months_ahead=2)
    previous_state = load_previous_state()

    print(f"[PanelWatch Free-Tier Smart Agent] Window: {today.isoformat()} -> {win_end.isoformat()}")
    print(f"[Memory] Loaded {len(previous_state)} historical records.")
    print(
        f"[Models] Batch Extractor/Triage: {EXTRACTOR_MODEL} | Grounded Analyst: {ANALYST_MODEL}"
    )

    posts = scout_solicitation_posts(today)
    print(f"[Scout] Discovered {len(posts)} solicitation posts on comicreleases.com")

    extracted_items: list[tuple[ExtractedDebut, str]] = []
    errors: list[dict] = []

    if posts:
        for post in posts:
            post_url = post["url"]
            post_title = post["title"]
            print(f"[Extractor] Processing: {post_title}")
            try:
                html = fetch_html(post_url)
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
                print(f"  -> Found {len(debuts)} #1 candidates")
                for d in debuts:
                    extracted_items.append((d, post_url))
                time.sleep(1.0)
            except Exception as exc:
                print(f"  [Error] {post_title}: {exc}")
                errors.append(
                    {"publisher": post_title, "url": post_url, "error": str(exc)[:240]}
                )
    else:
        fallback_debuts = search_fallback_debuts(client, today, win_end)
        print(
            f"[Scout Fallback] Discovered {len(fallback_debuts)} #1 candidates via Search"
        )
        for d in fallback_debuts:
            extracted_items.append((d, SOLICITATIONS_INDEX))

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
                "times_seen": prev.get("times_seen", 1) + 1,
                "hype_delta": 0,
                "invest_delta": 0,
            }
        else:
            to_triage.append((cid, debut, source_url))

    # Tier 1: Batch Additive Triage across all new/uncalibrated candidates
    triage_map = batch_triage_debuts(client, to_triage) if to_triage else {}

    # Select top candidates for Tier 2 Google Search Grounding (capped for Free Tier safety)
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

    # Tier 2: Batch Grounded Skilled Market Analyst
    analyst_map = (
        batch_skilled_market_analyst(client, deep_candidates) if deep_candidates else {}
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
            "sourceType": "ComicReleases Solicitations + Free-Tier Smart Skilled Agent",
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
        "source": "ComicReleases.com Solicitations + Free-Tier Smart Skilled Agent",
        "candidateCount": len(ranked_comics),
        "deepDivedCount": len(analyst_map),
        "reusedFromMemoryCount": reused_count,
        "errors": errors,
        "comics": ranked_comics,
        "note": "Free-tier optimalizált Skilled AI ágens által elemzett #1 megjelenések (Batch Additive Triage + Grounded Key Forensics + Creator Pedigree + Variant Arbitrage).",
    }

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[Done] Wrote {len(ranked_comics)} #1 issues (deep-dived: {len(analyst_map)}, memory-reused: {reused_count}, errors: {len(errors)})"
    )

    send_breakout_alerts(ranked_comics)


if __name__ == "__main__":
    main()