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
