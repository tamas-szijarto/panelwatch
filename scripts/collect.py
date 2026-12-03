#!/usr/bin/env python3
"""
PanelWatch Agentic Collector & Analyst
--------------------------------------
1. Scout Phase: Discovers publisher solicitation pages for the upcoming 2-month window
   on comicreleases.com.
2. Extractor Agent: Parses raw publisher solicitation text into structured #1 debut candidates,
   filtering out reprints, facsimiles, one-shots, and trade paperbacks.
3. Market & Hype Analyst Agent: Uses Gemini with Google Search grounding to investigate
   each #1 candidate for first appearances, creative team pedigree, ratio variants, and
   pre-sale hype, outputting Hungarian-language analytical notes and 1-10 scores.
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
from urllib.parse import urljoin, urlencode

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "data" / "releases.json"

BASE_URL = "https://www.comicreleases.com"
SOLICITATIONS_INDEX = "https://www.comicreleases.com/category/solicitations/"
WP_API_POSTS = "https://www.comicreleases.com/wp-json/wp/v2/posts"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
}

MODEL_ID = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")


class PageParser(HTMLParser):
    """Extracts links and clean readable text from WordPress solicitation pages."""

    def __init__(self) -> None:
        super().__init__()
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
        if tag in ("article", "main") or "entry-content" in classes or "post-content" in classes:
            self._in_main_content = True

        if tag == "a" and self._skip_depth == 0:
            self._cur_link = {"href": attr_dict.get("href", ""), "text": ""}
            self.links.append(self._cur_link)

        if tag == "img" and self._skip_depth == 0:
            src = attr_dict.get("data-src") or attr_dict.get("src") or ""
            if src and not src.startswith("data:") and "logo" not in src.lower() and "icon" not in src.lower():
                self._text_chunks.append(f"\n[COVER_IMG: {src}]\n")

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


def html_to_clean_text(html: str) -> str:
    parser = PageParser()
    parser.feed(html)
    return parser.get_clean_text()


def target_months(today: date, months_ahead: int = 2) -> list[tuple[int, int, str]]:
    """Returns [(year, month, 'Month YYYY'), ...] for the current + next N months."""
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


class ExtractedDebut(BaseModel):
    title: str = Field(description="Series title normalized to end with ' #1', e.g., 'Absolute Batman #1'")
    publisher: str = Field(description="Normalized publisher name, e.g., Marvel, DC, Image, BOOM!, IDW, Dark Horse, Dynamite, Oni Press, DSTLRY, Mad Cave, Vault")
    release_date: str = Field(description="ISO date YYYY-MM-DD if stated in solicitation, otherwise best estimate in YYYY-MM-DD")
    price: float = Field(description="Cover price in USD as float, e.g. 4.99. Default 4.99 if missing.")
    writer: str = Field(description="Writer name(s), comma-separated")
    artist: str = Field(description="Interior artist / penciler name(s), comma-separated")
    covers: str = Field(description="Main cover artist and notable variant artists")
    cover_image: str = Field(description="Direct URL from [COVER_IMG: ...] matching this #1 issue's cover art, or empty string if none")
    ratio: str = Field(description="Incentive ratio variants mentioned (e.g., '1:25, 1:50, 1:100'), or empty string if none")
    first_appearance_hint: str = Field(description="Exact details of any 1st appearance, debut, or origin mentioned in blurb, or 'none'")
    is_true_series_launch: bool = Field(
        description="True ONLY if this is a brand new ongoing or limited/mini-series #1. False for one-shots, annuals, facsimiles, reprints, director's cuts, or TPBs."
    )
    blurb_summary: str = Field(description="Concise 1-2 sentence English summary of the solicitation pitch")


class PublisherSolicitationBatch(BaseModel):
    publisher: str
    debuts: List[ExtractedDebut]


class HypeEvaluation(BaseModel):
    hype_score: int = Field(ge=1, le=10, description="1-10 organic collector & reader buzz score")
    invest_score: int = Field(ge=1, le=10, description="1-10 key issue / speculator / ratio variant potential score")
    confidence: Literal["low", "medium", "high"]
    first_appearance_verified: str = Field(
        description="Confirmed character debut/key status in Hungarian (e.g., 'Első teljes megjelenés: ...' or 'Nincs megerősített új karakter')"
    )
    analyst_notes_hu: str = Field(
        description="Concise 2-3 sentence Hungarian market & creative analysis explaining the scores, creative pedigree, and ratio/speculation catalysts."
    )


def scout_solicitation_posts(today: date) -> list[dict[str, str]]:
    """Discovers solicitation posts via WordPress REST API first, with HTML scraping fallback."""
    months = target_months(today, months_ahead=2)
    month_labels = [label.lower() for _, _, label in months]
    print(f"[Scout] Looking for solicitation posts matching: {month_labels}")

    discovered: dict[str, dict[str, str]] = {}

    # 1. Primary: WordPress REST API (fast, clean JSON, includes rendered post HTML)
    try:
        params = urlencode({"search": "Solicitations", "per_page": 50, "orderby": "date", "order": "desc"})
        api_url = f"{WP_API_POSTS}?{params}"
        raw_json = fetch_html(api_url)
        posts_data = json.loads(raw_json)
        print(f"[Scout] WP REST API returned {len(posts_data)} candidate posts")

        for item in posts_data:
            link = item.get("link", "")
            title_html = item.get("title", {}).get("rendered", "")
            title = " ".join(html_to_clean_text(title_html).split())
            content_html = item.get("content", {}).get("rendered", "")

            if "solicitation" not in title.lower() and "solicitation" not in link.lower():
                continue

            if any(ml in title.lower() or ml.replace(" ", "-") in link.lower() for ml in month_labels):
                discovered[link] = {
                    "url": link,
                    "title": title,
                    "clean_text": html_to_clean_text(content_html),
                }
    except Exception as exc:
        print(f"[Scout] WP REST API fallback triggered ({exc})")

    # 2. Fallback: Crawl HTML index pages if REST API returned nothing
    if not discovered:
        candidate_index_urls = [
            SOLICITATIONS_INDEX,
            f"{BASE_URL}/solicitations/",
            BASE_URL,
        ]
        for y, m, _ in months:
            candidate_index_urls.append(f"{BASE_URL}/category/solicitations/{y}/{y}-{m:02d}/")

        for index_url in candidate_index_urls:
            try:
                html = fetch_html(index_url)
                parser = PageParser()
                parser.feed(html)
                print(f"[Scout] Crawled {index_url} -> {len(parser.links)} links")
                for link in parser.links:
                    href = urljoin(BASE_URL, link["href"])
                    text = " ".join(link["text"].split())
                    if not href.startswith(BASE_URL) or "/category/" in href or "/tag/" in href:
                        continue
                    if "solicitation" not in href.lower() and "solicitation" not in text.lower():
                        continue
                    if any(ml in text.lower() or ml.replace(" ", "-") in href.lower() for ml in month_labels):
                        discovered[href] = {"url": href, "title": text, "clean_text": ""}
            except Exception as exc:
                print(f"[Scout] Skipping index {index_url}: {exc}")

    return list(discovered.values())


def autonomous_search_scout_debuts(
    client: genai.Client, today: date, win_end: date
) -> list[ExtractedDebut]:
    """
    Fallback Agent: Uses Gemini + Google Search grounding to find upcoming #1 comic debuts
    on comicreleases.com and major publishers if direct HTTP scraping is blocked or empty.
    """
    months = target_months(today, months_ahead=2)
    month_str = ", ".join(label for _, _, label in months)
    print(f"[Autonomous Scout] Searching web & comicreleases.com for #1 debuts in: {month_str}")

    search_prompt = f"""
Use Google Search to find upcoming brand-new #1 comic book series launches (ongoing or mini-series)
from Marvel, DC, Image, BOOM!, IDW, Dark Horse, Dynamite, Oni Press, DSTLRY, Mad Cave, and Vault
releasing in {month_str} (between {today.isoformat()} and {win_end.isoformat()}).
Prioritize results from comicreleases.com solicitations and official publisher solicitation announcements.

Exclude one-shots, annuals, facsimiles, reprints, and trade paperbacks.
List at least 15-25 real upcoming #1 series launches with their exact title (ending in ' #1'),
publisher, release date (YYYY-MM-DD), cover price, writer, artist, cover artists, ratio variants,
and any first appearance clues.
"""
    grounded = client.models.generate_content(
        model=MODEL_ID,
        contents=search_prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=0.2,
        ),
    )

    struct = client.models.generate_content(
        model=MODEL_ID,
        contents=f"Extract the upcoming #1 comic series launches from this research into the structured JSON schema:\n\n{grounded.text}",
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=PublisherSolicitationBatch,
            temperature=0.1,
        ),
    )
    batch = PublisherSolicitationBatch.model_validate_json(struct.text)
    return [d for d in batch.debuts if d.is_true_series_launch]


def analyze_hype_with_search_agent(
    client: genai.Client, debut: ExtractedDebut
) -> HypeEvaluation:
    """Uses Gemini + Google Search grounding to cross-verify hype and key status."""
    research_prompt = f"""
You are a senior comic book market analyst evaluating an upcoming #1 debut for PanelWatch.
Use Google Search to verify real collector buzz, creative team track record, character first appearances, and variant incentives for this comic:

- Title: {debut.title}
- Publisher: {debut.publisher}
- Release Date: {debut.release_date}
- Writer: {debut.writer}
- Artist: {debut.artist}
- Covers / Ratios: {debut.covers} | {debut.ratio}
- Solicitation Clue: {debut.first_appearance_hint}
- Blurb: {debut.blurb_summary}

Research what comic collectors are saying about this #1 (e.g., Key Collector alerts, Reddit r/comicbookcollecting or r/ComicBookSpeculation, eBay pre-sale heat, superstar writer/artist debut, or major franchise relaunch).

Provide:
1. hype_score (1-10): Reader & social media anticipation.
2. invest_score (1-10): Speculative/key issue potential (first appearances, low-print indie #1, high-ratio incentives).
3. confidence: 'high' if strong search evidence found, 'medium' if moderate, 'low' if minimal chatter.
4. first_appearance_verified: Short Hungarian summary of any confirmed 1st appearance or key milestone.
5. analyst_notes_hu: Concise, objective 2-3 sentence analysis in Hungarian explaining the hype/investment thesis and noting that human verification before purchase is advised.
"""
    grounded_resp = client.models.generate_content(
        model=MODEL_ID,
        contents=research_prompt,
        config=types.GenerateContentConfig(
            tools=[{"google_search": {}}],
            temperature=0.2,
        ),
    )

    struct_resp = client.models.generate_content(
        model=MODEL_ID,
        contents=f"Convert this comic market evaluation into the required JSON structure:\n\n{grounded_resp.text}",
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=HypeEvaluation,
            temperature=0.0,
        ),
    )
    return HypeEvaluation.model_validate_json(struct_resp.text)


def stable_id(publisher: str, title: str, release_date: str) -> str:
    digest = hashlib.sha256(f"{publisher}|{title}|{release_date}".encode("utf-8")).hexdigest()[:12]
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

    print(f"[PanelWatch Agent] Window: {today.isoformat()} -> {win_end.isoformat()}")
    posts = scout_solicitation_posts(today)
    print(f"[Scout] Discovered {len(posts)} solicitation posts on comicreleases.com")

    all_comics: dict[str, dict] = {}
    errors: list[dict] = []

    work_items: list[tuple[str, str, list[ExtractedDebut]]] = []

    for post in posts:
        post_url = post["url"]
        post_title = post["title"]
        print(f"[Extractor] Processing: {post_title} ({post_url})")
        try:
            clean_text = post.get("clean_text") or html_to_clean_text(fetch_html(post_url))
            print(f"  -> Extracted {len(clean_text)} chars of solicitation text")

            debuts = extract_debuts_with_agent(
                client=client,
                post_url=post_url,
                post_title=post_title,
                clean_text=clean_text,
                win_start=today,
                win_end=win_end,
            )
            print(f"  -> Found {len(debuts)} #1 candidates")
            work_items.append((post_url, post_title, debuts))
        except Exception as exc:
            print(f"  [Error] {post_title}: {exc}")
            errors.append({"publisher": post_title, "url": post_url, "error": str(exc)[:240]})

    # If direct scraping yielded 0 debuts (e.g. Cloudflare 403 on GitHub Actions IP), use Search Scout Agent
    if not any(debuts for _, _, debuts in work_items):
        try:
            fallback_debuts = autonomous_search_scout_debuts(client, today, win_end)
            print(f"[Autonomous Scout] Found {len(fallback_debuts)} #1 candidates via Search Grounding")
            work_items.append((SOLICITATIONS_INDEX, "ComicReleases / Search-Grounded Solicitations", fallback_debuts))
        except Exception as exc:
            print(f"[Autonomous Scout Error] {exc}")
            errors.append({"publisher": "Autonomous Search Scout", "url": SOLICITATIONS_INDEX, "error": str(exc)[:240]})

    for post_url, post_title, debuts in work_items:
        for debut in debuts:
            try:
                rel_dt = date.fromisoformat(debut.release_date)
                # Allow a 30-day buffer around the window so valid solicitations aren't dropped
                if rel_dt < date.fromordinal(today.toordinal() - 30) or rel_dt > date.fromordinal(win_end.toordinal() + 31):
                    print(f"  -> Skipping {debut.title} (date {debut.release_date} outside window)")
                    continue
            except ValueError:
                debut.release_date = today.isoformat()

            cid = stable_id(debut.publisher, debut.title, debut.release_date)
            if cid in all_comics:
                continue

            print(f"  [Analyst] Researching hype for {debut.title} ({debut.publisher})...")
            eval_result = analyze_hype_with_search_agent(client, debut)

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
                "ratio": debut.ratio,
                "hype": eval_result.hype_score,
                "invest": eval_result.invest_score,
                "hype_score": eval_result.hype_score,
                "investment_score": eval_result.invest_score,
                "scores_confidence": eval_result.confidence,
                "status": "review",
                "verification_status": "agent_analyzed",
                "paid": "",
                "notes": eval_result.analyst_notes_hu,
                "source": post_url,
                "source_url": post_url,
                "sourceType": "ComicReleases Solicitations + AI Market Agent",
                "checked_at": today.isoformat(),
                "first_appearance": eval_result.first_appearance_verified,
                "actual_sales": [],
                "reviewRequired": True,
                "demo": False,
            }
            time.sleep(0.5)

    ranked_comics = sorted(
        all_comics.values(),
        key=lambda c: (c["hype"] + c["invest"], c["hype"]),
        reverse=True,
    )

    payload = {
        "schemaVersion": 1,
        "updatedAt": datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%dT%H:%M:%S%z"),
        "windowStart": today.isoformat(),
        "windowEnd": win_end.isoformat(),
        "source": "ComicReleases.com Solicitations + Gemini Agentic Hype Analyst",
        "candidateCount": len(ranked_comics),
        "errors": errors,
        "comics": ranked_comics,
        "note": "AI ágens által gyűjtött és elemzett #1 megjelenések (ComicReleases + élő piaci keresés). A pontszámok tájékoztató jellegűek; vásárlás előtt emberi ellenőrzés javasolt.",
    }

    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[Done] Wrote {len(ranked_comics)} ranked #1 issues to {OUT} (errors: {len(errors)})")


if __name__ == "__main__":
    main()