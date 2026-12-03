# ... existing code ...
LITE_MODELS = [
    os.getenv("GEMINI_EXTRACTOR_MODEL", "gemini-3.5-flash-lite"),
    "gemini-2.5-flash-lite",
    "gemini-2.5-flash",
]
_lite_cycle = itertools.cycle(LITE_MODELS)

FRONTIER_MODELS = [
    os.getenv("GEMINI_ANALYST_MODEL", "gemini-4-hydrogen"),
    "gemini-3-flash-preview",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
]

MAX_LATEST_POSTS = int(os.getenv("PANELWATCH_MAX_POSTS", "30"))
DEEP_DIVE_THRESHOLD = int(os.getenv("PANELWATCH_DEEP_DIVE_THRESHOLD", "6"))
MAX_DEEP_DIVE_CANDIDATES = int(os.getenv("PANELWATCH_MAX_DEEP_DIVES", "24"))
# ... existing code ...
def scout_solicitation_posts(today: date, max_latest_posts: int = 30) -> list[dict[str, str]]:
    """
    Discovers solicitation posts and month archive pages (e.g. /category/solicitations/2027/2027-02/)
    across all comic publishers from comicreleases.com.
    """
    discovered: dict[str, dict[str, str]] = {}

    target_month_tokens: set[str] = set()
    target_ym_paths: list[tuple[int, int, str]] = []
    y, m = today.year, today.month
    for _ in range(4):
        dt = date(y, m, 1)
        m_name = dt.strftime("%B").lower()
        target_month_tokens.add(f"{m_name} {y}")
        target_month_tokens.add(f"{m_name}-{y}")
        target_month_tokens.add(f"{y}-{m:02d}")
        target_ym_paths.append((y, m, f"/category/solicitations/{y}/{y}-{m:02d}/"))
        m += 1
        if m > 12:
            m = 1
            y += 1

    # Seed target solicitation month archive pages directly first (e.g. /category/solicitations/2027/2027-02/)
    for yr, mo, rel_archive in target_ym_paths:
        archive_url = urljoin(BASE_URL, rel_archive)
        month_label = f"{date(yr, mo, 1).strftime('%B %Y')} Solicitations"
        discovered[archive_url] = {"url": archive_url, "title": month_label}

    def _consider_candidate(href: str, title: str, allow_month_archive: bool = False) -> None:
        clean_href = urljoin(BASE_URL, href).split("#")[0].rstrip("/") + "/"
        clean_title = " ".join((title or "").split())
        if not clean_href.startswith(BASE_URL):
            return
        if any(
            seg in clean_href
            for seg in ("/category/", "/tag/", "/author/", "/page/", "/wp-", "/feed/")
        ):
            if not (allow_month_archive and "/category/solicitations/" in clean_href):
                return
        combined = f"{clean_href.lower()} {clean_title.lower()}"
        has_solicit_kw = any(
            kw in combined
            for kw in (
                "solicitation",
                "solicits",
                "dc connect",
                "marvel",
                "dark horse",
                "image",
                "idw",
                "boom",
                "dynamite",
                "oni press",
                "dstlry",
                "mad cave",
                "vault",
                "ablaze",
                "aftershock",
                "awa",
            )
        )
        if not has_solicit_kw and "/category/solicitations/" not in clean_href:
            return
        if not any(tok in combined for tok in target_month_tokens):
            return
        if clean_href not in discovered or len(clean_title) > len(discovered[clean_href]["title"]):
            discovered[clean_href] = {"url": clean_href, "title": clean_title or clean_href}

    # 1. Scrape target month solicitation archive pages for all publisher solicitation links
    for yr, mo, rel_archive in target_ym_paths:
        archive_url = urljoin(BASE_URL, rel_archive)
        try:
            a_html = fetch_url(archive_url, timeout=20)
            a_parser = PageParser(archive_url)
            a_parser.feed(a_html)
            for link in a_parser.links:
                _consider_candidate(link["href"], link["text"], allow_month_archive=False)
        except Exception as exc:
            print(f"[Scout] Month archive {archive_url} skipped: {exc}")

    # 2. Check Solicitations RSS feed
    try:
        feed_xml = fetch_url(SOLICITATIONS_FEED, timeout=15)
        root = ET.fromstring(feed_xml)
        for item in root.findall(".//item"):
            link_el = item.find("link")
            title_el = item.find("title")
            if link_el is not None and link_el.text:
                _consider_candidate(
                    link_el.text.strip(),
                    (title_el.text if title_el is not None else "") or "",
                    allow_month_archive=True,
                )
    except Exception as exc:
        print(f"[Scout] Solicitations RSS skipped: {exc}")

    # 3. Scan Solicitations index pages 1..8 so major & indie publishers are discovered
    for page_num in range(1, 9):
        if len(discovered) >= max_latest_posts:
            break
        idx_url = (
            SOLICITATIONS_INDEX if page_num == 1 else f"{SOLICITATIONS_INDEX}page/{page_num}/"
        )
        try:
            html = fetch_url(idx_url, timeout=20)
            parser = PageParser(idx_url)
            parser.feed(html)
            for link in parser.links:
                _consider_candidate(link["href"], link["text"], allow_month_archive=True)
                if len(discovered) >= max_latest_posts:
                    break
        except Exception as exc:
            print(f"[Scout] Page {page_num} skipped: {exc}")

    # Prioritize individual publisher solicitation posts ahead of broad month index pages
    posts_list = list(discovered.values())
    posts_list.sort(
        key=lambda p: (
            1 if "/category/solicitations/" in p["url"] and re.search(r"/\d{4}-\d{2}/?$", p["url"]) else 0,
            p["title"],
        )
    )
    return posts_list[:max_latest_posts]
# ... existing code ...
        # Purely deterministic rule-based extraction (no AI extractor calls)
        debuts = extract_debuts_deterministically(
            post_url=post_url,
            post_title=post_title,
            clean_text=clean_text,
            parser=parser,
            win_start=today,
            win_end=win_end,
        )
        mode_tag = "Deterministic"

        cov_total = 0
        for d in debuts:
            primary_cov, fallback_cov, gallery = match_cover_gallery(d, parser, clean_text)
            cov_total += len(gallery)
            extracted_items.append((d, post_url, primary_cov, fallback_cov, gallery))

        print(
            f"[Extractor {idx}/{len(posts)}] [{mode_tag}] Found {len(debuts)} #1 candidates ({cov_total} cover & variant images resolved)"
        )

        post_cache[post_url] = {
            "schema": 39,
            "sha256": content_hash,
            "updated_at": today.isoformat(),
            "debuts": [d.model_dump() for d in debuts],
        }
# ... existing code ...
        "source": "ComicReleases.com Solicitations + Pure Deterministic Extractor + Gemini Frontier Agent v3.5",
        "candidateCount": len(ranked_comics),
        "deepDivedCount": len(analyst_map),
        "reusedFromMemoryCount": reused_count,
        "postCacheHits": cache_hits,
        "errors": errors,
        "comics": ranked_comics,
        "note": "PanelWatch v3.5 — Tisztán determinisztikus #1 kinyerő (AI nélkül) és Frontier elemzővel.",
    }
# ... existing code ...