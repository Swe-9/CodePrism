"""Subscriptions: plan changes with proration and renewals guarded by a Redis lock.

PostgreSQL holds subscriptions and the payments ledger; the payment gateway charges
renewals. Shows Decimal money, an Enum state machine with ``match`` and a distributed
lock. Indexing fixture only; prices are illustrative.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

from asyncpg import Connection
from fastapi import HTTPException
from httpx import AsyncClient, TimeoutException
from redis.asyncio import Redis

RENEWAL_LOCK_SECONDS = 120
BILLING_PERIOD_DAYS = 30
PLANS = {"starter": Decimal("9.00"), "team": Decimal("29.00"), "business": Decimal("99.00")}


class Status(Enum):
    TRIALING = "trialing"
    ACTIVE = "active"
    PAST_DUE = "past_due"
    CANCELLED = "cancelled"


@dataclass(frozen=True)
class Proration:
    credit: Decimal
    charge: Decimal

    @property
    def net(self) -> Decimal:
        """Amount to bill now (negative means the customer is owed credit)."""
        return (self.charge - self.credit).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def prorate(old_plan: str, new_plan: str, period_start: date, period_end: date, today: date) -> Proration:
    """Credit unused time on the old plan and charge the rest of the period on the new one."""
    if old_plan not in PLANS or new_plan not in PLANS:
        raise ValueError("Unknown plan")
    if not period_start <= today < period_end:
        raise ValueError("today is outside the current billing period")
    remaining = Decimal((period_end - today).days) / Decimal((period_end - period_start).days)
    return Proration(credit=PLANS[old_plan] * remaining, charge=PLANS[new_plan] * remaining)


def next_status(current: Status, event: str) -> Status:
    """Apply a billing event to the subscription state machine; invalid moves raise."""
    match (current, event):
        case (Status.TRIALING, "trial_ended") | (Status.PAST_DUE, "payment_succeeded"):
            return Status.ACTIVE
        case (Status.ACTIVE, "payment_failed"):
            return Status.PAST_DUE
        case (Status.ACTIVE | Status.PAST_DUE | Status.TRIALING, "cancel"):
            return Status.CANCELLED
        case _:
            raise ValueError(f"Event {event!r} is not allowed while {current.value}")


async def change_plan(subscription_id: str, new_plan: str, db: Connection, today: date | None = None) -> dict:
    """Switch plan mid-period and accumulate the prorated adjustment for the next invoice."""
    async with db.transaction():
        sub = await db.fetchrow("SELECT * FROM subscriptions WHERE id = $1 FOR UPDATE", subscription_id)
        if sub is None:
            raise HTTPException(status_code=404, detail="Subscription not found")
        if Status(sub["status"]) is not Status.ACTIVE:
            raise HTTPException(status_code=409, detail="Only active subscriptions can change plan")
        if sub["plan"] == new_plan:
            return {"id": subscription_id, "plan": new_plan, "adjustment": "0.00"}
        proration = prorate(sub["plan"], new_plan, sub["period_start"], sub["period_end"], today or date.today())
        await db.execute(
            "UPDATE subscriptions SET plan = $1, pending_adjustment = pending_adjustment + $2 WHERE id = $3",
            new_plan, proration.net, subscription_id,
        )
    return {"id": subscription_id, "plan": new_plan, "adjustment": str(proration.net)}


async def renew_subscription(subscription_id: str, db: Connection, cache: Redis, gateway: AsyncClient) -> dict:
    """Charge the next period exactly once, using a Redis lock so two workers never double-bill.

    A declined card moves the subscription to past_due. The lock is always released.
    """
    lock_key = f"lock:renewal:{subscription_id}"
    if not await cache.set(lock_key, "1", nx=True, ex=RENEWAL_LOCK_SECONDS):
        raise HTTPException(status_code=409, detail="Renewal already in progress")
    try:
        sub = await db.fetchrow("SELECT * FROM subscriptions WHERE id = $1", subscription_id)
        if sub is None:
            raise HTTPException(status_code=404, detail="Subscription not found")
        amount = PLANS[sub["plan"]] + sub["pending_adjustment"]
        idempotency_key = f"renewal:{subscription_id}:{sub['period_end'].isoformat()}"
        try:
            response = await gateway.post(
                "/v1/payment_intents",
                json={"amount": int(amount * 100), "currency": "usd", "customer": sub["customer_id"]},
                headers={"Idempotency-Key": idempotency_key}, timeout=15,
            )
        except TimeoutException as exc:
            raise HTTPException(status_code=504, detail="Gateway timed out during renewal; safe to retry") from exc
        if response.status_code == 402:
            await db.execute("UPDATE subscriptions SET status = 'past_due' WHERE id = $1", subscription_id)
            raise HTTPException(status_code=402, detail="Renewal payment declined")
        response.raise_for_status()
        new_end = sub["period_end"] + timedelta(days=BILLING_PERIOD_DAYS)
        async with db.transaction():
            await db.execute(
                "UPDATE subscriptions SET period_start = period_end, period_end = $1, pending_adjustment = 0 WHERE id = $2",
                new_end, subscription_id,
            )
            await db.execute(
                "INSERT INTO payments (order_id, amount, currency, gateway_id, idempotency_key, status) "
                "VALUES ($1, $2, 'usd', $3, $4, 'charged')",
                subscription_id, int(amount * 100), response.json()["id"], idempotency_key,
            )
    finally:
        await cache.delete(lock_key)
    return {"id": subscription_id, "renewed_until": new_end.isoformat(), "charged": str(amount)}
