import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from deterministic_extractor import _infer_publisher, extract_debuts_deterministically  # noqa: E402

SAMPLE = """
Image Comics Solicitations for February 2027
DEATH WARD #1
Writer: Benjamin Percy
Artist: Hernán González
Cover A: Jacob Phillips
Cover B 1:25 Andrea Sorrentino
On Sale: 2027-02-03
$4.99 FOC: 2027-01-11
A new villain rises in the first issue of this explosive series, await the fallout.
SOME BOOK ANNUAL #1
Writer: X
$5.99
"""


def test_publisher_uses_whole_words_and_title_first():
    assert _infer_publisher("Image Comics Solicitations", "", "await") == "Image"
    assert _infer_publisher("Unknown", "", "we await the hero") == "Independent"
    assert _infer_publisher("", "https://x/dc-comics-solicitations/", "") == "DC"


def test_extracts_true_first_issue_and_skips_annual():
    out = extract_debuts_deterministically(
        "https://www.comicreleases.com/image-comics-solicitations-february-2027/",
        "Image Comics Solicitations February 2027",
        SAMPLE,
        None,
        date(2027, 1, 1),
        date(2027, 3, 31),
    )
    assert [d.title for d in out] == ["DEATH WARD #1"]
    d = out[0]
    assert d.publisher == "Image"
    assert d.release_date == "2027-02-03"
    assert d.foc_date == "2027-01-11"
    assert d.ratio == "1:25"
    assert d.price == 4.99


def test_slug_alias_and_collected_editions():
    assert _infer_publisher("", "https://x/2026/09/dc-december-2026-solicitations/", "") == "DC"
    text = "Collects Batgirl: Year One #1\nWriter: A\n$4.99\n" + "x" * 150
    assert extract_debuts_deterministically("u", "DC", text, None, date(2026, 12, 1), date(2027, 2, 28)) == []


def test_latest_month_is_detected_dynamically(monkeypatch):
    import collect

    feed = """<rss><channel>
      <item><title>DC February 2027 Solicitations</title><link>https://www.comicreleases.com/2026/11/dc-february-2027-solicitations/</link></item>
      <item><title>Old</title><link>https://www.comicreleases.com/2026/08/dc-november-2026-solicitations/</link></item>
    </channel></rss>"""
    index = '<a href="/category/solicitations/2027/2027-03/">March 2027</a>'

    def fake_fetch(url, timeout=25):
        if url.endswith("/feed/"):
            return feed
        if "/2027-03/" in url:
            return '<a href="/2026/12/marvel-march-2027-solicitations/">Marvel March 2027 Solicitations</a>'
        return index

    monkeypatch.setattr(collect, "fetch_url", fake_fetch)
    posts = collect.scout_solicitation_posts(date(2026, 12, 3), latest_months=2)
    assert collect.latest_solicited_month(posts) == (2027, 3)
    urls = {p["url"] for p in posts}
    assert "https://www.comicreleases.com/2026/12/marvel-march-2027-solicitations/" in urls
    assert "https://www.comicreleases.com/2026/11/dc-february-2027-solicitations/" in urls
    assert not any("november-2026" in u for u in urls)  # older than the latest 2 months


NEIGHBOUR_TEXT = """
Marvel January 2027 Solicitations
SOME NEW HERO #1
Writer(s): ALICE SCRIBE
Artist(s): BOB ARTIST
Cover Artist(s): CARL PAINTER
COVER B BY DAN VARIANT
COVER C BY ERIN INCENTIVE 1:25
32 PGS./Rated T+ …$4.99
A brand new hero rises in a story long enough to count as a real blurb for this book.
[IMG_001: https://img.example/hero-a.jpg | ALT: ]
[IMG_002: https://img.example/hero-b.jpg | ALT: ]
Midnight Universe
MIDNIGHT X-MEN #4
Writer(s): JONATHAN HICKMAN
Artist(s): MATTEO BUFFAGNI
[IMG_003: https://img.example/midnight.jpg | ALT: ]
ONE OFF GAG #1
Writer(s): X
Artist(s): Y
32 PGS./ONE-SHOT/Rated T+ …$4.99
Some text that is long enough to be a blurb for the one shot comic book here.
"""


def test_block_does_not_swallow_neighbouring_books_and_flags_one_shots():
    out = extract_debuts_deterministically(
        "https://www.comicreleases.com/2026/10/marvel-january-2027-solicitations/",
        "Marvel January 2027 Solicitations",
        NEIGHBOUR_TEXT,
        None,
        date(2026, 12, 1),
        date(2027, 2, 28),
    )
    assert [d.title for d in out][0] == "SOME NEW HERO #1"
    d = out[0]
    assert d.kind == "series"
    assert [(x.title, x.kind) for x in out[1:]] == [("ONE OFF GAG #1", "one-shot")]
    assert d.writer == "ALICE SCRIBE"
    assert d.cover_images == ["https://img.example/hero-a.jpg", "https://img.example/hero-b.jpg"]
    assert "MIDNIGHT" not in d.blurb_summary.upper()
    assert d.covers.startswith("CARL PAINTER")
    assert d.suggested_variants[0].startswith("Cover C")  # ratio cover first


def test_collected_and_reprint_lines_are_not_debuts():
    text = (
        "Collecting ULTIMATE X-MEN (2024) #1\nWriter: A\n$4.99\n"
        "Reprinting SECRET WARS (2015) #1\nWriter: B\n$4.99\n" + "x" * 150
    )
    assert extract_debuts_deterministically("u", "Marvel", text, None, date(2026, 12, 1), date(2027, 2, 28)) == []


def test_release_schedule_list_is_not_a_debut_but_supplies_dates():
    text = (
        "Marvel January 2027 Solicitations\n"
        "SPIDER-PUNK #1\nWriter(s): CODY ZIGLAR\nArtist(s): JUSTIN MASON\n32 PGS./Rated T+ …$4.99\n"
        "The punk rock web-slinger returns in a brand-new ongoing series with plenty of noise.\n"
        "FOC 12/14/26, ON-SALE 01/20/27\n"
        "AMAZING SPIDER-MAN #1008\nSPIDER-PUNK #1\nWHAT THE–?! #1\nX-MEN #44\n"
    )
    out = extract_debuts_deterministically(
        "https://www.comicreleases.com/2026/10/marvel-january-2027-solicitations/",
        "Marvel January 2027 Solicitations", text, None, date(2026, 12, 1), date(2027, 2, 28),
    )
    assert [d.title for d in out] == ["SPIDER-PUNK #1"]
    assert out[0].release_date == "2027-01-20"
    assert out[0].foc_date == "2026-12-14"


def test_in_store_slash_dates_are_parsed():
    text = (
        "Image January 2027 Solicitations\nNEW BOOK #1\nWriter: A WRITER\nArtist: B ARTIST\n"
        "In-Store Date: 1/27/2027\n$3.99\nA story long enough to pass the minimum text length check here.\n"
        + "x" * 60
    )
    out = extract_debuts_deterministically("u", "Image January 2027", text, None, date(2026, 12, 1), date(2027, 2, 28))
    assert out[0].release_date == "2027-01-27"


def test_foc_estimate_matches_marvel_schedule():
    import collect

    assert collect.estimate_foc(date(2027, 2, 10)) == date(2027, 1, 11)  # Marvel published FOC
    assert collect.estimate_foc(date(2027, 1, 20)).weekday() == 0  # always a Monday


def test_foc_status_flags_and_expiry():
    import collect

    today = date(2026, 12, 3)
    exact = collect.apply_foc_status({"title": "X #1", "publisher": "DC", "foc_date": "2026-12-07", "release_date": "2027-01-06"}, today, warn_days=7)
    assert (exact["foc_status"], exact["foc_days_left"], exact["foc_estimated"]) == ("soon", 4, False)
    assert collect.apply_foc_status({"foc_date": "2026-12-04"}, today)["foc_status"] == "urgent"
    assert collect.apply_foc_status({"foc_date": "2026-12-02"}, today)["foc_status"] == "expired"
    est = collect.apply_foc_status({"foc_date": "", "release_date": "2027-02-24"}, today)
    assert est["foc_estimated"] is True and est["foc_date"] == "2027-01-25" and est["foc_status"] == "open"
    assert collect.apply_foc_status({"release_date": "2026-12-23"}, today)["foc_status"] == "expired"
    warn = collect.foc_warnings([exact, {"foc_status": "open"}])
    assert [w["foc_date"] for w in warn] == ["2026-12-07"]
    assert "FOC 2026-12-07" in collect.build_alert_text([], warn)


LUNAR_HTML = """
<div class="imageitem productdetail" data-title="ABSOLUTE JUSTICE #1 (OF 5) CVR A JUAN FERREYRA" data-foc="01/11/2027" data-instore="04/07/2027" data-code="A1"></div>
<div class="imageitem productdetail" data-title="ABSOLUTE JUSTICE #1 (OF 5) CVR I INC 1:25 RAFAEL ALBUQUERQUE CARD STOCK VAR" data-foc="01/11/2027" data-instore="04/07/2027" data-code="A2"></div>
<div class="imageitem productdetail" data-title="ABSOLUTE JUSTICE #1 (OF 5) CVR J INC 1:50 ARTGERM VAR" data-foc="01/11/2027" data-instore="04/07/2027" data-code="A3"></div>
<div class="imageitem productdetail" data-title="ABSOLUTE JUSTICE #1 (BUNDLE OF 10) (NET)" data-foc="01/04/2027" data-instore="04/07/2027" data-code="A4"></div>
<div class="imageitem productdetail" data-title="THE SWAMP THING HALLOWED GROUND #1 CVR A" data-foc="01/25/2027" data-instore="02/24/2027" data-code="S1"></div>
<div class="imageitem productdetail" data-title="ABSOLUTE JUSTICE #2 CVR A" data-foc="02/08/2027" data-instore="05/05/2027" data-code="A5"></div>
"""


def test_lunar_foc_index_parsing_and_matching():
    from foc_sources import build_foc_index, parse_lunar_products, series_key

    idx = build_foc_index(parse_lunar_products(LUNAR_HTML))
    aj = idx[series_key("Absolute Justice #1")]
    assert (aj["foc"], aj["instore"]) == ("2027-01-11", "2027-04-07")  # bundle ignored
    assert aj["ratio_variants"][0].startswith("CVR J INC 1:50")  # rarest first
    assert series_key("The Swamp Thing: Hallowed Ground #1") in idx
    assert series_key("Absolute Justice #2") is None
    assert len(idx) == 2


def test_lunar_fetch_never_raises():
    import foc_sources

    def boom(url, timeout=25):
        raise OSError("offline")

    assert foc_sources.fetch_lunar_foc_index(date(2026, 12, 3), boom, weeks_back=0, weeks_ahead=1, pause_s=0) == {}


def test_lunar_flags_one_shots_and_facsimiles():
    from foc_sources import build_foc_index, parse_lunar_products

    page = (
        '<div class="imageitem productdetail" data-title="JIM #1 FACSIMILE EDITION" data-foc="12/07/2026" data-instore="01/20/2027"></div>'
        '<div class="imageitem productdetail" data-title="ABSOLUTE BLACK CANARY #1 (ONE SHOT) CVR A BELEN ORTEGA" data-foc="12/14/2026" data-instore="01/20/2027"></div>'
        '<div class="imageitem productdetail" data-title="INNEN #1 CVR A JAE LEE" data-foc="12/14/2026" data-instore="01/20/2027"></div>'
    )
    idx = build_foc_index(parse_lunar_products(page))
    assert idx["JIM"]["reprint"] and not idx["JIM"]["one_shot"]
    assert idx["ABSOLUTEBLACKCANARY"]["one_shot"]
    assert not idx["INNEN"]["one_shot"] and not idx["INNEN"]["reprint"]


PRH_ARTICLE = """
<article><div class="titlelist-meta-title" data-component="x"><a href="#"> {title} </a></div>
<div class="titlelist-meta-isbn" data-component="prod-list-meta-isbn">{isbn}</div>
<div class="titlelist-meta-onsale" data-component="prod-list-meta-onsale">
  On sale
  {onsale}  </div>
<div class="titlelist-meta-onsale" data-component="prod-list-meta-onsale"> FOC
  {foc} </div>
<div class="titlelist-meta-series-frequency" data-component="x"> Series Frequency: {freq} </div>
<div class="titlelist-meta-division meta91" data-component="x">Marvel</div></article>
"""


def test_prh_foc_list_parsing_and_paging():
    import foc_sources

    def art(title, isbn, onsale, foc, freq="Ongoing"):
        return PRH_ARTICLE.format(title=title, isbn=isbn, onsale=onsale, foc=foc, freq=freq)

    pages = [
        {"success": True, "data": {"more": True, "next_start_limit": 2, "content":
            art("SPIDER-PUNK #1 COVER A", "1", "Jan 20, 2027", "Dec 14, 2026")
            + art("SPIDER-PUNK #1 1:25 COIPEL VARIANT", "2", "Jan 20, 2027", "Dec 14, 2026")}},
        {"success": True, "data": {"more": False, "content":
            art("Academy one-shot (CVR A) (Mike del Mundo) #1", "3", "Jan 13, 2027", "Dec 07, 2026", "One-Shot")}},
    ]
    calls = []

    def fake_post(data):
        calls.append(data)
        return {"nonce": "n"} if data["action"] == "get_nonce" else pages[len(calls) - 2]

    idx = foc_sources.fetch_prh_foc_index(date(2026, 12, 3), post=fake_post, pause_s=0)
    sp = idx["SPIDERPUNK"]
    assert (sp["foc"], sp["instore"], sp["source"]) == ("2026-12-14", "2027-01-20", foc_sources.PRH_SOURCE)
    assert sp["ratio_variants"] and not sp["one_shot"]
    assert any(v["one_shot"] for k, v in idx.items() if k.startswith("ACADEMY"))
    assert calls[2]["start"] == "2" and "12%2F03%2F2027" not in calls[1]["params"]


def test_prh_fetch_never_raises():
    import foc_sources

    def boom(data):
        raise OSError("offline")

    assert foc_sources.fetch_prh_foc_index(date(2026, 12, 3), post=boom) == {}


def test_only_real_variant_recommendations():
    import collect

    c = {
        "variant_candidates": [
            "Cover B: GIUSEPPE CAMUNCOLI",
            "Cover C: JORGE FORNÉS (1:25)",
            "CVR K INC 1:100 STEPHEN MOONEY VIRGIN VAR",
            "COVER H KELLEY JONES 1:50 VAR [1:50]",
            "FACSIMILE EDITION CVR B 1:25 X",
        ],
        "suggested_variants": ["Variant", "CVR B", "Ito, Angela Wu, and Angela Wu", "Cover A (Alap borító)"],
        "ratio": "1:25, 1:50, 1:100",
    }
    assert collect.recommend_variants(c) == [
        "CVR K 1:100 STEPHEN MOONEY VIRGIN VAR",
        "COVER H KELLEY JONES 1:50 VAR",
        "Cover C: JORGE FORNÉS (1:25)",
    ]
    # Ratios known but no named ratio cover -> generic rarest ratio; nothing known -> nothing.
    assert collect.recommend_variants({"suggested_variants": ["Dressed, Andrade, and Wells"], "ratio": "1:10, 1:50"}) == ["Incentive 1:50 variáns"]
    assert collect.recommend_variants({"suggested_variants": ["Variant", "Cover B: WES CRAIG"], "ratio": ""}) == []
    # AI picks are kept for analyzed issues.
    ai = {"verification_status": "skilled_agent_analyzed", "suggested_variants": ["Cover B: WES CRAIG"], "ratio": ""}
    assert collect.recommend_variants(ai) == ["Cover B: WES CRAIG"]


def test_only_matching_gallery_images_are_recommended():
    import collect

    gallery = [
        {"url": "https://x/SMNOIR2027001_maincov.webp", "label": "Cover A"},
        {"url": "https://x/SMNOIR2027001_Fornes.webp", "label": "Variant #1"},
        {"url": "https://x/SMNOIR2027001_Camuncoli.webp", "label": "Variant #2"},
    ]
    out = collect.mark_recommended_images(gallery, ["Cover C: JORGE FORNÉS (1:25)"])
    assert [g["is_recommended"] for g in out] == [False, True, False]


def test_overloaded_model_is_disabled_for_the_rest_of_the_run(monkeypatch):
    import collect
    from deterministic_extractor import ExtractedDebut

    calls = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            calls.append(model)
            if model == "busy-model":
                raise RuntimeError("503 UNAVAILABLE. This model is currently experiencing high demand")

            class R:
                text = (
                    '{"hype_score": 7, "invest_score": 6, "confidence": "medium", '
                    '"first_appearance_verified": "nincs", "analyst_notes_hu": "ok"}'
                )
            return R()

    class FakeClient:
        models = FakeModels()

    monkeypatch.setattr(collect, "FRONTIER_MODELS", ["busy-model", "good-model"])
    monkeypatch.setattr(collect, "_DISABLED_MODELS", set())
    monkeypatch.setattr(collect, "_MODEL_CALLS", {})
    monkeypatch.setattr(collect, "_MODEL_LAST_CALL", {})
    monkeypatch.setattr(collect.time, "sleep", lambda s: None)
    d = ExtractedDebut(title="X #1", publisher="Image", release_date="2027-02-03", writer="a", artist="b", covers="c")

    ev1, ai1 = collect.evaluate_debut_with_frontier(FakeClient(), d)
    ev2, ai2 = collect.evaluate_debut_with_frontier(FakeClient(), d)
    assert ai1 and ai2 and ev2.hype_score == 7
    # busy model tried 3x for the first issue only, then skipped
    assert calls == ["busy-model"] * 3 + ["good-model", "good-model"]


def test_only_free_tier_models_and_thinking_levels(monkeypatch):
    import collect

    monkeypatch.setenv("GEMINI_ANALYST_MODEL", "gemini-4-carbon")  # paid tier -> rejected
    chain = collect._free_tier_model_chain()
    assert chain[0] == "gemini-4-hydrogen" and chain == list(collect.FREE_TIER_LIMITS)
    assert "gemini-4-carbon" not in chain and "gemini-4-neon" not in chain
    monkeypatch.setenv("GEMINI_ANALYST_MODEL", "gemini-3.8-flash")
    assert collect._free_tier_model_chain()[0] == "gemini-3.8-flash"
    assert set(collect._free_tier_model_chain()) <= set(collect.FREE_TIER_MODELS)

    assert collect._thinking_level_for("gemini-4-hydrogen") == collect.ANALYST_THINKING_LEVEL
    assert collect._thinking_level_for("gemini-3.5-flash-lite") == "low"
    assert collect._thinking_level_for("gemini-3.8-flash") is None
    cfg = collect._analyst_config("gemini-4-hydrogen", with_search=False)
    assert cfg.tools is None and cfg.response_json_schema["title"] == "HypeEvaluation"
    assert collect.USE_SEARCH_GROUNDING is False  # not available on the free tier


def test_grounding_sources_only_from_metadata():
    import collect
    from types import SimpleNamespace as NS

    resp = NS(candidates=[NS(grounding_metadata=NS(grounding_chunks=[
        NS(web=NS(uri="https://bleedingcool.com/x", title="Bleeding Cool")),
        NS(web=NS(uri="javascript:alert(1)", title="bad")),
        NS(web=NS(uri="https://bleedingcool.com/x", title="dupe")),
    ]))])
    assert collect._grounding_sources(resp) == [{"uri": "https://bleedingcool.com/x", "title": "Bleeding Cool"}]
    assert collect._grounding_sources(NS(candidates=None)) == []


def test_quota_error_classification():
    import collect

    daily = ("429 RESOURCE_EXHAUSTED. Quota exceeded for metric: generate_content_free_tier_requests, limit: 20, "
             "model: gemini-4-hydrogen, description: Generate content requests per day limit exceeded on Free Tier. "
             "Please retry in 15h12m57.35s.")
    minute = "429 RESOURCE_EXHAUSTED. requests per minute limit exceeded. Please retry in 31.2s."
    assert collect._is_daily_quota_error(daily) and not collect._is_daily_quota_error(minute)
    assert round(collect._retry_after_seconds(daily)) == 15 * 3600 + 12 * 60 + 57
    assert collect._retry_after_seconds(minute) == 31.2
    assert collect._retry_after_seconds("503 UNAVAILABLE") is None


def test_daily_quota_disables_model_without_retries(monkeypatch):
    import collect
    from deterministic_extractor import ExtractedDebut

    calls = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            calls.append(model)
            if model == "gemini-4-hydrogen":
                raise RuntimeError("429 RESOURCE_EXHAUSTED. Generate content requests per day limit exceeded on Free Tier.")

            class R:
                text = '{"hype_score": 5, "invest_score": 5, "confidence": "low", "first_appearance_verified": "-", "analyst_notes_hu": "-"}'
                candidates = None
            return R()

    class FakeClient:
        models = FakeModels()

    monkeypatch.setattr(collect, "FRONTIER_MODELS", ["gemini-4-hydrogen", "gemini-3.5-flash-lite"])
    monkeypatch.setattr(collect, "_DISABLED_MODELS", set())
    monkeypatch.setattr(collect, "_MODEL_CALLS", {})
    monkeypatch.setattr(collect, "_MODEL_LAST_CALL", {})
    monkeypatch.setattr(collect.time, "sleep", lambda s: None)
    d = ExtractedDebut(title="X #1", publisher="Image", release_date="2027-02-03", writer="a", artist="b", covers="c")
    ev, used = collect.evaluate_debut_with_frontier(FakeClient(), d)
    assert used and ev._model == "gemini-3.5-flash-lite"
    assert calls == ["gemini-4-hydrogen", "gemini-3.5-flash-lite"]  # no retries on a daily quota


def test_free_tier_pacing_and_run_budget(monkeypatch):
    import collect

    clock = {"t": 1000.0}
    sleeps = []
    monkeypatch.setattr(collect.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(collect.time, "sleep", lambda s: (sleeps.append(round(s, 1)), clock.__setitem__("t", clock["t"] + s)))
    monkeypatch.setattr(collect, "_DISABLED_MODELS", set())
    monkeypatch.setattr(collect, "_MODEL_CALLS", {})
    monkeypatch.setattr(collect, "_MODEL_LAST_CALL", {})

    # gemini-4-hydrogen: 5 RPM -> >= 12.5 s between calls; 20 RPD * 0.75 -> 15 calls per run
    results = [collect._pace_and_count("gemini-4-hydrogen") for _ in range(16)]
    assert results == [True] * 15 + [False]
    assert sleeps[0] == 12.5 and len(sleeps) == 14
    assert "gemini-4-hydrogen" in collect._DISABLED_MODELS
    # flash-lite: 15 RPM -> 4.5 s gap
    sleeps.clear()
    collect._pace_and_count("gemini-3.5-flash-lite")
    collect._pace_and_count("gemini-3.5-flash-lite")
    assert sleeps == [4.5]


def test_upgrade_reanalysis_uses_only_the_preferred_model(monkeypatch):
    import collect
    from deterministic_extractor import ExtractedDebut

    calls = []

    class FakeModels:
        def generate_content(self, model, contents, config):
            calls.append(model)
            raise RuntimeError("429 RESOURCE_EXHAUSTED. requests per day limit exceeded on Free Tier.")

    class FakeClient:
        models = FakeModels()

    monkeypatch.setattr(collect, "FRONTIER_MODELS", ["gemini-4-hydrogen", "gemini-3.5-flash-lite"])
    monkeypatch.setattr(collect, "_DISABLED_MODELS", set())
    monkeypatch.setattr(collect, "_MODEL_CALLS", {})
    monkeypatch.setattr(collect, "_MODEL_LAST_CALL", {})
    d = ExtractedDebut(title="X #1", publisher="Image", release_date="2027-02-03", writer="a", artist="b", covers="c")
    _, used = collect.evaluate_debut_with_frontier(FakeClient(), d, only_preferred=True)
    assert not used and calls == ["gemini-4-hydrogen"]  # no wasted Flash-Lite re-run
