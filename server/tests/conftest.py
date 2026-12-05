from __future__ import annotations

import hashlib
import hmac
import json
import sys
import time
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.mailer import ConsoleMailer  # noqa: E402

WEBHOOK_SECRET = "whsec_test"
ADMIN = "a" * 32
BASE = "http://testserver"


def comic(cid, title, hype=5, invest=5, art=5, foc="2999-01-01", writer="Some Writer", **extra):
    c = {
        "id": cid, "title": title, "publisher": "Image", "date": "2999-02-01", "foc_date": foc, "foc_source": "PRH",
        "foc_estimated": False, "hype": hype, "invest": invest, "art": art, "writer": writer, "artist": "An Artist",
        "notes": "secret analyst notes", "price": 4.99, "later_printings": [{"label": "2nd", "foc": "2999-01-01", "source": "PRH"}],
    }
    c.update(extra)
    return c


def dataset(*comics, **extra):
    d = {
        "schemaVersion": 1, "updatedAt": "2026-12-04T00:00:00+0000", "focWarnDays": 7,
        "focWarnings": [{"id": "pw_1", "foc_date": "2999-01-01"}], "sourceHealth": {"stats": {}},
        "picks": {"overall": {"id": "pw_1", "title": "One"}, "art": {"id": "pw_gone", "title": "Gone"}},
        "comics": list(comics),
    }
    d.update(extra)
    return d


class FakeStripe:
    """httpx transport that records requests and answers like Stripe."""

    def __init__(self):
        self.calls = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = request.content.decode()
        self.calls.append((request.method, request.url.path, body))
        if request.url.path == "/v1/checkout/sessions":
            return httpx.Response(200, json={"url": "https://checkout.stripe.test/c/1"})
        if request.url.path == "/v1/billing_portal/sessions":
            return httpx.Response(200, json={"url": "https://billing.stripe.test/p/1"})
        if request.method == "DELETE" and request.url.path.startswith("/v1/subscriptions/"):
            return httpx.Response(200, json={"status": "canceled"})
        return httpx.Response(404, json={"error": {"message": "nope"}})


@pytest.fixture()
def env(tmp_path):
    web = tmp_path / "web"
    (web / "assets").mkdir(parents=True)
    (web / "index.html").write_text("<html>ok</html>")
    (web / "data").mkdir()
    (web / "data" / "releases.json").write_text('{"comics":[{"id":"leak"}]}')
    settings = Settings(
        base_url=BASE, data_dir=tmp_path / "var", web_root=web, admin_token=ADMIN, mail_backend="console",
        stripe_secret_key="sk_test_x", stripe_webhook_secret=WEBHOOK_SECRET,
        stripe_price_basic="price_basic", stripe_price_pro="price_pro",
    )
    mailer = ConsoleMailer()
    stripe = FakeStripe()
    http = httpx.Client(transport=httpx.MockTransport(stripe))
    app = create_app(settings, mailer=mailer, http=http)
    client = TestClient(app, base_url=BASE, headers={"Origin": BASE})

    class Env:
        pass

    e = Env()
    e.settings, e.mailer, e.stripe, e.app, e.client, e.tmp = settings, mailer, stripe, app, client, tmp_path
    return e


def upload(env, data):
    r = env.client.put("/api/admin/datasets/releases", content=json.dumps(data), headers={"Authorization": f"Bearer {ADMIN}"})
    assert r.status_code == 200, r.text


def login(env, email="reader@example.com"):
    """Runs the magic-link flow; returns a client that is signed in."""
    env.mailer.outbox.clear()
    assert env.client.post("/api/auth/request", json={"email": email}).status_code == 200
    token = env.mailer.outbox[-1].text.split("#login=")[1].split()[0]
    r = env.client.post("/api/auth/verify", json={"token": token})
    assert r.status_code == 200, r.text
    return env.client


def user_id(env, email="reader@example.com"):
    from app.db import connect
    conn = connect(env.settings.db_path)
    try:
        return conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()["id"]
    finally:
        conn.close()


def set_plan(env, plan, email="reader@example.com"):
    from app.db import connect
    conn = connect(env.settings.db_path)
    try:
        conn.execute("UPDATE users SET plan = ? WHERE email = ?", (plan, email))
    finally:
        conn.close()


def stripe_event(etype, obj, event_id, created=None):
    return {"id": event_id, "type": etype, "created": created or int(time.time()), "data": {"object": obj}}


def post_webhook(env, event, secret=WEBHOOK_SECRET, ts=None):
    payload = json.dumps(event).encode()
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return env.client.post("/api/stripe/webhook", content=payload, headers={"Stripe-Signature": f"t={ts},v1={sig}"})


def sub_obj(user_id_, price="price_pro", status="active", sub_id="sub_1", customer="cus_1", **extra):
    o = {
        "id": sub_id, "customer": customer, "status": status, "metadata": {"user_id": str(user_id_)},
        "items": {"data": [{"price": {"id": price}}]}, "current_period_end": 2000000000, "cancel_at_period_end": False,
    }
    o.update(extra)
    return o
