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
