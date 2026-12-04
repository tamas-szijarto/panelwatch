#!/usr/bin/env python3
"""
Distributor FOC (Final Order Cutoff) sources for PanelWatch.

Lunar Distribution (DC, Image, Vault, Mad Cave, Titan and many indies) publishes its
weekly FOC product lists publicly at https://www.lunardistribution.com/?foc=MM/DD/YYYY.
Every product tile carries the exact distributor FOC and in-store date, which is more
reliable than the publisher solicitation (dates often shift after solicitation).

Penguin Random House Comics (Marvel, BOOM!, Dark Horse, IDW, Oni...) publishes public FOC
title lists (e.g. https://prhcomics.com/dynamic-titlelist/comics-foc-date-one-week/). The
list is loaded through the site's public WordPress AJAX endpoint (anonymous nonce), which
also accepts a wider FOC date range, so one query covers past and upcoming FOC weeks.
"""

from __future__ import annotations

import html
import http.cookiejar
import json
import re
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from html.parser import HTMLParser
from typing import Callable, Optional

LUNAR_BASE = "https://www.lunardistribution.com/"
LUNAR_SOURCE = "Lunar Distribution"
PRH_AJAX = "https://prhcomics.com/wp/wp-admin/admin-ajax.php"
PRH_FOC_PAGE = "https://prhcomics.com/dynamic-titlelist/comics-foc-date-one-week/"
PRH_SOURCE = "Penguin Random House Comics"
# Verified against the overlap with solicitation data (IM = Image, DC = DC, VL = Vault); other
# codes are not guessed and fall back to "Independent".
LUNAR_PUBLISHERS = {"IM": "Image", "DC": "DC", "VL": "Vault"}
_MON = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}

_ISSUE_ONE_RE = re.compile(r"^(?P<series>.+?)\s*#\s*1(?!\d)(?P<rest>.*)$")
_RATIO_RE = re.compile(r"\b(?:INC\s+)?1\s*:\s*(\d{2,4})\b")
# Retailer-only products, signed/graded exclusives and multi-issue packs are not covers.
_ONE_SHOT_RE = re.compile(r"\bONE[\s-]?SHOT\b")
_REPRINT_RE = re.compile(r"\b(?:FACSIMILE|REPRINT|\d+(?:ND|RD|TH)\s+PTG|PRINTING)\b")
# Later printings (2nd/3rd printing) signal a sell-out of the original #1.
_PRINTING_RE = re.compile(r"\b(?:\d+(?:ST|ND|RD|TH)\s+(?:PTG|PRINTING)|(?:SECOND|THIRD|FOURTH|FIFTH)\s+PRINTING|NEW\s+PTG)\b")
# Per-source fetch statistics for the source-health check.
STATS: dict[str, dict[str, int]] = {}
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


def _named_date(raw: str) -> str:
    """'Dec 07, 2026' -> '2026-12-07'"""
    m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(\d{4})", raw or "")
    if not m or m.group(1).lower() not in _MON:
        return ""
    try:
        return date(int(m.group(3)), _MON[m.group(1).lower()], int(m.group(2))).isoformat()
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
                "image": a.get("data-img", ""),
                "creators": " ".join(html.unescape(a.get("data-creators", "")).split()),
                "price": a.get("data-retail", ""),
                # Lunar item codes carry the publisher in characters 5-6 ('1126VL1138' -> VL = Vault).
                "publisher": LUNAR_PUBLISHERS.get((a.get("data-code", "") or "")[4:6], ""),
            }
        )


def parse_lunar_products(page_html: str) -> list[dict[str, str]]:
    parser = _LunarProductParser()
    parser.feed(page_html)
    return parser.products


def _strip_tags(fragment: str) -> str:
    return " ".join(html.unescape(re.sub(r"<[^>]+>", " ", fragment)).split())


def parse_prh_products(content_html: str) -> list[dict[str, str]]:
    """Parses PRH title-list HTML (one <article> per product)."""
    out: list[dict[str, str]] = []
    for art in re.findall(r"<article>(.*?)</article>", content_html, re.S):
        title_m = re.search(r'titlelist-meta-title"[^>]*>(.*?)</div>', art, re.S)
        if not title_m:
            continue
        foc = instore = ""
        for block in re.findall(r'titlelist-meta-onsale"[^>]*>(.*?)</div>', art, re.S):
            text = _strip_tags(block)
            if text.upper().startswith("FOC"):
                foc = _named_date(text)
            elif text.lower().startswith("on sale"):
                instore = _named_date(text)
        freq_m = re.search(r'series-frequency"[^>]*>(.*?)</div>', art, re.S)
        div_m = re.search(r'titlelist-meta-division[^"]*"[^>]*>(.*?)</div>', art, re.S)
        isbn_m = re.search(r'titlelist-meta-isbn"[^>]*>\s*(\d+)', art)
        author_m = re.search(r'titlelist-meta-author"[^>]*>(.*?)</div>', art, re.S)
        price_m = re.search(r'titlelist-meta-price"[^>]*>(.*?)</div>', art, re.S)
        authors = [
            " ".join(html.unescape(a).split())
            for a in re.findall(r'</span>\s*([^<]+?)\s*</a>', author_m.group(1))
        ] if author_m else []
        out.append(
            {
                "title": _strip_tags(title_m.group(1)),
                "foc": foc,
                "instore": instore,
                "code": isbn_m.group(1) if isbn_m else "",
                "frequency": _strip_tags(freq_m.group(1)).replace("Series Frequency:", "").strip() if freq_m else "",
                "publisher": _strip_tags(div_m.group(1)) if div_m else "",
                "authors": ", ".join(authors),
                "price": (re.search(r"\$\s*[\d.]+", _strip_tags(price_m.group(1))) or [""])[0] if price_m else "",
            }
        )
    return out


def _cover_label(rest: str) -> str:
    """'(OF 5) CVR I INC 1:25 RAFAEL ALBUQUERQUE CARD STOCK VAR' -> 'CVR I INC 1:25 RAFAEL ...'"""
    rest = re.sub(r"\((?:OF\s+\d+|MR|NET|RES)\)", "", rest).strip(" -")
    return " ".join(rest.split())


_COVER_LETTER_RE = re.compile(r"\b(?:CVR|COVER)\s+([A-Z])\b")
_ITEM_CODE_RE = re.compile(r"^\d{17}$")


def _cover_codes(items: list[dict[str, str]]) -> list[dict[str, str]]:
    """
    Cover letter -> 17-digit item code for the #1 covers of one series, sorted by letter.
    Needs Cover A plus a shared UPC prefix and issue number, otherwise returns [].
    """
    found: dict[str, dict[str, str]] = {}
    for i in items:
        m = _ISSUE_ONE_RE.match(i["title"])
        letter = _COVER_LETTER_RE.search(i["title"])
        code = str(i.get("code") or "")
        if m and letter and _ITEM_CODE_RE.match(code):
            found.setdefault(letter.group(1), {"letter": letter.group(1), "label": _cover_label(m.group("rest")), "code": code})
    if "A" not in found or len(found) < 2:
        return []
    shared = found["A"]["code"][:15]  # 12-digit UPC + 3-digit issue
    covers = [found[k] for k in sorted(found) if found[k]["code"][:15] == shared]
    return covers if len(covers) >= 2 else []


def _short_publisher(name: str, code_publisher: str = "") -> str:
    """'Dark Horse Comics' -> 'Dark Horse', 'IDW Publishing' -> 'IDW' (the names used on the cards)."""
    low = (name or "").lower()
    for pattern, short in ((r"marvel", "Marvel"), (r"dark horse", "Dark Horse"), (r"\bidw\b", "IDW"), (r"boom", "BOOM!"),
                           (r"\boni\b", "Oni Press"), (r"vault", "Vault"), (r"\bimage\b", "Image"), (r"\bdc\b", "DC")):
        if re.search(pattern, low):
            return short
    return code_publisher or (name or "").strip() or "Independent"


def _price(items: list[dict[str, str]]) -> float:
    for i in items:
        m = re.search(r"\$\s*(\d+(?:\.\d{1,2})?)", i.get("price", ""))
        if m:
            return float(m.group(1))
    return 0.0


def _listing(items: list[dict[str, str]], main: Optional[dict[str, str]], source: str) -> dict:
    """What a distributor knows about a series: used to track #1s the solicitation scraper lacks."""
    first = main or items[0]
    m = _ISSUE_ONE_RE.match(first["title"])
    series = " ".join(m.group("series").split()) if m else first["title"]
    titles = [i["title"] for i in items]
    foc = first.get("foc", "")
    if source == PRH_SOURCE:
        link = f"https://prhcomics.com/book/?isbn={first.get('code', '')}" if first.get("code") else PRH_FOC_PAGE
    else:
        y, mo, d = (foc.split("-") + ["", "", ""])[:3] if foc else ("", "", "")
        link = f"{LUNAR_BASE}?foc={mo}/{d}/{y}" if y else LUNAR_BASE
    return {
        "title": f"{series} #1",
        "publisher": _short_publisher(first.get("publisher", ""), first.get("publisher", "") if source != PRH_SOURCE else ""),
        "price": _price([first] + items),
        "creators": first.get("creators", ""),  # Lunar: '(W) .. (A) .. (CA) ..'
        "authors": first.get("authors", ""),  # PRH: names without roles
        "link": link,
        "image": first.get("image", ""),
        "has_letters": any(_COVER_LETTER_RE.search(t) for t in titles),
        "has_cover_a": any(re.search(r"\b(?:CVR|COVER)\s+A\b", t) for t in titles),
    }


def _cover_images(items: list[dict[str, str]]) -> list[dict[str, str]]:
    """Lunar cover tiles carry an image each: [{letter, label, url}] sorted by letter, Cover A first."""
    found: dict[str, dict[str, str]] = {}
    for i in items:
        m, letter = _ISSUE_ONE_RE.match(i["title"]), _COVER_LETTER_RE.search(i["title"])
        if m and i.get("image") and letter:
            found.setdefault(letter.group(1), {"letter": letter.group(1), "label": _cover_label(m.group("rest")), "url": i["image"]})
    if not found and len(items) == 1 and items[0].get("image"):
        return [{"letter": "A", "label": "COVER A", "url": items[0]["image"]}]
    return [found[k] for k in sorted(found)] if "A" in found else []


def build_foc_index(products: list[dict[str, str]], source: str = LUNAR_SOURCE) -> dict[str, dict]:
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
    for key, all_items in grouped.items():
        printings = [i for i in all_items if _PRINTING_RE.search(i["title"])]
        originals = [i for i in all_items if not _PRINTING_RE.search(i["title"])]
        # Dates and covers come from the original printing; later printings are tracked apart.
        items = originals or all_items
        main = next((i for i in items if re.search(r"\b(?:CVR|COVER)\s+A\b", i["title"])), None)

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
            if not label or label in seen or re.search(r"\b(?:CVR|COVER)\s+A\b", label):
                continue
            seen.add(label)
            r = _RATIO_RE.search(label)
            variants.append((int(r.group(1)) if r else 0, label))
        variants.sort(key=lambda v: -v[0])
        covers = _cover_codes(items)
        listing = _listing(items, main, source)
        titles = [i["title"] for i in items]
        index[key] = {
            # Distributor classification: a one-shot or a facsimile/reprint is not a new series.
            "one_shot": any(_ONE_SHOT_RE.search(t) for t in titles)
            or any(_ONE_SHOT_RE.search(i.get("frequency", "").upper()) for i in items),
            "reprint": all(_REPRINT_RE.search(t) for t in titles),
            "only_later_printings": not originals,
            "printings": [
                {"label": label, "foc": foc_p, "instore": instore_p, "source": source}
                for label, foc_p, instore_p in sorted(
                    {(_PRINTING_RE.search(i["title"]).group(0), i["foc"], i["instore"]) for i in printings},
                    key=lambda t: (t[1], t[0]),
                )
            ],
            "foc": foc,
            "instore": instore,
            "title": (main or items[0])["title"],
            "cover_codes": covers,
            "listing": listing,
            "cover_images": _cover_images(items),
            "variants": [label for _, label in variants],
            "ratio_variants": [label for ratio, label in variants if ratio],
            "source": source,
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
    STATS["lunar"] = {"pages": ok_pages, "products": len(products), "series": len(index)}
    print(f"[FOC] Lunar Distribution: {ok_pages} weeks read, {len(products)} products, {len(index)} #1 series")
    return index


def _prh_opener() -> urllib.request.OpenerDirector:
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    opener.addheaders = [
        ("User-Agent", "Mozilla/5.0 (X11; Linux x86_64) PanelWatch/3.5"),
        ("Referer", PRH_FOC_PAGE),
        ("X-Requested-With", "XMLHttpRequest"),
    ]
    return opener


def _prh_post(opener: urllib.request.OpenerDirector, data: dict[str, str], timeout: int = 40) -> dict:
    body = urllib.parse.urlencode(data).encode("utf-8")
    with opener.open(PRH_AJAX, data=body, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_prh_foc_index(
    today: date,
    weeks_back: int = 4,
    weeks_ahead: int = 12,
    rows: int = 100,
    max_pages: int = 30,
    pause_s: float = 0.5,
    post: Optional[Callable[[dict[str, str]], dict]] = None,
) -> dict[str, dict]:
    """
    Reads PRH Comics' public FOC title list for a FOC date range (default: 4 weeks back to
    12 weeks ahead, which includes the 'FOC date one week out' list). Never raises.
    """
    start_d = today - timedelta(weeks=weeks_back)
    end_d = today + timedelta(weeks=weeks_ahead)
    try:
        if post is None:
            opener = _prh_opener()
            post = lambda data: _prh_post(opener, data)  # noqa: E731
        nonce = post({"action": "get_nonce"}).get("nonce", "")
        params = json.dumps(
            {
                "catSetId": "CM",
                "catUri": "all-categories-comics",
                "focDateFrom": urllib.parse.quote(start_d.strftime("%m/%d/%Y"), safe=""),
                "focDateTo": urllib.parse.quote(end_d.strftime("%m/%d/%Y"), safe=""),
                "sort": ["name"],
                "dir": ["asc"],
            }
        )
        products: dict[str, dict[str, str]] = {}
        start = 0
        for _ in range(max_pages):
            resp = post(
                {
                    "product_load_nonce": nonce,
                    "action": "get_product_list",
                    "postType": "dynamic-titlelist",
                    "postId": "15498",
                    "isbns": "[]",
                    "params": params,
                    "filters": "",
                    "layout": "list",
                    "start": str(start),
                    "rows": str(rows),
                    "sort": "",
                }
            )
            if not resp.get("success"):
                raise RuntimeError("PRH title list request was rejected")
            data = resp.get("data") or {}
            for p in parse_prh_products(data.get("content") or ""):
                products.setdefault(p["code"] or f"{p['title']}|{p['foc']}", p)
            if not data.get("more"):
                break
            start = int(data.get("next_start_limit") or start + rows)
            time.sleep(pause_s)
        index = build_foc_index(list(products.values()), source=PRH_SOURCE)
        STATS["prh"] = {"products": len(products), "series": len(index)}
        print(f"[FOC] PRH Comics: {len(products)} products ({start_d} -> {end_d}), {len(index)} #1 series")
        return index
    except Exception as exc:
        STATS["prh"] = {"products": 0, "series": 0}
        print(f"[FOC] PRH Comics FOC list skipped: {exc}")
        return {}
