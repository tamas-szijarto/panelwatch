"""
Regression tests on real HTML captured from the live sources (Dec 2026). If a source
changes its layout, refresh the fixture and these tests show exactly what broke.
"""
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import collect  # noqa: E402
import foc_sources  # noqa: E402
from deterministic_extractor import extract_debuts_deterministically  # noqa: E402

FIX = ROOT / "tests" / "fixtures"
MARVEL_URL = "https://www.comicreleases.com/2026/10/marvel-january-2027-solicitations/"


def test_real_comicreleases_marvel_page():
    parser = collect.PageParser(MARVEL_URL)
    parser.feed((FIX / "comicreleases_marvel_2027_01.html").read_text(encoding="utf-8"))
    debuts = extract_debuts_deterministically(
        MARVEL_URL, "Marvel January 2027 Solicitations", parser.get_clean_text(), parser,
        date(2026, 12, 1), date(2027, 2, 28),
    )
    titles = {d.title for d in debuts}
    assert len(debuts) >= 4, titles
    assert {"SPIDER-PUNK #1", "STAR WARS: AHSOKA — ESCAPE FROM THRAWN #1", "MARVEL SFX: THWIP #1"} <= titles
    # reprints, collected editions and schedule lists must not leak in
    assert not any(t.startswith(("Collecting", "Reprinting")) for t in titles)
    # one-shots ("32 PGS./ONE-SHOT") are kept and flagged; real series are not
    kinds = {d.title: d.kind for d in debuts}
    assert kinds["AVENGERS: INCURSIONS #1"] == "one-shot" and kinds["IMMORTAL SOLDIERS #1"] == "one-shot"
    assert kinds["SPIDER-PUNK #1"] == "series"
    sp = next(d for d in debuts if d.title == "SPIDER-PUNK #1")
    assert sp.publisher == "Marvel" and sp.writer.upper().startswith("CODY ZIGLAR")
    assert sp.release_date == "2027-01-20" and sp.foc_date == "2026-12-14"  # from the release schedule
    assert any("1:25" in v for v in sp.suggested_variants)


def test_real_lunar_foc_week():
    products = foc_sources.parse_lunar_products((FIX / "lunar_foc_2026-12-14.html").read_text(encoding="utf-8"))
    assert len(products) > 300
    assert all(p["foc"] for p in products[:50])
    idx = foc_sources.build_foc_index(products)
    dcc = idx[foc_sources.series_key("Dungeon Crawler Carl #1")]
    assert (dcc["foc"], dcc["instore"]) == ("2026-12-14", "2027-01-20")
    assert dcc["ratio_variants"] and not dcc["one_shot"]
    assert idx[foc_sources.series_key("Absolute Black Canary #1")]["one_shot"]


def test_real_prh_foc_list():
    products = foc_sources.parse_prh_products((FIX / "prh_foc_list_page1.html").read_text(encoding="utf-8"))
    assert len(products) == 60
    assert all(p["foc"] and p["instore"] and p["title"] for p in products)
    assert all(p["publisher"] for p in products)
    idx = foc_sources.build_foc_index(products, source=foc_sources.PRH_SOURCE)
    assert idx and all(v["source"] == foc_sources.PRH_SOURCE for v in idx.values())
    assert {p["frequency"] for p in products} >= {"Monthly", "Limited", "One-Shot"}
    one_shot_titles = [p["title"] for p in products if p["frequency"] == "One-Shot"]
    assert one_shot_titles  # 'Series Frequency: One-Shot' is parsed
    assert {"BARBIE", "DRSYN"} <= set(idx) and not idx["BARBIE"]["one_shot"]
