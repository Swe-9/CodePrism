"""Background jobs: Celery tasks for receipts, nightly reconciliation and report exports.

The broker is Redis. Tasks call into the notification, reconciliation and analytics
modules. Shows bound tasks, autoretry and explicit retry. Indexing fixture only.
"""

import sqlite3
from datetime import date, timedelta
from pathlib import Path

import httpx
import psycopg
from celery import Celery

from analytics import ReportStore
from notifications import EmailSender, NotificationError
from reconciliation import reconcile_day

celery_app = Celery("shop", broker="redis://localhost:6379/1", backend="redis://localhost:6379/2")
REPORT_DB = Path("/var/lib/shop/reports.sqlite3")


def mail_sender() -> EmailSender:
    """Build the SMTP sender from environment-provided credentials."""
    return EmailSender("smtp.example.com", 587, "receipts", "secret-from-env", "receipts@example.com")


@celery_app.task(bind=True, autoretry_for=(NotificationError,), retry_backoff=True, max_retries=5)
def send_receipt_task(self, order: dict) -> str:
    """Email a receipt; Celery retries with exponential backoff if delivery fails."""
    if not order.get("email"):
        raise ValueError("Order has no email address")
    sender = mail_sender()
    return sender.send(order["email"], f"Receipt for order {order['id']}", f"Total: {order['amount'] / 100:.2f}")


@celery_app.task(bind=True, max_retries=3)
def reconcile_payments_task(self, day: str | None = None) -> dict:
    """Reconcile yesterday's ledger against gateway settlements; retry on database errors."""
    target = date.fromisoformat(day) if day else date.today() - timedelta(days=1)
    try:
        with psycopg.connect("dbname=shop") as conn, httpx.Client(base_url="https://pay.example.com") as gateway:
            return reconcile_day(conn, gateway, target)
    except psycopg.OperationalError as exc:
        raise self.retry(exc=exc, countdown=300) from exc


@celery_app.task(bind=True, max_retries=2)
def export_revenue_task(self, start: str, end: str) -> list:
    """Read stored daily revenue for a date range from the SQLite reporting store."""
    store = ReportStore(REPORT_DB)
    try:
        return store.between(date.fromisoformat(start), date.fromisoformat(end))
    except sqlite3.OperationalError as exc:
        raise self.retry(exc=exc, countdown=60) from exc
    finally:
        store.close()


def configure_schedule() -> dict:
    """Register nightly beat jobs; returns the schedule for inspection."""
    celery_app.conf.beat_schedule = {
        "reconcile-nightly": {"task": "workers.tasks.reconcile_payments_task", "schedule": 86400},
    }
    return celery_app.conf.beat_schedule
