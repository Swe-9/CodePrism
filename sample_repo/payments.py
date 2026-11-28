"""Payment service: PostgreSQL ledger and an HTTP payment gateway.

Amounts are integer minor units (for example cents). The gateway client carries
its base URL and API credentials; real reconciliation and webhook handling are
outside this illustrative ingestion fixture.
"""

from asyncpg import Connection
from fastapi import HTTPException
from httpx import AsyncClient, RequestError, TimeoutException

SUPPORTED_CURRENCIES = {"usd", "eur", "gbp"}
GATEWAY_CHARGE_PATH = "/v1/payment_intents"


async def charge_order(
    order_id: str, amount: int, currency: str, idempotency_key: str,
    db: Connection, gateway: AsyncClient,
) -> dict:
    """Charge an order through the gateway and persist its payment in PostgreSQL.

    A gateway idempotency key and a unique ledger key make retries reusable.
    Currency and positive minor-unit amounts are validated before any network call.
    """
    if amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    if currency not in SUPPORTED_CURRENCIES:
        raise HTTPException(status_code=400, detail="Unsupported currency")
    if not idempotency_key:
        raise HTTPException(status_code=400, detail="Idempotency key required")
    existing = await db.fetchrow("SELECT * FROM payments WHERE idempotency_key = $1", idempotency_key)
    if existing:
        if existing["order_id"] != order_id or existing["amount"] != amount or existing["currency"] != currency:
            raise HTTPException(status_code=409, detail="Idempotency key reused with different request")
        return dict(existing)
    try:
        response = await gateway.post(
            GATEWAY_CHARGE_PATH,
            json={"amount": amount, "currency": currency, "metadata": {"order_id": order_id}},
            headers={"Idempotency-Key": idempotency_key}, timeout=10,
        )
    except TimeoutException as exc:
        raise HTTPException(status_code=504, detail="Gateway timed out; retry with the same key") from exc
    except RequestError as exc:
        raise HTTPException(status_code=502, detail="Gateway connection failed") from exc
    if response.status_code == 402:
        raise HTTPException(status_code=402, detail="Payment declined")
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Gateway rejected payment")
    payment = response.json()
    record = await db.fetchrow(
        """INSERT INTO payments (order_id, amount, currency, gateway_id, idempotency_key, status)
           VALUES ($1, $2, $3, $4, $5, 'charged')
           ON CONFLICT (idempotency_key) DO UPDATE SET idempotency_key = EXCLUDED.idempotency_key
           RETURNING *""",
        order_id, amount, currency, payment["id"], idempotency_key,
    )
    return dict(record)


async def refund_payment(payment_id: str, amount: int, db: Connection, gateway: AsyncClient) -> dict:
    """Refund a positive amount that does not exceed the recorded charge."""
    payment = await db.fetchrow("SELECT * FROM payments WHERE id = $1", payment_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    if amount <= 0 or amount > payment["amount"]:
        raise HTTPException(status_code=400, detail="Refund amount outside charge bounds")
    if payment["status"] == "refunded":
        raise HTTPException(status_code=409, detail="Payment already refunded")
    try:
        response = await gateway.post(
            "/v1/refunds", json={"payment_intent": payment["gateway_id"], "amount": amount},
            headers={"Idempotency-Key": f"refund:{payment_id}:{amount}"}, timeout=10,
        )
    except TimeoutException as exc:
        raise HTTPException(status_code=504, detail="Refund gateway timeout") from exc
    if response.status_code >= 400:
        raise HTTPException(status_code=502, detail="Gateway rejected refund")
    await db.execute("UPDATE payments SET status = 'refunded' WHERE id = $1", payment_id)
    return {"payment_id": payment_id, "refund_id": response.json()["id"], "amount": amount}


async def get_payment_status(payment_id: str, db: Connection, gateway: AsyncClient) -> dict:
    """Look up a ledger payment and retrieve its current gateway status."""
    payment = await db.fetchrow("SELECT gateway_id FROM payments WHERE id = $1", payment_id)
    if payment is None:
        raise HTTPException(status_code=404, detail="Payment not found")
    response = await gateway.get(f"/v1/payment_intents/{payment['gateway_id']}", timeout=5)
    if response.status_code >= 400:
        raise HTTPException(status_code=503, detail="Gateway status unavailable")
    return {"payment_id": payment_id, "status": response.json()["status"]}
