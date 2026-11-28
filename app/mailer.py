"""Outgoing email (password-reset links).

Nothing to install: the backend is picked from settings when the app starts.

- ``SMTP_HOST`` set → SMTP. Works with any provider that offers SMTP: Amazon SES, SendGrid, Mailgun, Postmark,
  Brevo, Zoho, Google Workspace / Gmail (app password), Microsoft 365 and so on.
- ``RESEND_API_KEY`` set → Resend's HTTPS API.
- ``EMAIL_PROVIDER=console`` → no email is sent; the message (including the link) is written to the server log.
  For local testing only.
- Nothing set → email is off, and the "Forgot password?" link stays hidden on the sign-in page.

Send a test message with ``.venv/bin/python -m app.mailer you@example.com``.
"""

from __future__ import annotations

import html
import logging
import smtplib
import ssl
import sys
from dataclasses import dataclass
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr

import certifi
import httpx

from app.settings import Settings

log = logging.getLogger("codeprism.mail")


class MailError(RuntimeError):
    pass


@dataclass
class Message:
    to: str
    subject: str
    text: str
    html: str


class ConsoleMailer:
    name = "console"

    def __init__(self, sender: str):
        self.sender = sender

    def send(self, message: Message) -> None:
        log.warning("EMAIL_PROVIDER=console, so nothing was sent. To: %s | Subject: %s\n%s",
                    message.to, message.subject, message.text)


class SMTPMailer:
    name = "smtp"

    def __init__(self, settings: Settings, sender: str):
        self.settings = settings
        self.sender = sender

    def send(self, message: Message) -> None:
        cfg = self.settings
        mail = EmailMessage()
        mail["From"] = self.sender
        mail["To"] = message.to
        mail["Subject"] = message.subject
        mail["Message-ID"] = make_msgid(domain=parseaddr(self.sender)[1].rpartition("@")[2] or None)
        mail.set_content(message.text)
        mail.add_alternative(message.html, subtype="html")
        context = ssl.create_default_context(cafile=certifi.where())
        try:
            if cfg.smtp_security == "ssl":
                server = smtplib.SMTP_SSL(cfg.smtp_host, cfg.smtp_port, timeout=20, context=context)
            else:
                server = smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=20)
            with server:
                if cfg.smtp_security == "starttls":
                    server.starttls(context=context)
                if cfg.smtp_username:
                    server.login(cfg.smtp_username, cfg.smtp_password.get_secret_value())
                server.send_message(mail)
        except (OSError, smtplib.SMTPException) as exc:
            raise MailError(f"SMTP delivery failed: {exc.__class__.__name__}") from exc


class ResendMailer:
    name = "resend"
    url = "https://api.resend.com/emails"

    def __init__(self, settings: Settings, sender: str, client: httpx.Client | None = None):
        self.key = settings.resend_api_key.get_secret_value().strip()
        self.sender = sender
        self.client = client

    def send(self, message: Message) -> None:
        payload = {"from": self.sender, "to": [message.to], "subject": message.subject,
                   "text": message.text, "html": message.html}
        client = self.client or httpx.Client(timeout=20)
        try:
            response = client.post(self.url, json=payload, headers={"Authorization": f"Bearer {self.key}"})
        except httpx.HTTPError as exc:
            raise MailError(f"Resend request failed: {exc.__class__.__name__}") from exc
        finally:
            if self.client is None:
                client.close()
        if response.status_code >= 300:
            raise MailError(f"Resend rejected the message (HTTP {response.status_code}).")


def build_mailer(settings: Settings):
    """The configured mailer, or None when email is off."""
    backend = settings.email_backend
    if backend is None:
        return None
    sender = settings.mail_sender
    if backend == "console":
        return ConsoleMailer(sender)
    if backend == "smtp":
        return SMTPMailer(settings, sender)
    return ResendMailer(settings, sender)


def password_reset_message(to: str, name: str, link: str, minutes: int) -> Message:
    text = (
        f"Hi {name},\n\n"
        f"Someone asked to reset the password for your CodePrism account ({to}).\n"
        f"Choose a new password here. The link works once and expires in {minutes} minutes:\n\n"
        f"{link}\n\n"
        "If you didn't ask for this, you can ignore this email. Your password won't change.\n\n"
        "CodePrism\n"
    )
    safe_name, safe_to, safe_link = html.escape(name), html.escape(to), html.escape(link, quote=True)
    body = f"""<!doctype html><html><body style="margin:0;background:#f6f6fb;font-family:Inter,Segoe UI,Arial,sans-serif;color:#0f0f1f">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="padding:32px 12px"><tr><td align="center">
<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:480px;background:#ffffff;border:1px solid #e3e2ef;border-radius:14px;padding:32px">
<tr><td style="font-size:20px;font-weight:700;letter-spacing:-.02em">Code<span style="color:#5b45f0">Prism</span></td></tr>
<tr><td style="padding-top:20px;font-size:16px;line-height:1.55">Hi {safe_name},<br><br>
Someone asked to reset the password for your CodePrism account (<strong>{safe_to}</strong>). The link works once and expires in {minutes} minutes.</td></tr>
<tr><td style="padding:24px 0"><a href="{safe_link}" style="display:inline-block;padding:12px 22px;border-radius:9px;background:#5b45f0;color:#ffffff;text-decoration:none;font-weight:600">Choose a new password</a></td></tr>
<tr><td style="font-size:13px;line-height:1.5;color:#63657f">If the button doesn't work, paste this link into your browser:<br><span style="word-break:break-all">{safe_link}</span><br><br>
If you didn't ask for this, you can ignore this email. Your password won't change.</td></tr>
</table></td></tr></table></body></html>"""
    return Message(to=to, subject="Reset your CodePrism password", text=text, html=body)


def send_quietly(mailer, message: Message) -> None:
    """Background-task wrapper: delivery problems go to the server log, never to the visitor."""
    try:
        mailer.send(message)
    except Exception as exc:  # noqa: BLE001 - logged for the operator; the visitor always sees the same reply
        log.error("Could not send %r to %s: %s", message.subject, message.to, exc)


def main(argv: list[str]) -> int:
    if len(argv) != 1 or "@" not in argv[0]:
        print("Usage: python -m app.mailer you@example.com")
        return 2
    settings = Settings()
    mailer = build_mailer(settings)
    if mailer is None:
        print("Email is not configured. Set SMTP_HOST (plus SMTP_USERNAME/SMTP_PASSWORD) or RESEND_API_KEY, "
              "and EMAIL_FROM, in .env.")
        return 1
    message = password_reset_message(argv[0], "there", "https://example.com/?reset=TEST-LINK-DOES-NOT-WORK",
                                     settings.password_reset_minutes)
    message.subject = "CodePrism test email"
    mailer.send(message)
    print(f"Sent a test email to {argv[0]} through {mailer.name} as {formataddr(parseaddr(mailer.sender))}.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
