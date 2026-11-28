"""Order orchestration service: PostgreSQL, inventory API and payment API.

This fixture demonstrates a small saga/compensating-action flow. A production
system needs a durable outbox/retry worker to finish failed compensation.
"""

from uuid import uuid4

from asyncpg import Connection
from fastapi import HTTPException
from httpx import AsyncClient, RequestError

INVENTORY_RESERVATIONS_PATH = "/reservations"
PAYMENT_CHARGES_PATH = "/charges"


async def create_order(
    user_id: str, sku: str, quantity: int, db: Connection,
    inventory_api: AsyncClient, payments_api: AsyncClient,
) -> dict:
    """Reserve inventory, calculate a server-side price and charge a new order.

    Failed payment marks the order failed and attempts to release reserved stock.
    Client-supplied prices are never trusted.
    """
    if quantity <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be positive")
    product = await db.fetchrow("SELECT unit_price_cents, currency FROM products WHERE sku = $1", sku)
    if product is None:
        raise HTTPException(status_code=404, detail="Unknown product")
    order_id = str(uuid4())
    reservation = await inventory_api.post(
        INVENTORY_RESERVATIONS_PATH,
        json={"sku": sku, "quantity": quantity, "reservation_id": order_id}, timeout=5,
    )
    if reservation.status_code == 409:
        raise HTTPException(status_code=409, detail="Insufficient stock")
    if reservation.status_code >= 400:
        raise HTTPException(status_code=502, detail="Inventory service failed")
    amount = product["unit_price_cents"] * quantity
    await db.execute(
        "INSERT INTO orders (id, user_id, sku, quantity, amount, status) VALUES ($1,$2,$3,$4,$5,'pending')",
        order_id, user_id, sku, quantity, amount,
    )
    try:
        payment = await payments_api.post(
            PAYMENT_CHARGES_PATH,
            json={"order_id": order_id, "amount": amount, "currency": product["currency"]},
            headers={"Idempotency-Key": order_id}, timeout=15,
        )
        if payment.status_code >= 400:
            raise HTTPException(status_code=402, detail="Order payment failed")
    except (RequestError, HTTPException):
        await db.execute("UPDATE orders SET status = 'failed' WHERE id = $1", order_id)
        try:
            release = await inventory_api.delete(f"/reservations/{order_id}", timeout=5)
            release.raise_for_status()
        except RequestError:
            # Durable compensation retry is deliberately not implemented in this fixture.
            await db.execute("UPDATE orders SET compensation_needed = TRUE WHERE id = $1", order_id)
        raise
    await db.execute("UPDATE orders SET status = 'confirmed' WHERE id = $1", order_id)
    return {"id": order_id, "status": "confirmed", "amount": amount, "currency": product["currency"]}


async def get_order(order_id: str, user_id: str, db: Connection) -> dict:
    """Read an order from PostgreSQL, enforcing ownership before returning it."""
    order = await db.fetchrow("SELECT * FROM orders WHERE id = $1", order_id)
    if order is None:
        raise HTTPException(status_code=404, detail="Order not found")
    if str(order["user_id"]) != user_id:
        raise HTTPException(status_code=403, detail="Order belongs to another user")
    return dict(order)


async def cancel_order(order_id: str, user_id: str, db: Connection, inventory_api: AsyncClient) -> dict:
    """Cancel only an owned pending order and ask inventory to release its stock."""
    async with db.transaction():
        order = await db.fetchrow("SELECT * FROM orders WHERE id = $1 FOR UPDATE", order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="Order not found")
        if str(order["user_id"]) != user_id:
            raise HTTPException(status_code=403, detail="Not the order owner")
        if order["status"] == "cancelled":
            return {"id": order_id, "status": "cancelled"}
        if order["status"] != "pending":
            raise HTTPException(status_code=409, detail="Only pending orders can be cancelled")
        response = await inventory_api.delete(f"/reservations/{order_id}", timeout=5)
        if response.status_code >= 400:
            raise HTTPException(status_code=502, detail="Stock release failed")
        await db.execute("UPDATE orders SET status = 'cancelled' WHERE id = $1", order_id)
    return {"id": order_id, "status": "cancelled"}
