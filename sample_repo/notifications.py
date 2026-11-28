"""Notification service: SMTP email, an HTTP SMS gateway and retry with backoff.

Synchronous code with a small class hierarchy, a decorator and a nested helper.
Indexing fixture only; nothing here is imported or executed by the ingestion agent.
"""

import functools
import logging
import smtplib
import time
from email.message import EmailMessage

import requests

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
BASE_DELAY_SECONDS = 0.5
SMS_GATEWAY_URL = "https://sms.example.com/v1/messages"


class NotificationError(RuntimeError):
    """Raised when a message could not be delivered after all retries."""


def retry_with_backoff(attempts: int = MAX_ATTEMPTS, base_delay: float = BASE_DELAY_SECONDS):
    """Decorator: retry transient failures with exponential backoff, then give up."""

    def decorate(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(1, attempts + 1):
                try:
                    return func(*args, **kwargs)
                except (ConnectionError, TimeoutError, smtplib.SMTPServerDisconnected) as exc:
                    if attempt == attempts:
                        raise NotificationError(f"{func.__name__} failed after {attempts} attempts") from exc
                    delay = base_delay * 2 ** (attempt - 1)
                    logger.warning("Attempt %s/%s failed (%s); retrying in %.1fs", attempt, attempts, exc, delay)
                    time.sleep(delay)
            return None

        return wrapper

    return decorate


class EmailSender:
    """Sends plain-text email through an authenticated SMTP relay using STARTTLS."""

    def __init__(self, host: str, port: int, username: str, password: str, sender: str):
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.sender = sender

    @retry_with_backoff()
    def send(self, to: str, subject: str, body: str) -> str:
        """Build and send one email; returns the generated Message-ID."""
        if "@" not in to:
            raise ValueError(f"Invalid email address: {to!r}")
        message = EmailMessage()
        message["From"] = self.sender
        message["To"] = to
        message["Subject"] = subject[:200]
        message.set_content(body)
        with smtplib.SMTP(self.host, self.port, timeout=10) as smtp:
            smtp.starttls()
            smtp.login(self.username, self.password)
            smtp.send_message(message)
        return message.get("Message-ID", "")


class SmsSender:
    """Sends SMS messages through a REST gateway authenticated with a bearer token."""

    def __init__(self, api_token: str, session: requests.Session | None = None):
        self.api_token = api_token
        self.session = session or requests.Session()

    @retry_with_backoff(attempts=2)
    def send(self, phone: str, text: str) -> dict:
        """POST one SMS; rejects non-E.164 numbers and maps gateway errors."""
        if not phone.startswith("+") or not phone[1:].isdigit():
            raise ValueError("Phone number must be in E.164 format, e.g. +15551234567")
        try:
            response = self.session.post(
                SMS_GATEWAY_URL,
                json={"to": phone, "text": text[:480]},
                headers={"Authorization": f"Bearer {self.api_token}"},
                timeout=8,
            )
        except requests.Timeout as exc:
            raise TimeoutError("SMS gateway timed out") from exc
        if response.status_code == 429:
            raise ConnectionError("SMS gateway rate limited the request")
        if response.status_code >= 400:
            raise NotificationError(f"SMS gateway rejected message: HTTP {response.status_code}")
        return response.json()


def notify_order_shipped(order: dict, email: EmailSender, sms: SmsSender | None = None) -> list[str]:
    """Tell a customer their order shipped by email, and by SMS when a phone is on file.

    SMS failure is logged but never blocks the email confirmation.
    """

    def tracking_line() -> str:
        carrier = order.get("carrier", "the carrier")
        return f"Track it with {carrier} using code {order['tracking_code']}."

    channels = []
    email.send(order["email"], f"Order {order['id']} has shipped", f"Good news!\n\n{tracking_line()}")
    channels.append("email")
    if sms and order.get("phone"):
        try:
            sms.send(order["phone"], f"Order {order['id']} shipped. {tracking_line()}")
            channels.append("sms")
        except (NotificationError, ValueError) as exc:
            logger.error("SMS for order %s not sent: %s", order["id"], exc)
    return channels
