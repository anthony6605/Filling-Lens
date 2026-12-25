"""Send alert emails by SMTP, or print them to the log when SMTP_HOST is not set."""

from __future__ import annotations

import logging
import smtplib
import ssl
from email.message import EmailMessage
from typing import Protocol

from filinglens.alerts.emails import Email
from filinglens.config import Settings, get_settings

log = logging.getLogger(__name__)


class Sender(Protocol):
    channel: str  # 'smtp' or 'log'
    recipients: list[str]

    def send(self, email: Email) -> None: ...


def _recipients(raw: str) -> list[str]:
    return [r.strip() for r in raw.replace(";", ",").split(",") if r.strip()]


class LogSender:
    """Prints each email (stdout ends up in the CLI output and the Airflow task log)."""

    channel = "log"

    def __init__(self, recipients: list[str] | None = None):
        self.recipients = recipients or ["(log)"]

    def send(self, email: Email) -> None:
        bar = "=" * 72
        print(
            f"{bar}\nALERT EMAIL (SMTP_HOST not set, printed instead of sent)\n"
            f"To: {', '.join(self.recipients)}\nSubject: {email.subject}\n\n{email.body}\n{bar}",
            flush=True,
        )


class SmtpSender:
    """SMTP with STARTTLS (port 587) or implicit TLS (port 465)."""

    channel = "smtp"

    def __init__(self, settings: Settings, timeout: float = 30):
        self.settings = settings
        self.timeout = timeout
        self.recipients = _recipients(settings.alert_email_to)
        if not self.recipients:
            raise ValueError("SMTP_HOST is set but ALERT_EMAIL_TO is empty")
        self.sender = settings.alert_email_from or settings.smtp_user
        if not self.sender:
            raise ValueError("SMTP_HOST is set but ALERT_EMAIL_FROM (or SMTP_USER) is empty")

    def send(self, email: Email) -> None:
        s = self.settings
        msg = EmailMessage()
        msg["From"] = self.sender
        msg["To"] = ", ".join(self.recipients)
        msg["Subject"] = email.subject
        msg.set_content(email.body)
        context = ssl.create_default_context()
        if s.smtp_port == 465:
            server: smtplib.SMTP = smtplib.SMTP_SSL(
                s.smtp_host, s.smtp_port, timeout=self.timeout, context=context
            )
        else:
            server = smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=self.timeout)
        with server:
            if s.smtp_port != 465:
                server.starttls(context=context)
            if s.smtp_user:
                server.login(s.smtp_user, s.smtp_password.get_secret_value())
            server.send_message(msg)
        log.info("alert sent to %d recipient(s): %s", len(self.recipients), email.subject)


def get_sender(settings: Settings | None = None) -> Sender:
    settings = settings or get_settings()
    if settings.smtp_host.strip():
        return SmtpSender(settings)
    return LogSender(_recipients(settings.alert_email_to))
