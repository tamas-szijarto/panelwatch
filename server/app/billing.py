"""Stripe Billing: Checkout, customer portal, webhook verification and plan sync.

Talks to the Stripe REST API directly (httpx), so the money path has no SDK/API-version coupling and is easy to test.
The plan stored on the user is always derived from the Stripe subscription (status + price), never from the browser.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import sqlite3
import time
from typing import Any, Optional

import httpx

from .config import Settings
from .plans import ACTIVE_STATUSES
from .security import now

log = logging.getLogger("panelwatch.billing")


class BillingError(Exception):
    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


def plan_prices(settings: Settings) -> dict[str, str]:
    """plan -> Stripe price id (only configured ones)."""
    return {p: pid for p, pid in (("basic", settings.stripe_price_basic), ("pro", settings.stripe_price_pro)) if pid}


def plan_for_price(settings: Settings, price_id: Optional[str]) -> Optional[str]:
    for plan, pid in plan_prices(settings).items():
        if pid and pid == price_id:
            return plan
    return None


def _stripe(settings: Settings, http: httpx.Client, method: str, path: str, data: Optional[dict] = None) -> dict:
    if not settings.stripe_secret_key:
        raise BillingError("Payments are not configured on this server.", 503)
    try:
        resp = http.request(
            method,
            f"{settings.stripe_api_base}{path}",
            data=data,
            headers={"Authorization": f"Bearer {settings.stripe_secret_key}"},
            timeout=20,
        )
    except httpx.HTTPError as exc:
        log.error("Stripe request failed: %s", exc)
        raise BillingError("The payment provider is unreachable, please try again.", 502)
    body = resp.json() if resp.content else {}
    if resp.status_code >= 400:
        log.error("Stripe %s %s -> %s %s", method, path, resp.status_code, body.get("error", {}).get("message"))
        raise BillingError("The payment provider rejected the request.", 502)
    return body


def create_checkout_session(settings: Settings, http: httpx.Client, user: sqlite3.Row, plan: str) -> str:
    prices = plan_prices(settings)
    if plan not in prices:
        raise BillingError("Unknown or unavailable plan.", 400)
    if user["plan"] != "free" or (user["stripe_subscription_id"] and user["sub_status"] in ACTIVE_STATUSES):
        raise BillingError("You already have a subscription: change or cancel it from Manage billing.", 409)
    data: dict[str, Any] = {
        "mode": "subscription",
        "line_items[0][price]": prices[plan],
        "line_items[0][quantity]": 1,
        "client_reference_id": str(user["id"]),
        "subscription_data[metadata][user_id]": str(user["id"]),
        "metadata[user_id]": str(user["id"]),
        "allow_promotion_codes": "true",
        "success_url": f"{settings.base_url}/?checkout=success",
        "cancel_url": f"{settings.base_url}/?checkout=cancel",
    }
    if user["stripe_customer_id"]:
        data["customer"] = user["stripe_customer_id"]
    else:
        data["customer_email"] = user["email"]
    return _stripe(settings, http, "POST", "/v1/checkout/sessions", data)["url"]


def create_portal_session(settings: Settings, http: httpx.Client, user: sqlite3.Row) -> str:
    if not user["stripe_customer_id"]:
        raise BillingError("No billing account yet: pick a plan first.", 409)
    data = {"customer": user["stripe_customer_id"], "return_url": f"{settings.base_url}/"}
    return _stripe(settings, http, "POST", "/v1/billing_portal/sessions", data)["url"]


def cancel_subscription_now(settings: Settings, http: httpx.Client, subscription_id: str) -> None:
    """Immediately ends a subscription (used when an account is deleted). Raises BillingError on failure."""
    _stripe(settings, http, "DELETE", f"/v1/subscriptions/{subscription_id}")


# ---- Webhooks -------------------------------------------------------------------------------------------------

def verify_signature(payload: bytes, header: str, secret: str, tolerance: int = 300, at: Optional[int] = None) -> bool:
    """Stripe-Signature: t=<ts>,v1=<hmac_sha256(secret, f"{ts}.{payload}")>[,v1=...]"""
    if not secret or not header:
        return False
    parts: dict[str, list[str]] = {}
    for item in header.split(","):
        k, _, v = item.strip().partition("=")
        parts.setdefault(k, []).append(v)
    try:
        ts = int(parts.get("t", [""])[0])
    except ValueError:
        return False
    if abs((at if at is not None else int(time.time())) - ts) > tolerance:
        return False
    expected = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in parts.get("v1", []))


def _find_user(conn: sqlite3.Connection, customer_id: Optional[str], user_id_hint: Optional[str]) -> Optional[sqlite3.Row]:
    if customer_id:
        row = conn.execute("SELECT * FROM users WHERE stripe_customer_id = ?", (customer_id,)).fetchone()
        if row:
            return row
    if user_id_hint and str(user_id_hint).isdigit():
        return conn.execute("SELECT * FROM users WHERE id = ?", (int(user_id_hint),)).fetchone()
    return None


def _apply_subscription(conn: sqlite3.Connection, settings: Settings, sub: dict, event_ts: int, deleted: bool) -> None:
    user = _find_user(conn, sub.get("customer"), (sub.get("metadata") or {}).get("user_id"))
    if not user:
        log.warning("Stripe subscription %s has no matching user", sub.get("id"))
        return
    if event_ts < user["stripe_event_ts"]:
        return  # an older event arrived late; the newer state is already applied
    if user["stripe_subscription_id"] and sub.get("id") != user["stripe_subscription_id"] and not deleted:
        # A different subscription than the tracked one: only adopt it when the tracked one is no longer active.
        if user["sub_status"] in ACTIVE_STATUSES:
            log.warning("Ignoring second subscription %s for user %s", sub.get("id"), user["id"])
            return
    if deleted and user["stripe_subscription_id"] and sub.get("id") != user["stripe_subscription_id"]:
        return  # an old, replaced subscription ended

    status = "canceled" if deleted else str(sub.get("status") or "")
    items = ((sub.get("items") or {}).get("data")) or []
    price_id = ((items[0] or {}).get("price") or {}).get("id") if items else None
    plan = plan_for_price(settings, price_id)
    if plan is None and status in ACTIVE_STATUSES:
        log.error("Unknown Stripe price %s on subscription %s: plan left unchanged", price_id, sub.get("id"))
        plan = user["plan"] if user["plan"] != "free" else None
        if plan is None:
            return
    effective = plan if (status in ACTIVE_STATUSES and plan) else "free"
    period_end = sub.get("current_period_end") or (items[0].get("current_period_end") if items else None)
    conn.execute(
        """UPDATE users SET plan = ?, sub_status = ?, stripe_customer_id = COALESCE(?, stripe_customer_id),
           stripe_subscription_id = ?, current_period_end = ?, cancel_at_period_end = ?, stripe_event_ts = ?
           WHERE id = ?""",
        (effective, status, sub.get("customer"), sub.get("id"), period_end,
         1 if sub.get("cancel_at_period_end") else 0, event_ts, user["id"]),
    )


def handle_event(conn: sqlite3.Connection, settings: Settings, event: dict) -> str:
    """Applies one verified Stripe event. Idempotent: a repeated event id is ignored."""
    event_id = event.get("id")
    etype = event.get("type", "")
    obj = (event.get("data") or {}).get("object") or {}
    event_ts = int(event.get("created") or now())

    conn.execute("BEGIN IMMEDIATE")
    try:
        if conn.execute("INSERT OR IGNORE INTO stripe_events (id, received_at) VALUES (?, ?)", (event_id, now())).rowcount == 0:
            conn.execute("ROLLBACK")
            return "duplicate"
        if etype == "checkout.session.completed" and obj.get("mode") == "subscription":
            uid = obj.get("client_reference_id") or (obj.get("metadata") or {}).get("user_id")
            user = _find_user(conn, None, uid)
            if user and obj.get("customer"):
                conn.execute(
                    "UPDATE users SET stripe_customer_id = ?, stripe_subscription_id = COALESCE(?, stripe_subscription_id) WHERE id = ?",
                    (obj["customer"], obj.get("subscription"), user["id"]),
                )
        elif etype in ("customer.subscription.created", "customer.subscription.updated"):
            _apply_subscription(conn, settings, obj, event_ts, deleted=False)
        elif etype == "customer.subscription.deleted":
            _apply_subscription(conn, settings, obj, event_ts, deleted=True)
        else:
            conn.execute("COMMIT")
            return "ignored"
        conn.execute("COMMIT")
        return "applied"
    except Exception:
        conn.execute("ROLLBACK")
        raise


def parse_event(payload: bytes) -> dict:
    return json.loads(payload.decode("utf-8"))
