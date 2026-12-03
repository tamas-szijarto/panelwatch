#!/usr/bin/env python3
"""
PanelWatch — Skilled AI Agentic Collector & Analyst
---------------------------------------------------
Implements the full Skilled AI Agent Architecture:
1. Stateful Memory: Loads previous `data/releases.json` to compute week-over-week
   `hype_delta` / `invest_delta` and skip redundant API calls for unchanged issues.
2. Scout Agent: Discovers publisher solicitation posts on comicreleases.com for the
   upcoming 2-month window (with autonomous Google Search fallback).
3. Extractor Agent: Parses raw solicitation text and inline cover images into
   structured #1 series launches, filtering out reprints, facsimiles, one-shots, and TPBs.
4. Fast Triage Skill: Evaluates baseline hype/speculation potential from solicitation copy
   to autonomously decide which candidates warrant expensive deep-dive tools.
5. Skilled Market & Key Analyst (Google Search Grounded): Executes Key Issue Forensics,
   Creator Pedigree evaluation, Ratio Variant Arbitrage, and FOC Velocity checks.
6. Multimodal Visual Cover Critic: Inspects cover art directly via Gemini Vision to
   rate display/collectible appeal (1-10) and summarize artistic strengths in Hungarian.
7. Breakout Alerting Skill: Sends high-conviction alerts to Discord/Telegram webhooks.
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
ANALYST_MODEL = os.getenv("GEMINI_ANALYST_MODEL", "gemini-3-flash")
DEEP_DIVE_THRESHOLD = int(os.getenv("PANELWATCH_DEEP_DIVE_THRESHOLD", "6"))


def generate_with_fallback(
    client: genai.Client, primary_model: str, fallback_model: str, **kwargs
):
    """Calls primary Gemini model and automatically falls back if unavailable or rate-limited."""
    try:
        return client.models.generate_content(model=primary_model, **kwargs)
    except Exception as exc:
        err_msg = str(exc)
        if primary_model != fallback_model and (
            "404" in err_msg or "NOT_FOUND" in err_msg or "429" in err_msg
        ):
            print(
                f"  [Model Fallback] {primary_model} -> {fallback_model} ({err_msg[:80]}...)"
            )
            return client.models.generate_content(model=fallback_model, **kwargs)
        raise


class PageParser(HTMLParser):
    """Extracts links, inline cover image URLs, and clean readable text from WordPress pages."""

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

        if tag == "img" and self._skip_depth == 0 and self._in_main_content:
            src = (
                attr_dict.get("data-lazy-src")
                or attr_dict.get("data-src")
                or attr_dict.get("src")
                or ""
            ).strip()
            if src and not src.startswith("data:"):
                full_img = urljoin(self.base_url, src)
                if not any(
                    x in full_img.lower()
                    for x in ("avatar", "logo", "icon", "emoji", "gravatar", "banner")
                ):
                    self._text_chunks.append(f"\n[IMAGE: {full_img}]\n")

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


def fetch_image_bytes(url: str) -> Optional[tuple[bytes, str]]:
    """Downloads cover art bytes for the Multimodal Visual Critic skill."""
    if not url or not url.startswith("http"):
        return None
    try:
        req = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=15) as resp:
            content_type = resp.headers.get("Content-Type", "image/jpeg").split(";")[0]
            if not content_type.startswith("image/"):
                return None
            data = resp.read(5 * 1024 * 1024)  # Cap at 5MB
            return data, content_type
    except Exception:
        return None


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
# Pydantic Schemas for Agent Skills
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
    cover_image: str = Field(
        description="Direct image URL from the nearest [IMAGE: ...] tag for this comic, or empty string if none"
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


class TriageAssessment(BaseModel):
    baseline_hype: int = Field(ge=1, le=10)
    baseline_invest: int = Field(ge=1, le=10)
    requires_deep_dive: bool = Field(
        description="True if baseline_hype >= 6 OR baseline_invest >= 6 OR high ratio variant (1:25+) OR first appearance codeword OR superstar creator indie #1."
    )
    triage_reason_hu: str = Field(
        description="Concise 1-2 sentence Hungarian summary for standard non-deep-dive issues."
    )


class SkilledHypeEvaluation(BaseModel):
    hype_score: int = Field(
        ge=1, le=10, description="1-10 organic collector & reader buzz score"
    )
    invest_score: int = Field(
        ge=1,
        le=10,
        description="1-10 key issue / speculator / ratio variant potential score",
    )
    confidence: Literal["low", "medium", "high"]
    skills_triggered: List[str] = Field(
        description="List of skills that found notable signals, e.g., ['KeyIssueForensics', 'CreatorPedigree', 'VariantArbitrage', 'FOCVelocity']"
    )
    first_appearance_verified: str = Field(
        description="Confirmed character debut/key status in Hungarian (e.g., 'Első teljes megjelenés: ...' or 'Nincs megerősített új karakter')"
    )
    variant_arbitrage_hu: str = Field(
        description="Short Hungarian tip on which cover/ratio variant to watch (e.g., '1:50 Peach Momoko virgin variáns kiemelt' or 'Standard A borító ajánlott')"
    )
    analyst_notes_hu: str = Field(
        description="Concise 2-3 sentence Hungarian market & creative analysis explaining the scores, creative pedigree, and speculation catalysts."
    )


class CoverCritique(BaseModel):
    cover_appeal: int = Field(
        ge=1, le=10, description="1-10 visual collectibility and display appeal of the cover art"
    )
    cover_critique_hu: str = Field(
        description="Concise 1-2 sentence Hungarian visual art critique (composition, iconic framing, collector appeal)."
    )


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
            print(f"[Scout] Crawled {index_url} -> {len(parser.links)} links")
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
Extract writer, interior artist, cover artists, ratio variants (e.g., 1:25, 1:50), cover price, cover_image (from the nearest [IMAGE: url] tag), and any first appearance clues or publisher codewords ('introduces a terrifying new foe', 'origin revealed', etc.).

SOLICITATION TEXT:
{clean_text[:55000]}
"""
    response = generate_with_fallback(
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
    grounded = generate_with_fallback(
        client,
        primary_model=ANALYST_MODEL,
        fallback_model=EXTRACTOR_MODEL,
        contents=search_prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=0.2,
        ),
    )

    struct = generate_with_fallback(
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
# Tier 1: Fast Triage Skill (Routing Decision)
# ==============================================================================


def triage_debut_baseline(
    client: genai.Client, debut: ExtractedDebut
) -> TriageAssessment:
    """Fast triage pass to route high-potential #1s to full search & vision skills."""
    prompt = f"""
You are a comic book triage specialist. Quickly score this #1 launch (1-10) based on solicitation metadata alone, and decide if it warrants an expensive live Google Search + Vision deep dive.

Trigger `requires_deep_dive = true` if ANY of these apply:
- Superstar writer or cover/interior artist (e.g., Hickman, Tynion IV, Snyder, Zdarsky, Williamson, Peach Momoko, Jeehyung Lee, Campbell, Artgerm, etc.)
- Indie #1 (Image, BOOM!, DSTLRY, Vault, Dark Horse, Mad Cave, Oni) with strong high-concept hook or notable creators (lower print runs = faster sellouts)
- Any 1st appearance clue or publisher codeword ('new villain/hero', 'origin revealed', 'status quo')
- Incentive ratio variants >= 1:25 (1:25, 1:50, 1:100, 1:250)
- Major flagship relaunch

Comic:
- Title: {debut.title} ({debut.publisher})
- Writer/Artist: {debut.writer} / {debut.artist}
- Covers/Ratios: {debut.covers} | {debut.ratio}
- First Appearance Clue: {debut.first_appearance_hint}
- Blurb: {debut.blurb_summary}
"""
    resp = generate_with_fallback(
        client,
        primary_model=EXTRACTOR_MODEL,
        fallback_model="gemini-3.5-flash-lite",
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=TriageAssessment,
            temperature=0.1,
        ),
    )
    return TriageAssessment.model_validate_json(resp.text)


# ==============================================================================
# Tier 2: Skilled Market & Key Analyst (Search Grounded)
# ==============================================================================


def run_skilled_market_analyst(
    client: genai.Client, debut: ExtractedDebut, prev_record: Optional[dict]
) -> SkilledHypeEvaluation:
    """Executes Key Issue Forensics, Creator Pedigree, Variant Arbitrage, and FOC Velocity skills."""
    history_context = ""
    if prev_record:
        history_context = (
            f"\nHISTORICAL MEMORY (from previous run on {prev_record.get('checked_at')}): "
            f"Previous Hype={prev_record.get('hype')}/10, Previous Invest={prev_record.get('invest')}/10. "
            f"Check if new announcements, 2nd printings before release, or FOC buzz justify raising or lowering the score."
        )

    research_prompt = f"""
You are a Skilled Comic Book Speculation & Market Agent executing four specialized analytical skills via Google Search:

1. [Skill: KeyIssueForensics] Verify whether "{debut.title}" features a cameo or full 1st appearance of a new character/team/item, or decodes publisher solicitation codewords. Check Key Collector, League of Comic Geeks, and Bleeding Cool rumors.
2. [Skill: CreatorPedigree] Evaluate the secondary-market track record of writer ({debut.writer}) and artist ({debut.artist}). Boost indie #1s by proven hitmakers due to tighter print runs.
3. [Skill: VariantArbitrage] Inspect covers ({debut.covers}) and incentive ratios ({debut.ratio}) for high-ratio variants (1:25, 1:50, 1:100), virgin covers, or hyped variant artists.
4. [Skill: FOCVelocity] Check pre-sale velocity on eBay, Reddit (r/ComicBookSpeculation, r/comicbookcollecting), or early 2nd-printing announcements ahead of Final Order Cutoff.{history_context}

TARGET COMIC:
- Title: {debut.title}
- Publisher: {debut.publisher}
- Release Date: {debut.release_date}
- Price: ${debut.price:.2f}
- Writer: {debut.writer}
- Artist: {debut.artist}
- Covers / Ratios: {debut.covers} | {debut.ratio}
- Solicitation Clue: {debut.first_appearance_hint}
- Blurb: {debut.blurb_summary}

Synthesize findings into:
- hype_score (1-10) & invest_score (1-10)
- confidence ('high', 'medium', 'low')
- skills_triggered: list of skill names that yielded actionable insights
- first_appearance_verified: concise Hungarian summary of key/1st appearance status
- variant_arbitrage_hu: concise Hungarian cover/ratio buying tip
- analyst_notes_hu: objective 2-3 sentence Hungarian market analysis (noting human verification is recommended).
"""
    grounded_resp = generate_with_fallback(
        client,
        primary_model=ANALYST_MODEL,
        fallback_model=EXTRACTOR_MODEL,
        contents=research_prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=0.2,
        ),
    )

    struct_resp = generate_with_fallback(
        client,
        primary_model=EXTRACTOR_MODEL,
        fallback_model="gemini-3.5-flash-lite",
        contents=f"Convert this skilled comic market evaluation into the required JSON structure:\n\n{grounded_resp.text}",
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=SkilledHypeEvaluation,
            temperature=0.0,
        ),
    )
    return SkilledHypeEvaluation.model_validate_json(struct_resp.text)


# ==============================================================================
# Tier 2: Multimodal Visual Cover Critic Skill
# ==============================================================================


def evaluate_cover_art_skill(
    client: genai.Client, title: str, cover_url: str
) -> Optional[CoverCritique]:
    """Inspects cover art directly via Gemini Vision to score visual collectibility."""
    img_payload = fetch_image_bytes(cover_url)
    if not img_payload:
        return None
    img_bytes, mime_type = img_payload

    prompt = (
        f"You are a comic book cover art critic for collectors. Inspect this cover for '{title}'. "
        "Rate its visual collectibility / display appeal (1-10) based on composition, iconic character framing, "
        "color contrast, and collector desirability, and provide a concise 1-2 sentence critique in Hungarian."
    )
    try:
        resp = generate_with_fallback(
            client,
            primary_model=EXTRACTOR_MODEL,
            fallback_model="gemini-3.5-flash-lite",
            contents=[
                types.Part.from_bytes(data=img_bytes, mime_type=mime_type),
                prompt,
            ],
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=CoverCritique,
                temperature=0.2,
            ),
        )
        return CoverCritique.model_validate_json(resp.text)
    except Exception as exc:
        print(f"  [Vision Critic Warning] {title}: {exc}")
        return None


# ==============================================================================
# Skill 5: Breakout Alerting (Discord / Telegram)
# ==============================================================================


def send_breakout_alerts(comics: list[dict]) -> None:
    """Sends webhook notifications for high-conviction or fast-trending #1 picks."""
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

    print(f"[PanelWatch Skilled Agent] Window: {today.isoformat()} -> {win_end.isoformat()}")
    print(f"[Memory] Loaded {len(previous_state)} historical records.")
    print(
        f"[Models] Extractor/Triage: {EXTRACTOR_MODEL} | Skilled Analyst: {ANALYST_MODEL}"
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
    deep_dived_count = 0
    reused_count = 0

    for debut, source_url in extracted_items:
        try:
            rel_dt = date.fromisoformat(debut.release_date)
            if rel_dt > win_end:
                continue
        except ValueError:
            debut.release_date = today.isoformat()

        cid = stable_id(debut.publisher, debut.title, debut.release_date)
        if cid in all_comics:
            continue

        prev = previous_state.get(cid)
        prev_hype = prev.get("hype") if prev else None
        prev_invest = prev.get("invest") if prev else None
        times_seen = (prev.get("times_seen", 1) + 1) if prev else 1

        # Memory optimization: if analyzed recently (within 6 days) with high confidence, reuse & refresh cover if missing
        recently_analyzed = False
        if prev and prev.get("checked_at"):
            try:
                last_dt = date.fromisoformat(prev["checked_at"])
                if (today - last_dt).days < 6 and prev.get("verification_status") == "skilled_agent_analyzed":
                    recently_analyzed = True
            except ValueError:
                pass

        if recently_analyzed and prev:
            reused_count += 1
            record = {
                **prev,
                "cover_image": debut.cover_image or prev.get("cover_image", ""),
                "times_seen": times_seen,
                "hype_delta": 0,
                "invest_delta": 0,
            }
            all_comics[cid] = record
            continue

        # Tier 1: Fast Triage Skill
        triage = triage_debut_baseline(client, debut)
        needs_deep = (
            triage.requires_deep_dive
            or triage.baseline_hype >= DEEP_DIVE_THRESHOLD
            or triage.baseline_invest >= DEEP_DIVE_THRESHOLD
        )

        cover_appeal = prev.get("cover_appeal") if prev else None
        cover_critique = prev.get("cover_critique", "") if prev else ""

        if needs_deep:
            deep_dived_count += 1
            print(
                f"  [Skilled Analyst] Deep-diving {debut.title} ({debut.publisher}) "
                f"[Triage: H={triage.baseline_hype}, I={triage.baseline_invest}]..."
            )
            try:
                eval_result = run_skilled_market_analyst(client, debut, prev)
            except Exception as exc:
                print(f"  [Analyst Warning] Fallback to triage for {debut.title}: {exc}")
                eval_result = SkilledHypeEvaluation(
                    hype_score=triage.baseline_hype,
                    invest_score=triage.baseline_invest,
                    confidence="low",
                    skills_triggered=["TriageFallback"],
                    first_appearance_verified=debut.first_appearance_hint or "Ellenőrzésre vár",
                    variant_arbitrage_hu="Standard A borító",
                    analyst_notes_hu=triage.triage_reason_hu,
                )

            # Multimodal Visual Cover Critic Skill (run on deep-dive candidates with cover art)
            if debut.cover_image and not cover_critique:
                vision_res = evaluate_cover_art_skill(client, debut.title, debut.cover_image)
                if vision_res:
                    cover_appeal = vision_res.cover_appeal
                    cover_critique = vision_res.cover_critique_hu
                    if "VisualCoverCritic" not in eval_result.skills_triggered:
                        eval_result.skills_triggered.append("VisualCoverCritic")
        else:
            eval_result = SkilledHypeEvaluation(
                hype_score=triage.baseline_hype,
                invest_score=triage.baseline_invest,
                confidence="low",
                skills_triggered=["FastTriage"],
                first_appearance_verified=debut.first_appearance_hint
                if debut.first_appearance_hint.lower() != "none"
                else "Nincs kiemelt első megjelenés",
                variant_arbitrage_hu="Standard A borító",
                analyst_notes_hu=triage.triage_reason_hu,
            )

        hype_delta = (eval_result.hype_score - prev_hype) if prev_hype is not None else 0
        invest_delta = (eval_result.invest_score - prev_invest) if prev_invest is not None else 0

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
            "cover_image": debut.cover_image,
            "cover_appeal": cover_appeal,
            "cover_critique": cover_critique,
            "hype": eval_result.hype_score,
            "invest": eval_result.invest_score,
            "hype_score": eval_result.hype_score,
            "investment_score": eval_result.invest_score,
            "hype_delta": hype_delta,
            "invest_delta": invest_delta,
            "times_seen": times_seen,
            "scores_confidence": eval_result.confidence,
            "skills_triggered": eval_result.skills_triggered,
            "variant_tip": eval_result.variant_arbitrage_hu,
            "status": prev.get("status", "review") if prev else "review",
            "verification_status": "skilled_agent_analyzed" if needs_deep else "triaged_candidate",
            "paid": prev.get("paid", "") if prev else "",
            "notes": eval_result.analyst_notes_hu,
            "source": source_url,
            "source_url": source_url,
            "sourceType": "ComicReleases Solicitations + Skilled AI Agent",
            "checked_at": today.isoformat(),
            "first_appearance": eval_result.first_appearance_verified,
            "actual_sales": prev.get("actual_sales", []) if prev else [],
            "reviewRequired": True,
            "demo": False,
        }
        time.sleep(0.35)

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
        "source": "ComicReleases.com Solicitations + Skilled Multi-Agent Pipeline",
        "candidateCount": len(ranked_comics),
        "deepDivedCount": deep_dived_count,
        "reusedFromMemoryCount": reused_count,
        "errors": errors,
        "comics": ranked_comics,
        "note": "Skilled AI ágens által elemzett #1 megjelenések (Triage + Key Forensics + Creator Pedigree + Variant Arbitrage + Vision Critic + Stateful Memory).",
    }

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[Done] Wrote {len(ranked_comics)} #1 issues (deep-dived: {deep_dived_count}, memory-reused: {reused_count}, errors: {len(errors)})"
    )

    send_breakout_alerts(ranked_comics)


if __name__ == "__main__":
    main()