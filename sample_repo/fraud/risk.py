"""Fraud screening: rule-based risk signals, a Redis velocity counter and manual review.

High scores create a row in the PostgreSQL fraud_reviews table. A Redis outage fails
open (no velocity signal) so legitimate checkout keeps working. Indexing fixture only.
"""

import logging
from dataclasses import dataclass

from asyncpg import Connection
from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

REVIEW_THRESHOLD = 60
REJECT_THRESHOLD = 90
VELOCITY_LIMIT = 5
VELOCITY_WINDOW_SECONDS = 600
DISPOSABLE_DOMAINS = {"mailinator.com", "tempmail.dev", "10minutemail.com"}
HIGH_VALUE_CENTS = 50_000


@dataclass(frozen=True)
class RiskSignal:
    name: str
    weight: int
    reason: str


def rule_signals(order: dict) -> list[RiskSignal]:
    """Evaluate static rules: high value, disposable email, billing/shipping country mismatch."""
    signals = []
    if order.get("amount", 0) >= HIGH_VALUE_CENTS:
        signals.append(RiskSignal("high_value", 25, "Order value above 500.00"))
    domain = order.get("email", "").rsplit("@", 1)[-1].lower()
    if domain in DISPOSABLE_DOMAINS:
        signals.append(RiskSignal("disposable_email", 35, f"Disposable email domain {domain}"))
    if order.get("billing_country") and order.get("billing_country") != order.get("shipping_country"):
        signals.append(RiskSignal("country_mismatch", 20, "Billing and shipping countries differ"))
    return signals


def score(signals: list[RiskSignal]) -> int:
    """Combine signal weights into a 0-100 score."""
    return min(100, sum(signal.weight for signal in signals))


async def velocity_signal(cache: Redis, card_fingerprint: str) -> RiskSignal | None:
    """Count attempts per card in a 10-minute Redis window; fail open if Redis is down."""
    key = f"velocity:{card_fingerprint}"
    try:
        async with cache.pipeline(transaction=True) as pipe:
            attempts, _ = await pipe.incr(key).expire(key, VELOCITY_WINDOW_SECONDS).execute()
    except RedisError as exc:
        logger.warning("Velocity check skipped, Redis unavailable: %s", exc)
        return None
    if attempts > VELOCITY_LIMIT:
        return RiskSignal("card_velocity", 40, f"{attempts} attempts in {VELOCITY_WINDOW_SECONDS // 60} minutes")
    return None


async def assess_order(order: dict, db: Connection, cache: Redis) -> dict:
    """Score an order and decide approve / review / reject; reviews are stored in PostgreSQL."""
    signals = rule_signals(order)
    if order.get("card_fingerprint"):
        velocity = await velocity_signal(cache, order["card_fingerprint"])
        if velocity:
            signals.append(velocity)
    total = score(signals)
    decision = "reject" if total >= REJECT_THRESHOLD else "review" if total >= REVIEW_THRESHOLD else "approve"
    if decision != "approve":
        await db.execute(
            "INSERT INTO fraud_reviews (user_id, score, decision, reasons) VALUES ($1, $2, $3, $4)",
            order["user_id"], total, decision, [signal.reason for signal in signals],
        )
    return {"score": total, "decision": decision, "signals": [signal.name for signal in signals]}


async def resolve_review(review_id: int, reviewer: str, approve: bool, db: Connection) -> dict:
    """Record a reviewer's decision once; a resolved review cannot be changed."""
    async with db.transaction():
        review = await db.fetchrow("SELECT * FROM fraud_reviews WHERE id = $1 FOR UPDATE", review_id)
        if review is None:
            raise HTTPException(status_code=404, detail="Review not found")
        if review["resolved_at"] is not None:
            raise HTTPException(status_code=409, detail="Review already resolved")
        await db.execute(
            "UPDATE fraud_reviews SET resolved_at = now(), resolved_by = $1, approved = $2 WHERE id = $3",
            reviewer, approve, review_id,
        )
    return {"id": review_id, "approved": approve}
