"""Inbound webhooks: HMAC signature checks, replay protection and event dispatch.

A FastAPI route plus a small registry pattern. Uses PostgreSQL to deduplicate events.
Indexing fixture only; the signing scheme mirrors common payment-provider webhooks.
"""

import hashlib
import hmac
import json
import time
from collections.abc import Awaitable, Callable

from asyncpg import Connection, UniqueViolationError
from fastapi import APIRouter, HTTPException, Request

router = APIRouter()
SIGNATURE_TOLERANCE_SECONDS = 300
Handler = Callable[[dict, Connection], Awaitable[None]]
HANDLERS: dict[str, Handler] = {}


def on_event(event_type: str):
    """Register an async handler for one webhook event type."""

    def register(handler: Handler) -> Handler:
        if event_type in HANDLERS:
            raise RuntimeError(f"Duplicate webhook handler for {event_type}")
        HANDLERS[event_type] = handler
        return handler

    return register


def verify_signature(payload: bytes, header: str, secret: str, now: float | None = None) -> None:
    """Validate a `t=<unix>,v1=<hex>` signature header; rejects stale or forged requests."""
    try:
        parts = dict(item.split("=", 1) for item in header.split(","))
        timestamp = int(parts["t"])
        received = parts["v1"]
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Malformed signature header") from exc
    if abs((now or time.time()) - timestamp) > SIGNATURE_TOLERANCE_SECONDS:
        raise HTTPException(status_code=400, detail="Signature timestamp outside tolerance")
    expected = hmac.new(secret.encode(), f"{timestamp}.".encode() + payload, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")


@router.post("/webhooks/payments")
async def receive_payment_webhook(request: Request) -> dict:
    """Verify, deduplicate and dispatch a payment-provider webhook.

    Unknown event types are acknowledged (200) so the provider stops retrying.
    """
    payload = await request.body()
    verify_signature(payload, request.headers.get("Webhook-Signature", ""), request.app.state.webhook_secret)
    event = json.loads(payload)
    db: Connection = request.app.state.db
    try:
        await db.execute("INSERT INTO processed_webhooks (event_id) VALUES ($1)", event["id"])
    except UniqueViolationError:
        return {"status": "duplicate"}
    handler = HANDLERS.get(event.get("type", ""))
    if handler is None:
        return {"status": "ignored"}
    try:
        await handler(event["data"], db)
    except Exception:
        # Let the provider retry: forget the event id so the retry is not treated as a duplicate.
        await db.execute("DELETE FROM processed_webhooks WHERE event_id = $1", event["id"])
        raise
    return {"status": "processed"}


@on_event("charge.refunded")
async def handle_refund(data: dict, db: Connection) -> None:
    """Mark the matching payment refunded and reopen the order for customer service."""
    async with db.transaction():
        payment = await db.fetchrow("SELECT order_id FROM payments WHERE provider_charge_id = $1", data["charge_id"])
        if payment is None:
            raise HTTPException(status_code=404, detail="Unknown charge")
        await db.execute("UPDATE payments SET status = 'refunded' WHERE provider_charge_id = $1", data["charge_id"])
        await db.execute("UPDATE orders SET status = 'refunded' WHERE id = $1", payment["order_id"])
