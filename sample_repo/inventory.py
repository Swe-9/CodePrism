"""Inventory service: transactional PostgreSQL reservations and Redis read cache.

Cached availability is advisory; allocation always uses an atomic database update.
This module is an ingestion fixture, not a deployed service.
"""

from asyncpg import Connection
from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError

AVAILABILITY_CACHE_TTL = 5


async def reserve_stock(sku: str, quantity: int, reservation_id: str, db: Connection) -> dict:
    """Atomically reduce available stock and record an idempotent reservation."""
    if quantity <= 0:
        raise HTTPException(status_code=400, detail="Quantity must be positive")
    if not reservation_id:
        raise HTTPException(status_code=400, detail="Reservation identifier required")
    async with db.transaction():
        await db.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", reservation_id)
        existing = await db.fetchrow("SELECT * FROM reservations WHERE id = $1", reservation_id)
        if existing:
            if existing["sku"] != sku or existing["quantity"] != quantity:
                raise HTTPException(status_code=409, detail="Reservation key reused with different items")
            return dict(existing)
        stock = await db.fetchrow(
            "UPDATE stock SET available = available - $1 WHERE sku = $2 AND available >= $1 RETURNING available",
            quantity, sku,
        )
        if stock is None:
            exists = await db.fetchval("SELECT 1 FROM stock WHERE sku = $1", sku)
            if not exists:
                raise HTTPException(status_code=404, detail="Unknown SKU")
            raise HTTPException(status_code=409, detail="Insufficient stock")
        await db.execute(
            "INSERT INTO reservations (id, sku, quantity, status) VALUES ($1,$2,$3,'reserved')",
            reservation_id, sku, quantity,
        )
    return {"id": reservation_id, "sku": sku, "quantity": quantity, "status": "reserved"}


async def release_stock(reservation_id: str, db: Connection) -> dict:
    """Release a locked reservation once; repeated release does not add stock twice."""
    async with db.transaction():
        reservation = await db.fetchrow("SELECT * FROM reservations WHERE id = $1 FOR UPDATE", reservation_id)
        if reservation is None:
            raise HTTPException(status_code=404, detail="Reservation not found")
        if reservation["status"] == "released":
            return {"id": reservation_id, "released": False}
        await db.execute(
            "UPDATE stock SET available = available + $1 WHERE sku = $2",
            reservation["quantity"], reservation["sku"],
        )
        await db.execute("UPDATE reservations SET status = 'released' WHERE id = $1", reservation_id)
    return {"id": reservation_id, "released": True}


async def get_available_stock(sku: str, db: Connection, cache: Redis) -> dict:
    """Read advisory availability through a short Redis cache, falling back to PostgreSQL."""
    try:
        cached = await cache.get(f"stock:{sku}")
        if cached is not None:
            return {"sku": sku, "available": int(cached), "cached": True}
    except RedisError:
        pass  # A cache outage must not prevent a database read.
    available = await db.fetchval("SELECT available FROM stock WHERE sku = $1", sku)
    if available is None:
        raise HTTPException(status_code=404, detail="Unknown SKU")
    try:
        await cache.setex(f"stock:{sku}", AVAILABILITY_CACHE_TTL, str(available))
    except RedisError:
        pass
    return {"sku": sku, "available": available, "cached": False}
