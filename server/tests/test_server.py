from __future__ import annotations

import datetime as dt
import json

from conftest import ADMIN, comic, dataset, login, post_webhook, set_plan, stripe_event, sub_obj, upload, user_id

from app import alerts
from app.plans import features_for, overall_10, redact_dataset
from app.billing import verify_signature

TODAY = dt.date(2026, 12, 5)


# ---- plans / redaction --------------------------------------------------------------------------------------

def test_free_sees_only_titles():
    out = redact_dataset(dataset(comic("pw_1", "One"), comic("pw_2", "Two")), "free", TODAY)
    assert out["comics"] == [{"id": "pw_1", "title": "One"}, {"id": "pw_2", "title": "Two"}]
    assert set(out) <= {"schemaVersion", "updatedAt", "windowStart", "windowEnd", "note", "totalCount", "plan", "comics"}


def test_basic_gets_everything_except_foc_and_favorites_data():
    out = redact_dataset(dataset(comic("pw_1", "One")), "basic", TODAY)
    c = out["comics"][0]
    assert c["hype"] == 5 and c["notes"] and c["writer"]
    assert not [k for k in c if k.startswith("foc")]
    assert all("foc" not in p for p in c["later_printings"])
    assert not [k for k in out if k.startswith("foc")]
    assert "gone" not in json.dumps(out["picks"])  # picks pointing at unlisted issues are dropped
    assert "2999-01-01" not in json.dumps(out)


def test_pro_gets_everything():
    out = redact_dataset(dataset(comic("pw_1", "One")), "pro", TODAY)
    assert out["comics"][0]["foc_date"] == "2999-01-01" and out["focWarnings"]


def test_foc_expired_issues_are_dropped_for_all_plans_even_basic():
    data = dataset(comic("pw_old", "Old", foc="2026-12-01"), comic("pw_new", "New"))
    for plan in ("free", "basic", "pro"):
        assert [c["id"] for c in redact_dataset(data, plan, TODAY)["comics"]] == ["pw_new"]


def test_redaction_does_not_mutate_source():
    data = dataset(comic("pw_1", "One"))
    redact_dataset(data, "basic", TODAY)
    assert "foc_date" in data["comics"][0]


def test_feature_matrix():
    assert not any(features_for("free")[k] for k in ("details", "filters"))
    assert features_for("basic")["filters"] and not features_for("basic")["favorites"] and not features_for("basic")["foc"]
    assert all(features_for("pro").values())
    assert features_for("bogus") == features_for("free")


def test_overall_score():
    assert overall_10({"hype": 8, "invest": 6}) == 7.0
    assert overall_10({"hype": 10, "invest": 10, "art": 10}) == 10.0


# ---- HTTP gating --------------------------------------------------------------------------------------------

def test_api_releases_per_plan(env):
    upload(env, dataset(comic("pw_1", "One")))
    anon = env.client.get("/api/releases").json()
    assert anon["comics"] == [{"id": "pw_1", "title": "One"}]

    login(env)
    assert env.client.get("/api/releases").json()["comics"] == [{"id": "pw_1", "title": "One"}]

    set_plan(env, "basic")
    c = env.client.get("/api/releases").json()["comics"][0]
    assert c["hype"] == 5 and "foc_date" not in c

    set_plan(env, "pro")
    assert env.client.get("/api/releases").json()["comics"][0]["foc_date"] == "2999-01-01"


def test_paid_data_files_are_not_served(env):
    for path in ("/data/releases.json", "/releases.json", "/server/var/datasets/releases.json", "/assets/../data/releases.json"):
        assert env.client.get(path).status_code in (404, 405)
    assert env.client.get("/").status_code == 200


def test_pro_endpoints_require_pro(env):
    assert env.client.get("/api/profile").status_code == 401
    login(env)
    for method, path in (("get", "/api/profile"), ("get", "/api/alerts"), ("get", "/api/alerts/rules")):
        assert getattr(env.client, method)(path).status_code == 403
    assert env.client.post("/api/favorites", json={"type": "creators", "name": "Hickman"}).status_code == 403
    set_plan(env, "basic")
    assert env.client.get("/api/profile").status_code == 403
    set_plan(env, "pro")
    assert env.client.get("/api/profile").status_code == 200


# ---- auth ---------------------------------------------------------------------------------------------------

def test_magic_link_is_single_use_and_creates_session(env):
    env.client.post("/api/auth/request", json={"email": "New@Example.com"})
    token = env.mailer.outbox[-1].text.split("#login=")[1].split()[0]
    assert env.mailer.outbox[-1].to == "new@example.com"
    r = env.client.post("/api/auth/verify", json={"token": token})
    assert r.status_code == 200 and r.json()["email"] == "new@example.com" and r.json()["plan"] == "free"
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=lax" in r.headers["set-cookie"].lower()
    assert env.client.get("/api/me").json()["authenticated"] is True
    env.client.cookies.clear()
    assert env.client.post("/api/auth/verify", json={"token": token}).status_code == 400  # replay


def test_bad_email_and_wrong_token(env):
    assert env.client.post("/api/auth/request", json={"email": "nope"}).status_code == 422
    assert env.client.post("/api/auth/verify", json={"token": "x" * 40}).status_code == 400


def test_login_request_rate_limit_per_address_is_silent(env):
    for _ in range(8):
        assert env.client.post("/api/auth/request", json={"email": "spam@example.com"}).status_code == 200
    assert len([m for m in env.mailer.outbox if m.to == "spam@example.com"]) == env.settings.login_requests_per_hour


def test_logout_ends_session(env):
    login(env)
    assert env.client.post("/api/auth/logout").status_code == 200
    assert env.client.get("/api/me").json()["authenticated"] is False


def test_csrf_blocks_cookie_requests_from_other_origins(env):
    login(env)
    r = env.client.post("/api/auth/logout", headers={"Origin": "https://evil.example"})
    assert r.status_code == 403
    assert env.client.get("/api/me").json()["authenticated"] is True


# ---- admin / pipeline ---------------------------------------------------------------------------------------

def test_admin_endpoints_need_token_and_valid_json(env):
    assert env.client.put("/api/admin/datasets/releases", content="{}").status_code == 401
    assert env.client.put("/api/admin/datasets/releases", content="{}", headers={"Authorization": "Bearer wrong"}).status_code == 401
    h = {"Authorization": f"Bearer {ADMIN}"}
    assert env.client.put("/api/admin/datasets/releases", content="not json", headers=h).status_code == 422
    assert env.client.put("/api/admin/datasets/evil", content="{}", headers=h).status_code == 404
    assert env.client.put("/api/admin/datasets/history", content='{"a":1}', headers=h).status_code == 200
    assert env.client.get("/api/admin/datasets/history", headers=h).json() == {"a": 1}
    assert env.client.get("/api/admin/datasets/post_cache", headers=h).status_code == 404


# ---- billing ------------------------------------------------------------------------------------------------

def test_signature_verification():
    import hashlib
    import hmac
    payload = b'{"a":1}'
    sig = hmac.new(b"s", b"100." + payload, hashlib.sha256).hexdigest()
    assert verify_signature(payload, f"t=100,v1={sig}", "s", at=100)
    assert not verify_signature(payload, f"t=100,v1={sig}", "other", at=100)
    assert not verify_signature(payload + b" ", f"t=100,v1={sig}", "s", at=100)
    assert not verify_signature(payload, f"t=100,v1={sig}", "s", at=100 + 301)  # replay window
    assert not verify_signature(payload, "", "s", at=100)
    assert not verify_signature(payload, f"t=100,v1={sig}", "", at=100)


def test_webhook_rejects_unsigned(env):
    assert env.client.post("/api/stripe/webhook", content="{}").status_code == 400
    assert post_webhook(env, stripe_event("x", {}, "evt_1"), secret="wrong").status_code == 400


def test_subscription_lifecycle_sets_plan(env):
    login(env)
    uid = user_id(env)
    ev = lambda t, o, i, c: post_webhook(env, stripe_event(t, o, i, c))  # noqa: E731
    assert ev("customer.subscription.created", sub_obj(uid, "price_basic"), "evt_1", 1000).json()["result"] == "applied"
    assert env.client.get("/api/me").json()["plan"] == "basic"
    ev("customer.subscription.updated", sub_obj(uid, "price_pro"), "evt_2", 2000)
    me = env.client.get("/api/me").json()
    assert me["plan"] == "pro" and me["features"]["alerts"] and me["subscription"]["can_manage"]
    ev("customer.subscription.updated", sub_obj(uid, "price_pro", status="past_due"), "evt_3", 3000)
    assert env.client.get("/api/me").json()["plan"] == "pro"  # grace period while Stripe retries the card
    ev("customer.subscription.updated", sub_obj(uid, "price_pro", status="unpaid"), "evt_4", 4000)
    assert env.client.get("/api/me").json()["plan"] == "free"
    ev("customer.subscription.updated", sub_obj(uid, "price_basic"), "evt_5", 5000)
    assert env.client.get("/api/me").json()["plan"] == "basic"
    ev("customer.subscription.deleted", sub_obj(uid, "price_basic", status="canceled"), "evt_6", 6000)
    assert env.client.get("/api/me").json()["plan"] == "free"


def test_webhook_duplicates_and_out_of_order_events_are_ignored(env):
    login(env)
    uid = user_id(env)
    assert post_webhook(env, stripe_event("customer.subscription.updated", sub_obj(uid, "price_pro"), "evt_a", 2000)).json()["result"] == "applied"
    assert post_webhook(env, stripe_event("customer.subscription.updated", sub_obj(uid, "price_pro"), "evt_a", 2000)).json()["result"] == "duplicate"
    # an older "basic" event arrives late: must not downgrade
    post_webhook(env, stripe_event("customer.subscription.updated", sub_obj(uid, "price_basic"), "evt_b", 1000))
    assert env.client.get("/api/me").json()["plan"] == "pro"


def test_unknown_price_does_not_grant_a_plan(env):
    login(env)
    uid = user_id(env)
    post_webhook(env, stripe_event("customer.subscription.created", sub_obj(uid, "price_mystery"), "evt_x", 1000))
    assert env.client.get("/api/me").json()["plan"] == "free"


def test_checkout_session_for_selected_plan(env):
    assert env.client.post("/api/billing/checkout", json={"plan": "pro"}).status_code == 401
    login(env)
    uid = user_id(env)
    r = env.client.post("/api/billing/checkout", json={"plan": "pro"})
    assert r.status_code == 200 and r.json()["url"].startswith("https://checkout.stripe.test")
    _, path, body = env.stripe.calls[-1]
    assert path == "/v1/checkout/sessions"
    assert "price_pro" in body and f"client_reference_id={uid}" in body and "mode=subscription" in body
    assert env.client.post("/api/billing/checkout", json={"plan": "free"}).status_code == 400
    assert env.client.post("/api/billing/checkout", json={"plan": "enterprise"}).status_code == 400


def test_checkout_refused_when_already_subscribed_and_portal_needs_customer(env):
    login(env)
    assert env.client.post("/api/billing/portal").status_code == 409
    uid = user_id(env)
    post_webhook(env, stripe_event("customer.subscription.created", sub_obj(uid, "price_basic"), "evt_1", 1000))
    assert env.client.post("/api/billing/checkout", json={"plan": "pro"}).status_code == 409
    assert env.client.post("/api/billing/portal").json()["url"].startswith("https://billing.stripe.test")


def test_delete_account_cancels_subscription_first(env):
    login(env)
    uid = user_id(env)
    post_webhook(env, stripe_event("customer.subscription.created", sub_obj(uid, "price_pro"), "evt_1", 1000))
    assert env.client.delete("/api/me").status_code == 200
    assert ("DELETE", "/v1/subscriptions/sub_1", "") in env.stripe.calls
    assert env.client.get("/api/me").json()["authenticated"] is False
    from app.db import connect
    conn = connect(env.settings.db_path)
    assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0
    conn.close()


# ---- Pro: favorites + alerts --------------------------------------------------------------------------------

def pro_session(env, comics):
    upload(env, dataset(*comics))
    login(env)
    set_plan(env, "pro")


def test_favorites_roundtrip_and_import(env):
    pro_session(env, [])
    r = env.client.post("/api/favorites", json={"type": "creators", "name": "  Jonathan   Hickman "})
    assert r.json() == {"creators": ["Jonathan Hickman"], "characters": []}
    env.client.post("/api/favorites", json={"type": "creators", "name": "jonathan hickman"})  # same name, folded
    r = env.client.post("/api/favorites/import", json={"creators": ["Jonathan Hickman", "Tom King"], "characters": ["Batman"]})
    assert r.json() == {"creators": ["Jonathan Hickman", "Tom King"], "characters": ["Batman"]}
    r = env.client.post("/api/favorites/delete", json={"type": "creators", "name": "TOM KING"})
    assert r.json()["creators"] == ["Jonathan Hickman"]
    assert env.client.post("/api/favorites", json={"type": "bogus", "name": "xx"}).status_code == 422
    assert env.client.post("/api/favorites", json={"type": "creators", "name": "x"}).status_code == 422


def test_rule_validation(env):
    pro_session(env, [])
    put = lambda rules: env.client.put("/api/alerts/rules", json={"rules": rules})  # noqa: E731
    assert put([{"kind": "hype", "threshold": 11}]).status_code == 422
    assert put([{"kind": "hype", "threshold": 0}]).status_code == 422
    assert put([{"kind": "hype"}]).status_code == 422
    assert put([{"kind": "nonsense", "threshold": 5}]).status_code == 422
    assert put([{"kind": "hype", "threshold": 5}, {"kind": "hype", "threshold": 6}]).status_code == 422
    ok = put([{"kind": "favorites", "email": True}, {"kind": "overall", "threshold": 7.3, "on_page": True}])
    assert ok.status_code == 200
    rules = {r["kind"]: r for r in ok.json()["rules"]}
    assert rules["overall"]["threshold"] == 7.5 and rules["favorites"]["email"] is True


def run_alerts(env):
    r = env.client.post("/api/admin/alerts/run", headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200
    return r.json()


def test_new_rule_is_baselined_then_only_new_matches_alert(env):
    pro_session(env, [comic("pw_1", "Existing Hot", hype=9)])
    env.client.put("/api/alerts/rules", json={"rules": [{"kind": "hype", "threshold": 8, "on_page": True, "email": True}]})
    assert env.client.get("/api/alerts").json() == {"unread": 0, "events": []}  # existing match recorded silently
    env.mailer.outbox.clear()
    assert run_alerts(env)["new_events"] == 0 and env.mailer.outbox == []

    env.mailer.outbox.clear()
    upload(env, dataset(comic("pw_1", "Existing Hot", hype=9), comic("pw_2", "New Hot", hype=8), comic("pw_3", "Meh", hype=4)))
    res = run_alerts(env)
    assert res == {"users": 1, "new_events": 1, "emails": 1}
    feed = env.client.get("/api/alerts").json()
    assert feed["unread"] == 1 and feed["events"][0]["title"] == "New Hot" and "Hype 8" in feed["events"][0]["message"]
    assert len(env.mailer.outbox) == 1 and "New Hot" in env.mailer.outbox[0].text and env.mailer.outbox[0].to == "reader@example.com"

    assert run_alerts(env)["new_events"] == 0 and len(env.mailer.outbox) == 1  # idempotent: no duplicates
    env.client.post("/api/alerts/read", json={})
    assert env.client.get("/api/alerts").json()["unread"] == 0


def test_score_rising_over_threshold_alerts_once(env):
    pro_session(env, [comic("pw_1", "Rising", invest=6)])
    env.client.put("/api/alerts/rules", json={"rules": [{"kind": "invest", "threshold": 8, "email": False}]})
    upload(env, dataset(comic("pw_1", "Rising", invest=8)))
    assert run_alerts(env)["new_events"] == 1
    upload(env, dataset(comic("pw_1", "Rising", invest=9)))
    assert run_alerts(env)["new_events"] == 0
    assert all("PanelWatch alert" not in m.subject for m in env.mailer.outbox)  # page only


def test_favorites_alert_matches_creators_and_characters_accent_insensitively(env):
    pro_session(env, [])
    env.client.post("/api/favorites", json={"type": "creators", "name": "Carlos Pacheco"})
    env.client.post("/api/favorites", json={"type": "characters", "name": "Spider-Man"})
    env.client.put("/api/alerts/rules", json={"rules": [{"kind": "favorites", "email": False}]})
    upload(env, dataset(
        comic("pw_1", "Unrelated", writer="Nobody"),
        comic("pw_2", "Some Book", writer="Carlos Pachéco"),
        comic("pw_3", "SPIDER-MAN: Reign #1", writer="Other"),
        comic("pw_4", "Spider-Manor", writer="Other"),   # whole-word match only
    ))
    run_alerts(env)
    titles = sorted(e["title"] for e in env.client.get("/api/alerts").json()["events"])
    assert titles == ["SPIDER-MAN: Reign #1", "Some Book"]


def test_overall_threshold_and_art_threshold(env):
    pro_session(env, [])
    env.client.put("/api/alerts/rules", json={"rules": [{"kind": "overall", "threshold": 8}, {"kind": "art", "threshold": 9}]})
    upload(env, dataset(
        comic("pw_1", "Great all-round", hype=9, invest=8, art=8),   # overall 8.3
        comic("pw_2", "Pretty", hype=3, invest=3, art=9),            # overall 5.5, art 9
        comic("pw_3", "Nothing", hype=5, invest=5, art=5),
    ))
    run_alerts(env)
    got = {(e["title"], e["kind"]) for e in env.client.get("/api/alerts").json()["events"]}
    assert got == {("Great all-round", "overall"), ("Pretty", "art")}


def test_email_failure_is_retried_and_downgrade_stops_alerts(env):
    pro_session(env, [])
    env.client.put("/api/alerts/rules", json={"rules": [{"kind": "hype", "threshold": 8, "email": True}]})
    upload(env, dataset(comic("pw_1", "Hot", hype=9)))

    real_send = env.mailer.send
    env.mailer.send = lambda m: (_ for _ in ()).throw(RuntimeError("smtp down"))
    assert run_alerts(env)["emails"] == 0
    env.mailer.send = real_send
    env.mailer.outbox.clear()
    assert run_alerts(env)["emails"] == 1 and len(env.mailer.outbox) == 1  # retried

    upload(env, dataset(comic("pw_1", "Hot", hype=9), comic("pw_2", "Hotter", hype=10)))
    set_plan(env, "basic")
    env.mailer.outbox.clear()
    assert run_alerts(env) == {"users": 0, "new_events": 0, "emails": 0}
    assert env.mailer.outbox == []


def test_expired_issues_do_not_alert(env):
    pro_session(env, [])
    env.client.put("/api/alerts/rules", json={"rules": [{"kind": "hype", "threshold": 8}]})
    upload(env, dataset(comic("pw_old", "Expired", hype=10, foc="2020-01-01")))
    assert run_alerts(env)["new_events"] == 0


def test_alert_helpers_fold_and_whole_word():
    assert alerts.contains_name("Written by Zoë Quinn", "zoe quinn")
    assert not alerts.contains_name("Spider-Manor", "Spider-Man")
    assert alerts.contains_name("SPIDER-MAN #1", "spider-man")


# ---- marks (Interested / Wanted) ----------------------------------------------------------------------------

def test_marks_stored_per_account_for_basic_and_up(env):
    assert env.client.get("/api/marks").status_code == 401
    login(env)
    assert env.client.get("/api/marks").status_code == 403  # free
    set_plan(env, "basic")
    body = {"marks": {
        "pw_abc123": {"starred": True, "subscribed": True, "want_covers": ["B", 1], "user_note": " hi ", "evil": "x"},
        "pw_def456": {"starred": False},                  # empty -> dropped
        "../etc": {"starred": True},                      # bad id -> dropped
    }}
    r = env.client.put("/api/marks", json=body)
    assert r.json()["marks"] == {"pw_abc123": {"starred": True, "subscribed": True, "want_covers": ["B", "1"], "user_note": "hi"}}
    assert env.client.get("/api/marks").json() == r.json()
    env.client.put("/api/marks", json={"marks": {}})
    assert env.client.get("/api/marks").json() == {"marks": {}}
