"""PanelWatch web app: serves the UI and the subscription API (accounts, billing, gated data, Pro profile, alerts)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.concurrency import run_in_threadpool
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import alerts, auth, billing
from .config import Settings
from .datasets import NAMES, DatasetStore
from .db import connect, migrate
from .mailer import make_mailer
from .plans import PRICES, at_least, features_for, redact_dataset
from .security import RateLimiter, constant_time_equals, now

log = logging.getLogger("panelwatch")

UNSAFE = {"POST", "PUT", "PATCH", "DELETE"}
MAX_FAVORITES = 200


class EmailBody(BaseModel):
    email: str = Field(max_length=254)


class TokenBody(BaseModel):
    token: str = Field(max_length=200)


class PlanBody(BaseModel):
    plan: str = Field(max_length=20)


class ProfileBody(BaseModel):
    display_name: str = Field(default="", max_length=60)


class FavoriteBody(BaseModel):
    type: str = Field(max_length=20)
    name: str = Field(max_length=120)


class FavoriteImport(BaseModel):
    creators: list[str] = Field(default_factory=list, max_length=MAX_FAVORITES)
    characters: list[str] = Field(default_factory=list, max_length=MAX_FAVORITES)


class RulesBody(BaseModel):
    rules: list[dict[str, Any]] = Field(max_length=10)


class MarksBody(BaseModel):
    marks: dict[str, dict[str, Any]] = Field(max_length=2000)


MARK_ID_RE = re.compile(r"^pw_[a-f0-9]{6,32}$")


def clean_marks(raw: dict) -> dict:
    """Keeps only the known per-issue keys with sane types; empty entries are dropped."""
    out: dict = {}
    for cid, v in raw.items():
        if not MARK_ID_RE.match(cid) or not isinstance(v, dict):
            continue
        m: dict = {}
        if v.get("starred") is True:
            m["starred"] = True
        if v.get("subscribed") is True:
            m["subscribed"] = True
        covers = v.get("want_covers")
        if isinstance(covers, list):
            cl = [str(c)[:40] for c in covers if isinstance(c, (str, int))][:20]
            if cl:
                m["want_covers"] = cl
        note = v.get("user_note")
        if isinstance(note, str) and note.strip():
            m["user_note"] = note.strip()[:500]
        if m:
            out[cid] = m
    return out


class ReadBody(BaseModel):
    ids: Optional[list[int]] = Field(default=None, max_length=200)  # None = mark everything read


def clean_name(raw: str) -> str:
    s = "".join(ch for ch in unicodedata.normalize("NFC", raw or "") if ch.isprintable())
    return re.sub(r"\s+", " ", s).strip()[:60]


def create_app(settings: Optional[Settings] = None, mailer=None, http: Optional[httpx.Client] = None) -> FastAPI:
    settings = settings or Settings.from_env()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    migrate(settings.db_path)
    store = DatasetStore(settings.dataset_dir)
    mailer = mailer or make_mailer(settings)
    http = http or httpx.Client()
    login_limiter = RateLimiter(20, 3600)   # per client IP: protects against mail-bombing other people
    verify_limiter = RateLimiter(30, 900)

    for problem in settings.validate_for_production():
        log.warning("config: %s", problem)

    app = FastAPI(title="PanelWatch", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.settings, app.state.mailer, app.state.store = settings, mailer, store
    base_origin = "{0.scheme}://{0.netloc}".format(urlsplit(settings.base_url))

    # ---- plumbing ---------------------------------------------------------------------------------------------

    def get_conn():
        conn = connect(settings.db_path)
        try:
            yield conn
        finally:
            conn.close()

    def current_user(request: Request, conn: sqlite3.Connection = Depends(get_conn)) -> Optional[sqlite3.Row]:
        return auth.user_for_session(conn, request.cookies.get(auth.SESSION_COOKIE))

    def require_user(user=Depends(current_user)) -> sqlite3.Row:
        if not user:
            raise HTTPException(401, "Sign in required")
        return user

    def require_pro(user=Depends(require_user)) -> sqlite3.Row:
        if not at_least(user["plan"], "pro"):
            raise HTTPException(403, "This feature is part of the Pro plan")
        return user

    def require_admin(request: Request) -> None:
        header = request.headers.get("authorization", "")
        token = header[7:] if header.lower().startswith("bearer ") else ""
        if not settings.admin_token or not token or not constant_time_equals(token, settings.admin_token):
            raise HTTPException(401, "Unauthorized")

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else "unknown"

    @app.middleware("http")
    async def security_layer(request: Request, call_next):
        # CSRF: a cookie-authenticated state change must come from our own origin.
        if request.method in UNSAFE and request.cookies.get(auth.SESSION_COOKIE):
            origin = request.headers.get("origin")
            if origin is None and request.headers.get("referer"):
                origin = "{0.scheme}://{0.netloc}".format(urlsplit(request.headers["referer"]))
            if origin != base_origin:
                return JSONResponse({"detail": "Cross-site request blocked"}, status_code=403)
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.url.path.startswith("/api/"):
            response.headers["Cache-Control"] = "private, no-store"
        return response

    def comics_now() -> list:
        """Current full issue list (FOC-expired removed) for alert evaluation."""
        data = store.read_json("releases") or {}
        return redact_dataset(data, "pro")["comics"]

    def set_session_cookie(response: Response, token: str) -> None:
        response.set_cookie(
            auth.SESSION_COOKIE, token, max_age=settings.session_days * 86400, httponly=True,
            secure=settings.secure_cookies, samesite="lax", path="/",
        )

    def user_payload(user: Optional[sqlite3.Row]) -> dict[str, Any]:
        plan = user["plan"] if user else "free"
        out: dict[str, Any] = {
            "authenticated": bool(user), "plan": plan, "features": features_for(plan),
            "prices": PRICES, "checkout_enabled": bool(billing.plan_prices(settings) and settings.stripe_secret_key),
        }
        if user:
            out.update(
                email=user["email"], display_name=user["display_name"],
                subscription={
                    "status": user["sub_status"], "cancel_at_period_end": bool(user["cancel_at_period_end"]),
                    "current_period_end": user["current_period_end"], "can_manage": bool(user["stripe_customer_id"]),
                },
            )
        return out

    # ---- public API -------------------------------------------------------------------------------------------

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/api/me")
    def me(user=Depends(current_user)):
        return user_payload(user)

    @app.get("/api/releases")
    def releases(user=Depends(current_user)):
        data = store.read_json("releases")
        if data is None:
            return {"comics": [], "plan": user["plan"] if user else "free", "note": "No data has been published yet."}
        return redact_dataset(data, user["plan"] if user else "free")

    @app.post("/api/auth/request")
    def auth_request(body: EmailBody, request: Request, conn=Depends(get_conn)):
        email = auth.normalize_email(body.email)
        if not email:
            raise HTTPException(422, "Enter a valid e-mail address")
        if not login_limiter.allow(client_ip(request)):
            raise HTTPException(429, "Too many requests, try again later")
        try:
            auth.request_login(conn, settings, mailer, email)
        except Exception:  # noqa: BLE001 - never reveal mail delivery problems per address
            log.exception("sign-in mail failed")
        return {"ok": True, "message": "If the address is valid, a sign-in link is on its way."}

    @app.post("/api/auth/verify")
    def auth_verify(body: TokenBody, request: Request, response: Response, conn=Depends(get_conn)):
        if not verify_limiter.allow(client_ip(request)):
            raise HTTPException(429, "Too many attempts, try again later")
        result = auth.verify_login(conn, settings, body.token)
        if not result:
            raise HTTPException(400, "This sign-in link is invalid or has expired. Request a new one.")
        session, user = result
        set_session_cookie(response, session)
        return user_payload(user)

    @app.post("/api/auth/logout")
    def auth_logout(request: Request, response: Response, conn=Depends(get_conn)):
        auth.end_session(conn, request.cookies.get(auth.SESSION_COOKIE))
        response.delete_cookie(auth.SESSION_COOKIE, path="/")
        return {"ok": True}

    @app.delete("/api/me")
    def delete_me(response: Response, user=Depends(require_user), conn=Depends(get_conn)):
        """Deletes the account and all its data; an active subscription is cancelled first (no orphaned charges)."""
        if user["stripe_subscription_id"] and user["sub_status"] in billing.ACTIVE_STATUSES:
            try:
                billing.cancel_subscription_now(settings, http, user["stripe_subscription_id"])
            except billing.BillingError as exc:
                raise HTTPException(exc.status, "Could not cancel your subscription, so the account was not deleted: " + str(exc))
        conn.execute("DELETE FROM users WHERE id = ?", (user["id"],))
        response.delete_cookie(auth.SESSION_COOKIE, path="/")
        return {"ok": True}

    # ---- billing ----------------------------------------------------------------------------------------------

    @app.post("/api/billing/checkout")
    def billing_checkout(body: PlanBody, user=Depends(require_user)):
        try:
            return {"url": billing.create_checkout_session(settings, http, user, body.plan)}
        except billing.BillingError as exc:
            raise HTTPException(exc.status, str(exc))

    @app.post("/api/billing/portal")
    def billing_portal(user=Depends(require_user)):
        try:
            return {"url": billing.create_portal_session(settings, http, user)}
        except billing.BillingError as exc:
            raise HTTPException(exc.status, str(exc))

    @app.post("/api/stripe/webhook")
    async def stripe_webhook(request: Request):
        payload = await request.body()
        if not billing.verify_signature(payload, request.headers.get("stripe-signature", ""), settings.stripe_webhook_secret):
            raise HTTPException(400, "Bad signature")
        try:
            event = billing.parse_event(payload)
        except ValueError:
            raise HTTPException(400, "Bad payload")

        def apply() -> str:  # sqlite connections are thread-bound: open it in the worker thread that uses it
            conn = connect(settings.db_path)
            try:
                return billing.handle_event(conn, settings, event)
            finally:
                conn.close()

        result = await run_in_threadpool(apply)  # an exception -> 500 -> Stripe retries the event
        return {"received": True, "result": result}

    # ---- Interested / Wanted marks (Basic and up), stored with the account -------------------------------------

    def require_details(user=Depends(require_user)) -> sqlite3.Row:
        if not at_least(user["plan"], "basic"):
            raise HTTPException(403, "Marks are part of the Basic and Pro plans")
        return user

    def marks_of(conn: sqlite3.Connection, user_id: int) -> dict:
        rows = conn.execute("SELECT comic_id, data FROM marks WHERE user_id = ?", (user_id,)).fetchall()
        return {r["comic_id"]: json.loads(r["data"]) for r in rows}

    @app.get("/api/marks")
    def marks_get(user=Depends(require_details), conn=Depends(get_conn)):
        return {"marks": marks_of(conn, user["id"])}

    @app.put("/api/marks")
    def marks_put(body: MarksBody, user=Depends(require_details), conn=Depends(get_conn)):
        """Replaces the account's marks with the browser's current set (last write wins)."""
        marks = clean_marks(body.marks)
        t = now()
        conn.execute("BEGIN IMMEDIATE")
        try:
            conn.execute("DELETE FROM marks WHERE user_id = ?", (user["id"],))
            conn.executemany(
                "INSERT INTO marks (user_id, comic_id, data, updated_at) VALUES (?, ?, ?, ?)",
                [(user["id"], cid, json.dumps(v, separators=(",", ":")), t) for cid, v in marks.items()],
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return {"marks": marks}

    # ---- Pro: profile, favorites, alerts ----------------------------------------------------------------------

    def favorites_of(conn: sqlite3.Connection, user_id: int) -> dict[str, list]:
        rows = conn.execute("SELECT type, name FROM favorites WHERE user_id = ? ORDER BY name_fold", (user_id,)).fetchall()
        return {t: [r["name"] for r in rows if r["type"] == t] for t in ("creators", "characters")}

    def add_favorite(conn: sqlite3.Connection, user_id: int, ftype: str, raw_name: str) -> None:
        name = clean_name(raw_name)
        if ftype not in ("creators", "characters") or len(name) < 2:
            raise HTTPException(422, "Enter a name of at least 2 characters")
        count = conn.execute("SELECT COUNT(*) FROM favorites WHERE user_id = ?", (user_id,)).fetchone()[0]
        if count >= MAX_FAVORITES * 2:
            raise HTTPException(422, "Favorites limit reached")
        conn.execute(
            "INSERT OR IGNORE INTO favorites (user_id, type, name, name_fold, created_at) VALUES (?, ?, ?, ?, ?)",
            (user_id, ftype, name, alerts.fold(name), now()),
        )

    def baseline_favorites(conn: sqlite3.Connection, user_id: int) -> None:
        if any(r["kind"] == "favorites" for r in alerts.get_rules(conn, user_id)):
            alerts.record_matches(conn, user_id, comics_now(), baseline=True)

    @app.get("/api/profile")
    def profile_get(user=Depends(require_pro), conn=Depends(get_conn)):
        return {
            **user_payload(user),
            "favorites": favorites_of(conn, user["id"]),
            "rules": alerts.get_rules(conn, user["id"]),
        }

    @app.put("/api/profile")
    def profile_put(body: ProfileBody, user=Depends(require_pro), conn=Depends(get_conn)):
        conn.execute("UPDATE users SET display_name = ? WHERE id = ?", (clean_name(body.display_name), user["id"]))
        return {"ok": True}

    @app.post("/api/favorites")
    def favorites_add(body: FavoriteBody, user=Depends(require_pro), conn=Depends(get_conn)):
        add_favorite(conn, user["id"], body.type, body.name)
        baseline_favorites(conn, user["id"])
        return favorites_of(conn, user["id"])

    @app.post("/api/favorites/delete")
    def favorites_remove(body: FavoriteBody, user=Depends(require_pro), conn=Depends(get_conn)):
        conn.execute(
            "DELETE FROM favorites WHERE user_id = ? AND type = ? AND name_fold = ?",
            (user["id"], body.type, alerts.fold(clean_name(body.name))),
        )
        return favorites_of(conn, user["id"])

    @app.post("/api/favorites/import")
    def favorites_import(body: FavoriteImport, user=Depends(require_pro), conn=Depends(get_conn)):
        """Merges favorites that were saved in this browser before the account existed."""
        for ftype in ("creators", "characters"):
            for name in getattr(body, ftype):
                try:
                    add_favorite(conn, user["id"], ftype, name)
                except HTTPException:
                    continue
        baseline_favorites(conn, user["id"])
        return favorites_of(conn, user["id"])

    @app.get("/api/alerts/rules")
    def rules_get(user=Depends(require_pro), conn=Depends(get_conn)):
        return {"rules": alerts.get_rules(conn, user["id"])}

    @app.put("/api/alerts/rules")
    def rules_put(body: RulesBody, user=Depends(require_pro), conn=Depends(get_conn)):
        try:
            rules = alerts.validate_rules(body.rules)
        except ValueError as exc:
            raise HTTPException(422, str(exc))
        alerts.save_rules(conn, user["id"], rules, comics_now())
        return {"rules": alerts.get_rules(conn, user["id"])}

    @app.get("/api/alerts")
    def alerts_list(user=Depends(require_pro), conn=Depends(get_conn)):
        return alerts.list_events(conn, user["id"])

    @app.post("/api/alerts/read")
    def alerts_read(body: ReadBody, user=Depends(require_pro), conn=Depends(get_conn)):
        alerts.mark_read(conn, user["id"], body.ids)
        return alerts.list_events(conn, user["id"])

    # ---- pipeline (admin token) -------------------------------------------------------------------------------

    @app.put("/api/admin/datasets/{name}", dependencies=[Depends(require_admin)])
    async def admin_put(name: str, request: Request):
        if name not in NAMES:
            raise HTTPException(404, "Unknown dataset")
        try:
            store.write(name, await request.body())
        except (ValueError, UnicodeDecodeError) as exc:
            raise HTTPException(422, f"Invalid dataset: {exc}")
        return {"ok": True, "name": name}

    @app.get("/api/admin/datasets/{name}", dependencies=[Depends(require_admin)])
    def admin_get(name: str):
        if name not in NAMES:
            raise HTTPException(404, "Unknown dataset")
        raw = store.read_bytes(name)
        if raw is None:
            raise HTTPException(404, "Not uploaded yet")
        return Response(raw, media_type="application/json")

    @app.post("/api/admin/alerts/run", dependencies=[Depends(require_admin)])
    def admin_run_alerts(conn=Depends(get_conn)):
        """Evaluates every Pro user's alert rules against the current dataset and sends the e-mail digests."""
        return alerts.evaluate_all(conn, settings, mailer, comics_now())

    # ---- front end --------------------------------------------------------------------------------------------
    # Only index.html and assets/ are public; data/ (the paid datasets) is never served as a file.

    web_root: Path = settings.web_root

    @app.get("/", include_in_schema=False)
    def index():
        return FileResponse(web_root / "index.html", headers={"Cache-Control": "no-cache"})

    if (web_root / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=web_root / "assets"), name="assets")

    return app
