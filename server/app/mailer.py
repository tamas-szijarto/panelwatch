"""Outgoing e-mail: SMTP in production, console/outbox in development and tests."""

from __future__ import annotations

import logging
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from typing import Optional

from .config import Settings

log = logging.getLogger("panelwatch.mail")


@dataclass
class Mail:
    to: str
    subject: str
    text: str
    html: Optional[str] = None


class ConsoleMailer:
    """Keeps mails in `outbox` (tests) and logs them (development)."""

    def __init__(self) -> None:
        self.outbox: list[Mail] = []

    def send(self, mail: Mail) -> None:
        self.outbox.append(mail)
        log.warning("MAIL to=%s subject=%s\n%s", mail.to, mail.subject, mail.text)


class SmtpMailer:
    def __init__(self, settings: Settings) -> None:
        self.s = settings

    def send(self, mail: Mail) -> None:
        msg = EmailMessage()
        msg["From"] = self.s.mail_from
        msg["To"] = mail.to
        msg["Subject"] = mail.subject
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.s.base_url.split("//")[-1].split("/")[0].split(":")[0] or None)
        msg.set_content(mail.text)
        if mail.html:
            msg.add_alternative(mail.html, subtype="html")
        ctx = ssl.create_default_context()
        if self.s.smtp_port == 465:
            with smtplib.SMTP_SSL(self.s.smtp_host, self.s.smtp_port, context=ctx, timeout=20) as smtp:
                self._login_and_send(smtp, msg)
        else:
            with smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=20) as smtp:
                smtp.starttls(context=ctx)
                self._login_and_send(smtp, msg)

    def _login_and_send(self, smtp: smtplib.SMTP, msg: EmailMessage) -> None:
        if self.s.smtp_user:
            smtp.login(self.s.smtp_user, self.s.smtp_password)
        smtp.send_message(msg)


def make_mailer(settings: Settings):
    return SmtpMailer(settings) if settings.mail_backend == "smtp" else ConsoleMailer()
