import json
import re
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace as NS

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import collect  # noqa: E402
import foc_sources  # noqa: E402
import health  # noqa: E402
import history  # noqa: E402
import triage  # noqa: E402
import watchlist  # noqa: E402
from deterministic_extractor import ExtractedDebut  # noqa: E402


def _debut(title="SPIDER-PUNK #1", **kw):
    base = dict(title=title, publisher="Marvel", release_date="2027-01-20", writer="CODY ZIGLAR",
                artist="JUSTIN MASON", covers="TAURIN CLARKE", ratio="1:25")
    base.update(kw)
    return ExtractedDebut(**base)


def _reset_models(monkeypatch, models):
    monkeypatch.setattr(collect, "FRONTIER_MODELS", models)
    monkeypatch.setattr(collect, "_DISABLED_MODELS", set())
    monkeypatch.setattr(collect, "_MODEL_CALLS", {})
    monkeypatch.setattr(collect, "_MODEL_LAST_CALL", {})
    monkeypatch.setattr(collect.time, "sleep", lambda s: None)


# ---- 1. Batch analysis -------------------------------------------------------

def test_batch_evaluates_several_issues_in_one_request(monkeypatch):
    _reset_models(monkeypatch, ["gemini-4-hydrogen", "gemini-3.5-flash-lite"])
    calls = []

    def item(key, hype):
        return {"issue_key": key, "hype_score": hype, "invest_score": 5, "confidence": "medium",
                "first_appearance_verified": "-", "analyst_notes_hu": "ok"}

    class Models:
        def generate_content(self, model, contents, config):
            calls.append((model, contents, config.response_json_schema["title"]))
            # answers out of order, one unknown key, one issue missing
            return NS(text=json.dumps({"items": [item("I2", 8), item("I1", 6), item("I9", 1)]}), candidates=None)

    batch = [("a", _debut("A #1"), None), ("b", _debut("B #1"), {"new_series": 0.9, "key_issue": 0.2, "demand": 3.0}),
             ("c", _debut("C #1"), None)]
    out = collect.evaluate_batch(NS(models=Models()), batch, calibration_note="Calibration: x.")
    assert len(calls) == 1 and calls[0][2] == "BatchEvaluation"
    assert "### Issue I3" in calls[0][1] and "collector demand 3.0/4" in calls[0][1] and "Calibration: x." in calls[0][1]
    assert {k: v.hype_score for k, v in out.items()} == {"a": 6, "b": 8}
    assert out["a"]._model == "gemini-4-hydrogen"


def test_batch_invalid_json_returns_empty(monkeypatch):
    _reset_models(monkeypatch, ["gemini-3.5-flash-lite"])

    class Models:
        def generate_content(self, model, contents, config):
            return NS(text="not json", candidates=None)

    assert collect.evaluate_batch(NS(models=Models()), [("a", _debut(), None)]) == {}
    assert collect.evaluate_batch(None, [("a", _debut(), None)]) == {}


# ---- 2. Decision 1 triage ------------------------------------------------------

class FakeDecisions:
    def __init__(self, fail=None):
        self.calls, self.fail = [], fail

    def create(self, model, input, questions):
        self.calls.append((model, input, sorted(questions)))
        if self.fail:
            raise RuntimeError(self.fail)
        return NS(answers={"new_series": NS(noul=0.96), "key_issue": NS(noul=0.55), "demand": NS(score=3.2)})


def _reset_triage(monkeypatch):
    monkeypatch.setattr(triage, "_disabled", False)
    monkeypatch.setattr(triage, "_calls", 0)
    monkeypatch.setattr(triage, "_last_call", 0.0)
    monkeypatch.setattr(triage.time, "sleep", lambda s: None)


def test_triage_calls_decision_api_and_caches(monkeypatch):
    _reset_triage(monkeypatch)
    dec = FakeDecisions()
    client = NS(decisions=dec)
    d = _debut()
    t = triage.triage_debut(client, d)
    assert t["new_series"] == 0.96 and t["key_issue"] == 0.55 and t["demand"] == 3.2 and t["model"] == "gemini-decision-1"
    assert dec.calls[0][0] == "gemini-decision-1" and dec.calls[0][2] == ["demand", "key_issue", "new_series"]
    assert triage.triage_debut(client, d, cached=t) is t and len(dec.calls) == 1  # unchanged input -> cached
    d2 = _debut(blurb_summary="changed text")
    triage.triage_debut(client, d2, cached=t)
    assert len(dec.calls) == 2


def test_triage_quota_error_disables_and_never_raises(monkeypatch):
    _reset_triage(monkeypatch)
    dec = FakeDecisions(fail="429 RESOURCE_EXHAUSTED")
    assert triage.triage_debut(NS(decisions=dec), _debut()) is None
    assert triage.triage_debut(NS(decisions=dec), _debut("X #1")) is None
    assert len(dec.calls) == 1  # disabled after the quota error
    assert triage.triage_debut(None, _debut()) is None


def test_triage_signals():
    t = {"new_series": 0.1, "key_issue": 1.0, "demand": 4.0}
    assert triage.is_probably_not_new_series(t)
    assert not triage.is_probably_not_new_series({"new_series": 0.5}) and not triage.is_probably_not_new_series(None)
    assert triage.priority_bonus(t) == 8.0 and triage.priority_bonus(None) == 0
    assert triage.baseline_scores(None, 6, 6) == (6, 6)
    assert triage.baseline_scores({"demand": 4.0, "key_issue": 1.0}, 6, 6) == (8, 8)
    assert triage.baseline_scores({"demand": 0.0, "key_issue": 0.0}, 6, 6) == (4, 4)
    ev = collect._heuristic_evaluation(_debut(), {"demand": 4.0, "key_issue": 1.0, "new_series": 0.9})
    assert "DecisionTriage" in ev.skills_triggered and ev.confidence == "low"


# ---- 5. & 6. History, validation, accuracy -----------------------------------

def test_history_snapshots_deltas_and_trend(tmp_path):
    h = history.load_history(tmp_path / "missing.json")
    c = {"id": "x", "title": "X #1", "release_date": "2027-02-01", "series_key": "X", "hype": 6, "invest": 5}
    history.record_snapshots(h, [c], date(2026, 12, 2))
    history.record_snapshots(h, [{**c, "hype": 8}], date(2026, 12, 9))
    history.record_snapshots(h, [{**c, "hype": 9}], date(2026, 12, 9))  # same-day re-run replaces
    assert [s["hype"] for s in h["issues"]["x"]["snapshots"]] == [6, 9]
    assert history.previous_snapshot(h, "x", date(2026, 12, 9))["hype"] == 6
    assert [t["hype"] for t in history.trend(h, "x")] == [6, 9]
    history.save_history(tmp_path / "h.json", h)
    assert history.load_history(tmp_path / "h.json")["issues"]["x"]["title"] == "X #1"


def test_validation_and_accuracy_report():
    h = {"schema": 1, "issues": {}}
    for i, hype in enumerate([9, 8, 8, 6, 4]):
        h["issues"][f"id{i}"] = {
            "title": f"T{i} #1", "series_key": f"T{i}", "release_date": "2026-09-01", "outcome": None,
            "snapshots": [{"d": "2026-08-20", "hype": hype, "model": "gemini-4-hydrogen"}],
        }
    idx = {"T0": {"printings": [{"label": "2ND PTG", "source": "PRH"}]},
           "T1": {"printings": [{"label": "2ND PTG", "source": "Lunar"}]},
           "T4": {"printings": []}}
    found = history.validate_outcomes(h, idx, date(2026, 12, 3))
    assert {f["id"] for f in found} == {"id0", "id1"} and not found[0]["pre_release"]
    assert history.validate_outcomes(h, idx, date(2026, 12, 10)) == []  # recorded once
    rep = history.accuracy_report(h, date(2026, 12, 3))
    assert rep["evaluated"] == 5
    assert rep["buckets"]["high"] == {"issues": 3, "sold_out": 2, "rate": 0.67}
    assert rep["buckets"]["low"]["sold_out"] == 0 and "2/3 got a later printing" in rep["calibration_note"]
    # too recent releases are not evaluated
    assert history.accuracy_report(h, date(2026, 10, 1))["evaluated"] == 0


def test_history_prune():
    h = {"issues": {"old": {"release_date": "2026-01-01"}, "new": {"release_date": "2027-01-01"}}}
    assert history.prune(h, date(2026, 12, 3)) == 1 and list(h["issues"]) == ["new"]


def test_distributor_later_printings_are_separated():
    page = (
        '<div class="imageitem productdetail" data-title="DUNGEON CRAWLER CARL #1 CVR A NATHAN GOODEN" data-foc="12/14/2026" data-instore="01/20/2027"></div>'
        '<div class="imageitem productdetail" data-title="DUNGEON CRAWLER CARL #1 2ND PTG CVR A" data-foc="01/18/2027" data-instore="02/17/2027"></div>'
        '<div class="imageitem productdetail" data-title="OLD BOOK #1 3RD PTG" data-foc="12/21/2026" data-instore="01/13/2027"></div>'
    )
    idx = foc_sources.build_foc_index(foc_sources.parse_lunar_products(page))
    dcc = idx["DUNGEONCRAWLERCARL"]
    assert (dcc["foc"], dcc["instore"]) == ("2026-12-14", "2027-01-20")  # original dates, not the reprint's
    assert dcc["printings"][0]["label"] == "2ND PTG" and not dcc["only_later_printings"]
    assert idx["OLDBOOK"]["only_later_printings"] and idx["OLDBOOK"]["printings"][0]["label"] == "3RD PTG"


# ---- 3. Watchlist ---------------------------------------------------------------

def test_watchlist_load_and_match(tmp_path):
    p = tmp_path / "w.json"
    p.write_text(json.dumps({"creators": ["Jerome Opena", 5, ""], "characters": ["Spider-Man"], "issues": ["pw_1"]}))
    wl = watchlist.load_watchlist(p)
    assert wl == {"creators": ["Jerome Opena"], "characters": ["Spider-Man"], "issues": ["pw_1"]}
    assert watchlist.load_watchlist(tmp_path / "nope.json")["creators"] == []
    c = {"id": "pw_1", "title": "SPIDER-MAN NOIR #1", "writer": "A", "artist": "B", "covers": "JEROME OPEÑA (1:25)"}
    m = watchlist.match(c, wl)
    assert m["creators"] == ["Jerome Opena"] and m["characters"] == ["Spider-Man"] and m["followed"]
    assert not watchlist.contains_name("SPIDER-MANIA", "Spider-Man")


def test_watchlist_alerts():
    wl = {"creators": ["Al Ewing"], "characters": [], "issues": ["old"]}
    comics = [
        {"id": "new", "title": "N #1", "publisher": "Marvel", "release_date": "2027-02-01", "writer": "AL EWING", "foc_days_left": 20, "foc_date": "x"},
        {"id": "old", "title": "O #1", "publisher": "DC", "release_date": "2027-01-01", "writer": "Z", "foc_days_left": 3, "foc_date": "2026-12-07"},
    ]
    a = watchlist.watch_alerts(comics, wl, previous_ids={"old"}, warn_days=7)
    assert [c["id"] for c in a["new_favorites"]] == ["new"] and [c["id"] for c in a["foc_due"]] == ["old"]
    text = "\n".join(watchlist.alert_lines(a))
    assert "N #1" in text and "AL EWING".title() in text.title() and "FOC 2026-12-07" in text
    assert watchlist.alert_lines({"new_favorites": [], "foc_due": []}) == []


# ---- 8. Source health -------------------------------------------------------------

def test_source_health():
    prev = {"stats": {"prh_products": 1200, "lunar_products": 4000, "debuts_extracted": 150}}
    stats = {"solicitation_posts": 30, "pages_fetched": 30, "debuts_extracted": 140,
             "prh_products": 0, "lunar_products": 900, "disabled": None}
    probs = health.evaluate(stats, prev)
    assert {(p["metric"], p["level"]) for p in probs} == {("prh_products", "fail"), ("lunar_products", "warn")}
    assert health.evaluate({"prh_products": None}, prev) == []
    assert health.alert_lines(probs)[0].startswith("⚠️") and health.alert_lines([]) == []


def test_alert_text_includes_extra_sections():
    text = collect.build_alert_text([], [], ["⚠️ x"])
    assert text == "⚠️ x"


# ---- Art score + weekly picks -----------------------------------------------

import picks  # noqa: E402


def _comic(cid, publisher="Image", hype=5, invest=5, art=5, scarcity="Közepes példányszám"):
    return {"id": cid, "title": cid.upper(), "publisher": publisher, "hype": hype, "invest": invest,
            "art": art, "scarcity_tier": scarcity, "artist": "X"}


def test_heuristic_art_score_rewards_named_cover_artists_and_ratio():
    plain = collect._heuristic_evaluation(_debut(covers="Cover A", ratio=""))
    rich = collect._heuristic_evaluation(_debut(covers="A ARTIST; B ARTIST; C ARTIST", ratio="1:25"))
    assert 1 <= plain.art_score <= 10
    assert rich.art_score > plain.art_score


def test_art_score_is_in_analyst_schema_and_defaults_when_missing():
    assert "art_score" in collect.HypeEvaluation.model_json_schema()["properties"]
    assert "art_score" in collect._ANALYST_TASK
    ev = collect.HypeEvaluation.model_validate(
        {"hype_score": 5, "invest_score": 5, "confidence": "low", "first_appearance_verified": "-", "analyst_notes_hu": "-"}
    )
    assert ev.art_score == 5


def test_weekly_picks_choose_three_distinct_issues():
    comics = [
        _comic("big", "Marvel", hype=9, invest=8, art=7),
        _comic("art", "Image", hype=6, invest=5, art=10),
        _comic("sleep", "Mad Cave", hype=5, invest=8, art=6, scarcity="Alacsony indie példányszám"),
        _comic("meh", "DC", hype=4, invest=4, art=4),
    ]
    p = picks.weekly_picks(comics)
    assert p["overall"]["id"] == "big"
    assert p["art"]["id"] == "art"
    assert p["sleeper"]["id"] == "sleep"
    assert len({v["id"] for v in p.values()}) == 3


def test_weekly_picks_handle_few_or_no_issues():
    assert picks.weekly_picks([]) == {}
    only = picks.weekly_picks([_comic("one")])
    assert list(only) == ["overall"]


def test_weekly_picks_tolerate_issues_without_art_score():
    old = {"id": "old", "title": "OLD", "publisher": "Image", "hype": 8, "invest": 8}
    p = picks.weekly_picks([old, _comic("new", art=6)])
    assert {v["id"] for v in p.values()} == {"old", "new"}


def test_weekly_picks_skip_art_pick_and_text_without_art_data():
    old = [{"id": "a", "title": "A", "publisher": "Image", "hype": 8, "invest": 8},
           {"id": "b", "title": "B", "publisher": "Image", "hype": 6, "invest": 7}]
    p = picks.weekly_picks(old)
    assert "art" not in p
    assert "None" not in json.dumps(p) and "Art" not in json.dumps(p)


# ---- Cover letters from distributor item codes -------------------------------

def _g(code, label="Variant"):
    return {"url": f"https://x/{code}-196x300.jpg", "label": label}


def test_cover_letters_from_item_codes_one_based_and_recommended_by_letter():
    # Dr Syn style: Cover A = ...01011, then G, F, E, D, C (descending order on the page).
    base = "76156801684"
    gallery = [_g(f"{base}0{n}") for n in ("01011", "01071", "01061", "01051", "01041", "01031")]
    out = collect.mark_recommended_images(
        gallery, ["COVER G JEFFREY ALAN LOVE 1:20 VAR", "Cover F DUSTIN WEAVER 1:10 variáns"],
        ["COVER H KELLEY JONES 1:50 VAR [1:50]"],
    )
    assert [g.get("cover_letter") for g in out] == ["A", "G", "F", "E", "D", "C"]
    assert [g["is_recommended"] for g in out] == [False, True, True, False, False, False]
    assert out[1]["label"] == "Cover G 1:20"
    assert out[3]["label"] == "Cover E"


def test_cover_letters_zero_based_publishers():
    gallery = [_g("85005599421801001"), _g("85005599421801011")]
    out = collect.assign_cover_letters(gallery)
    assert [g["cover_letter"] for g in out] == ["A", "B"]


def test_cover_letters_ignored_for_names_mixed_prefixes_or_duplicates():
    named = [{"url": "https://x/Absolute-Justice-1-Main.webp", "label": "Cover A"},
             {"url": "https://x/rafael-albuquerque.webp", "label": "Variant #1"}]
    assert not any("cover_letter" in g for g in collect.assign_cover_letters(named))
    mixed = [_g("76156801684000111"), _g("99999999999000121")]
    assert not any("cover_letter" in g for g in collect.assign_cover_letters(mixed))
    dup = [_g("76156801684000111"), _g("76156801684000121"), _g("76156801684000121")]
    assert not any("cover_letter" in g for g in collect.assign_cover_letters(dup))


def test_recommend_variants_uses_distributor_cover_labels():
    comic = {"cover_labels": ["CVR I INC 1:10 (100) CLAYTON CRAIN VAR", "CVR B YOSHI YOSHITANI CONNECTING VAR"],
             "suggested_variants": [], "ratio": "1:10"}
    assert collect.recommend_variants(comic) == ["CVR I 1:10 (100) CLAYTON CRAIN VAR"]


def test_recommended_variants_without_image_are_reported():
    gallery = [{"url": "https://x/HULK_Cov.webp", "label": "Cover A"},
               {"url": "https://x/HULK_Yu_Connecting.webp", "label": "Variant #1"},
               {"url": "https://x/HULK_COCCOLO-VARIANT.webp", "label": "Variant #2"}]
    rec = ["STEVE RUDE (1:25)", "NIC KLEIN (VIRGIN 1:100)", "MARTÍN CÓCCOLO"]
    out = collect.mark_recommended_images(gallery, rec)
    assert [g["is_recommended"] for g in out] == [False, False, True]
    assert out[2]["matched_variant"] == "MARTÍN CÓCCOLO"
    assert collect.variants_without_image(out, rec) == ["STEVE RUDE (1:25)", "NIC KLEIN (VIRGIN 1:100)"]


# ---- PRH complete cover sets ------------------------------------------------

def test_prh_index_exposes_cover_codes_per_series():
    html = (Path(__file__).parent / "fixtures" / "prh_foc_list_page1.html").read_text(encoding="utf-8")
    index = foc_sources.build_foc_index(foc_sources.parse_prh_products(html), source=foc_sources.PRH_SOURCE)
    barbie = index[foc_sources.series_key("Barbie #1")]["cover_codes"]
    assert [c["letter"] for c in barbie] == ["A", "B", "C", "D", "E"]
    assert barbie[0]["code"] == "76156801685700111"
    assert "1:25" in barbie[3]["label"]


def test_prh_gallery_recommends_covers_the_page_lacks():
    covers = [
        {"letter": "A", "label": "(CVR A) (Leinil Francis Yu)", "code": "75960621493800111"},
        {"letter": "D", "label": "(CVR D) (1:25) (Steve Rude) [1:25]", "code": "75960621493800141"},
        {"letter": "F", "label": "(CVR F) (1:100) (Nic Klein) [1:100]", "code": "75960621493800161"},
    ]
    gallery = collect.gallery_from_prh(covers, "https://page/Hulk_Cov-198x300.webp")
    assert gallery[0]["fallback"] == "https://page/Hulk_Cov-198x300.webp"
    assert gallery[1]["url"].startswith("https://images.penguinrandomhouse.com/cover/75960621493800141")
    rec = ["STEVE RUDE (1:25)", "NIC KLEIN (VIRGIN 1:100)"]
    out = collect.mark_recommended_images(gallery, rec)
    assert [g["is_recommended"] for g in out] == [False, True, True]
    assert [g["label"] for g in out] == ["Cover A", "Cover D 1:25", "Cover F 1:100"]
    assert collect.variants_without_image(out, rec) == []


def test_prh_cover_codes_need_cover_a_and_a_shared_prefix():
    def p(title, code):
        return {"title": title, "foc": "2026-12-07", "instore": "2027-01-13", "code": code}

    no_a = [p("X #1 (CVR B) (Foo)", "75960621493800121"), p("X #1 (CVR C) (Bar)", "75960621493800131")]
    assert foc_sources.build_foc_index(no_a, source="PRH")[foc_sources.series_key("X #1")]["cover_codes"] == []
    mixed = [p("Y #1 (CVR A) (Foo)", "75960621493800111"), p("Y #1 (CVR B) (Bar)", "11111111111100121")]
    assert foc_sources.build_foc_index(mixed, source="PRH")[foc_sources.series_key("Y #1")]["cover_codes"] == []


def test_prh_letters_survive_irregular_incentive_item_codes():
    # Real Hulk War codes: incentive covers D and F end in ...6 / ...7, so digit inference would mislabel E.
    covers = [{"letter": l, "label": lab, "code": code} for l, lab, code in [
        ("A", "COVER A", "75960621493800111"),
        ("B", "COVER B MARTIN COCCOLO VARIANT", "75960621493800121"),
        ("D", "COVER D STEVE RUDE 1:25 VARIANT [1:25]", "75960621493800116"),
        ("E", "COVER E ALESSANDRO CAPPUCCIO FOIL VARIANT", "75960621493800141"),
        ("F", "COVER F NIC KLEIN VIRGIN 1:100 VARIANT [1:100]", "75960621493800117"),
    ]]
    rec = ["STEVE RUDE (1:25)", "NIC KLEIN (VIRGIN 1:100)", "MARTÍN CÓCCOLO"]
    out = collect.mark_recommended_images(collect.gallery_from_prh(covers), rec)
    assert [g["label"] for g in out] == ["Cover A", "Cover B", "Cover D 1:25", "Cover E", "Cover F 1:100"]
    assert [g["is_recommended"] for g in out] == [False, True, True, False, True]
    assert collect.variants_without_image(out, rec) == []


# ---- One-shots ----------------------------------------------------------------

def test_prose_mention_of_a_one_shot_does_not_flag_a_series():
    from deterministic_extractor import extract_debuts_deterministically

    text = (
        "Marvel January 2027 Solicitations\n"
        "NEW SAGA #1\nWriter(s): A WRITER\nArtist(s): AN ARTIST\n32 PGS./Rated T+ …$4.99\n"
        "Following last year's one-shot, the saga becomes a full ongoing series with a lot of room to grow.\n"
        "ONE OFF GAG #1\nWriter(s): B WRITER\nArtist(s): B ARTIST\n32 PGS./ONE-SHOT/Rated T …$4.99\n"
        "A standalone issue that ends in one sitting and then goes away again.\n" + "x" * 150
    )
    out = extract_debuts_deterministically("u", "Marvel", text, None, date(2026, 12, 1), date(2027, 2, 28))
    assert {d.title: d.kind for d in out} == {"NEW SAGA #1": "series", "ONE OFF GAG #1": "one-shot"}


def test_one_shot_format_reaches_triage_and_analyst_prompt():
    debut = _debut(title="ONE OFF GAG #1", kind="one-shot")
    assert "Format: one-shot" in triage.triage_input(debut)
    assert "one-shot (standalone issue" in collect._debut_brief(debut)
    assert "one-shot" in collect._heuristic_evaluation(debut).analyst_notes_hu


def test_one_recommendation_flags_one_cover_even_if_the_artist_has_two():
    # Ahsoka: Ken Lashley drew a regular variant (D) and a virgin 1:50 variant (E).
    covers = [{"letter": l, "label": lab, "code": code} for l, lab, code in [
        ("A", "COVER A", "75960621174600111"),
        ("B", "COVER B ROD REIS STAR WARS: AHSOKA SEASON 2 PREVIEW VARIANT", "75960621174600121"),
        ("C", "COVER C TAKASHI OKAZAKI 1:25 VARIANT [1:25]", "75960621174600116"),
        ("D", "COVER D KEN LASHLEY VARIANT", "75960621174600131"),
        ("E", "COVER E KEN LASHLEY VIRGIN 1:50 VARIANT [1:50]", "75960621174600117"),
    ]]
    rec = ["TAKASHI OKAZAKI (1:25)", "KEN LASHLEY (VIRGIN 1:50)", "ROD REIS (SEASON 2 PREVIEW)"]
    out = collect.mark_recommended_images(collect.gallery_from_prh(covers), rec)
    assert [g["label"] for g in out if g["is_recommended"]] == ["Cover B", "Cover C 1:25", "Cover E 1:50"]
    assert sum(g["is_recommended"] for g in out) == len(rec)
    assert collect.variants_without_image(out, rec) == []


# ---- Distributor-led discovery ---------------------------------------------------

import distributor  # noqa: E402


def _lunar_index(titles, publisher_code="IM"):
    products = [
        {"title": t, "foc": "2026-12-14", "instore": "2027-01-20", "code": f"1126{publisher_code}{i:04d}",
         "image": f"https://media.lunardistribution.com/x{i}.jpg", "creators": "(W) Wri Ter (A) Art Ist (CA) Cov Er",
         "price": "$3.99", "publisher": foc_sources.LUNAR_PUBLISHERS.get(publisher_code, "")}
        for i, t in enumerate(titles)
    ]
    return foc_sources.build_foc_index(products)


def test_lunar_creators_are_split_by_role():
    c = distributor.parse_lunar_creators("(W) Tevagah, Matt Dinniman (A) Laurel Pursuit Studio, Kuzomari (CA) Nathan Gooden")
    assert c == {"W": "Tevagah, Matt Dinniman", "A": "Laurel Pursuit Studio, Kuzomari", "CA": "Nathan Gooden"}


def test_distributor_debuts_keep_real_series_and_drop_noise():
    idx = _lunar_index([
        "LAKE TOTEM #1 (OF 4) CVR A SEAN MURPHY", "LAKE TOTEM #1 (OF 4) CVR B SOMEONE VAR",
        "DC START HERE - BUNDLES OF 25 - LOBO #1 (NET)",
        "HARLEY QUINN #1 (2021) CVR A",
        "CURSEDVERSE RESURRECTION #1 CVR F MARK SPARACIO BALTIMORE COMIC CON VAR",
        "FERAL #1 DORCD EDITION CVR A TRISH FORSTNER",
        "HARRY POTTER 144 PIECE BUTTON ASST # 1 (NET)",
        "TRIPWIRE MAGAZINE VOL 02 #1",
        "ANIMAL CASTLE VOL 3 #1 (OF 3) CVR A FELIX DELEP",
        "KNOWN SERIES #1 CVR A", "FANATIC / DREAMBOUND FLIPBOOK #1 (OF 12) CVR A HANNAH TEMPLAR",
        "RETIREMENT PLAN #1 (ONE SHOT) CVR A KLAUS JANSON",
        "SIX SHOTS #1 (OF 2)",
    ])
    known = {foc_sources.series_key("Known Series #1"), foc_sources.series_key("Fanatic / Dreambound #1")}
    out = {d.title: d for d in distributor.build_debuts(idx, known, date(2026, 12, 4))}
    assert set(out) == {"LAKE TOTEM #1", "RETIREMENT PLAN #1", "SIX SHOTS #1"}
    lake = out["LAKE TOTEM #1"]
    assert (lake.publisher, lake.writer, lake.artist, lake.covers) == ("Image", "Wri Ter", "Art Ist", "Cov Er")
    assert lake.origin == "distributor" and lake.kind == "series" and lake.price == 3.99
    assert out["RETIREMENT PLAN #1"].kind == "one-shot"
    assert lake.cover_images and lake.source_url.startswith("https://www.lunardistribution.com/")


def test_distributor_debuts_from_real_lunar_week_have_no_bundles():
    products = foc_sources.parse_lunar_products((Path(__file__).parent / "fixtures" / "lunar_foc_2026-12-14.html").read_text(encoding="utf-8"))
    idx = foc_sources.build_foc_index(products)
    out = distributor.build_debuts(idx, set(), date(2026, 12, 4))
    assert out
    assert not any(re.search(r"BUNDLE|\(NET\)|START HERE|\bTP\b", d.title) for d in out)
    assert all(d.release_date and d.foc_date and d.origin == "distributor" for d in out)
    dcc = next(d for d in out if d.title == "DUNGEON CRAWLER CARL #1")
    assert dcc.publisher == "Vault" and dcc.writer.startswith("Tevagah") and "Nathan Gooden" in dcc.covers
    assert len(collect.gallery_from_images(idx[foc_sources.series_key("Dungeon Crawler Carl #1")]["cover_images"])) >= 2


def test_prh_listing_gets_short_publisher_and_authors():
    products = foc_sources.parse_prh_products((Path(__file__).parent / "fixtures" / "prh_foc_list_page1.html").read_text(encoding="utf-8"))
    idx = foc_sources.build_foc_index(products, source=foc_sources.PRH_SOURCE)
    barbie = idx["BARBIE"]["listing"]
    assert barbie["publisher"] == "Dark Horse" and "Bowen McCurdy" in barbie["authors"]
    assert barbie["link"].startswith("https://prhcomics.com/book/?isbn=")
    d = distributor.build_debuts({"BARBIE": idx["BARBIE"]}, set(), date(2026, 12, 4))[0]
    assert d.writer == "Unknown" and "Bowen McCurdy" in d.creators


def test_analyst_brief_marks_missing_blurb_and_unknown_roles():
    d = distributor.build_debuts(_lunar_index(["LAKE TOTEM #1 (OF 4) CVR A SEAN MURPHY"]), set(), date(2026, 12, 4))[0]
    brief = collect._debut_brief(d)
    assert "none (distributor listing" in brief
