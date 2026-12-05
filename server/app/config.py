"""Runtime configuration, read from environment variables (see server/.env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

REPO_ROOT = Path(__file__).resolve().parents[2]


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    base_url: str = "http://localhost:8000"          # public URL of the site (used in e-mail links, Origin check)
    data_dir: Path = field(default_factory=lambda: REPO_ROOT / "server" / "var")
    web_root: Path = field(default_factory=lambda: REPO_ROOT)  # where index.html and assets/ live
    admin_token: str = ""                            # shared secret for the pipeline upload endpoints
    secure_cookies: bool = False                     # True behind HTTPS (production)
    session_days: int = 30
    login_token_minutes: int = 15
    login_requests_per_hour: int = 5

    # Mail: "console" prints the mail (development), "smtp" sends it.
    mail_backend: str = "console"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = "PanelWatch <noreply@localhost>"

    # Stripe (Billing). Prices are created in the Stripe dashboard, see server/README.md.
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""
    stripe_price_basic: str = ""
    stripe_price_pro: str = ""
    stripe_api_base: str = "https://api.stripe.com"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "panelwatch.sqlite3"

    @property
    def dataset_dir(self) -> Path:
        return self.data_dir / "datasets"

    @classmethod
    def from_env(cls) -> "Settings":
        e = os.environ.get
        base = (e("PW_BASE_URL") or cls.base_url).rstrip("/")
        s = cls(
            base_url=base,
            admin_token=e("PW_ADMIN_TOKEN", ""),
            secure_cookies=_bool("PW_SECURE_COOKIES", base.startswith("https://")),
            mail_backend=e("PW_MAIL_BACKEND", "console"),
            smtp_host=e("SMTP_HOST", ""),
            smtp_port=int(e("SMTP_PORT", "587")),
            smtp_user=e("SMTP_USER", ""),
            smtp_password=e("SMTP_PASSWORD", ""),
            mail_from=e("PW_MAIL_FROM", cls.mail_from),
            stripe_secret_key=e("STRIPE_SECRET_KEY", ""),
            stripe_webhook_secret=e("STRIPE_WEBHOOK_SECRET", ""),
            stripe_price_basic=e("STRIPE_PRICE_BASIC", ""),
            stripe_price_pro=e("STRIPE_PRICE_PRO", ""),
        )
        if e("PW_DATA_DIR"):
            s.data_dir = Path(e("PW_DATA_DIR"))  # type: ignore[arg-type]
        if e("PW_WEB_ROOT"):
            s.web_root = Path(e("PW_WEB_ROOT"))  # type: ignore[arg-type]
        return s

    def validate_for_production(self) -> list[str]:
        """Human-readable list of missing settings; the app only warns, so local development stays easy."""
        problems = []
        if not self.admin_token or len(self.admin_token) < 24:
            problems.append("PW_ADMIN_TOKEN must be set (>= 24 chars): the pipeline upload endpoints are disabled without it")
        if not self.base_url.startswith("https://"):
            problems.append("PW_BASE_URL is not https: session cookies and Stripe redirects need HTTPS in production")
        for name in ("stripe_secret_key", "stripe_webhook_secret", "stripe_price_basic", "stripe_price_pro"):
            if not getattr(self, name):
                problems.append(f"{name.upper()} is not set: checkout/webhooks will not work")
        if self.mail_backend == "smtp" and not self.smtp_host:
            problems.append("SMTP_HOST is not set")
        if self.mail_backend == "console":
            problems.append("PW_MAIL_BACKEND=console: e-mails are only printed, not sent")
        return problems
