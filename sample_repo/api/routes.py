"""HTTP API: FastAPI routes wiring auth, fraud checks, orders, payments and health checks.

Thin handlers delegate to the service modules; clients come from ``app.state``.
Indexing fixture only; this router is never mounted or executed by the ingestion agent.
"""

from asyncpg import Connection
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from auth import authenticate_user, get_current_user, revoke_session
from fraud.risk import assess_order
from orders import cancel_order, create_order, get_order
from payments import refund_payment

router = APIRouter(prefix="/api")
ADMIN_ROLE = "admin"


def bearer_token(authorization: str = Header(default="")) -> str:
    """Extract the opaque session token from an `Authorization: Bearer <token>` header."""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(status_code=401, detail="Bearer token required")
    return token


@router.post("/login")
async def login(request: Request, body: dict) -> dict:
    """Exchange an email address and password for a one-hour session token."""
    if not body.get("email") or not body.get("password"):
        raise HTTPException(status_code=422, detail="email and password are required")
    state = request.app.state
    return await authenticate_user(body["email"], body["password"], state.db, state.cache)


@router.post("/logout")
async def logout(request: Request, token: str = Depends(bearer_token)) -> dict:
    """Revoke the caller's session; calling it twice is harmless."""
    return await revoke_session(token, request.app.state.cache)


@router.post("/orders", status_code=201)
async def place_order(request: Request, body: dict, token: str = Depends(bearer_token)) -> dict:
    """Create an order for the signed-in user after a fraud screen.

    Orders the fraud engine rejects never reach inventory or payment.
    """
    state = request.app.state
    user = await get_current_user(token, state.db, state.cache)
    quantity = int(body.get("quantity", 1))
    risk = await assess_order({**body, "user_id": user["id"], "email": user["email"]}, state.db, state.cache)
    if risk["decision"] == "reject":
        raise HTTPException(status_code=403, detail="Order blocked by fraud screening")
    return await create_order(
        user["id"], body["sku"], quantity, state.db, state.inventory_api, state.payments_api,
    )


@router.get("/orders/{order_id}")
async def read_order(order_id: str, request: Request, token: str = Depends(bearer_token)) -> dict:
    """Return one of the caller's own orders."""
    state = request.app.state
    user = await get_current_user(token, state.db, state.cache)
    return await get_order(order_id, user["id"], state.db)


@router.delete("/orders/{order_id}")
async def delete_order(order_id: str, request: Request, token: str = Depends(bearer_token)) -> dict:
    """Cancel a pending order owned by the caller and release its stock."""
    state = request.app.state
    user = await get_current_user(token, state.db, state.cache)
    return await cancel_order(order_id, user["id"], state.db, state.inventory_api)


@router.post("/payments/{payment_id}/refund")
async def refund(payment_id: str, body: dict, request: Request, token: str = Depends(bearer_token)) -> dict:
    """Admin-only partial or full refund of a recorded payment."""
    state = request.app.state
    user = await get_current_user(token, state.db, state.cache)
    role = await state.db.fetchval("SELECT role FROM users WHERE id = $1", user["id"])
    if role != ADMIN_ROLE:
        raise HTTPException(status_code=403, detail="Refunds require the admin role")
    return await refund_payment(payment_id, int(body["amount"]), state.db, state.gateway)


@router.get("/health")
async def health(request: Request) -> dict:
    """Report PostgreSQL and Redis reachability for load-balancer health checks."""
    db: Connection = request.app.state.db
    cache: Redis = request.app.state.cache
    checks = {}
    try:
        await db.fetchval("SELECT 1")
        checks["postgresql"] = "ok"
    except Exception:
        checks["postgresql"] = "unavailable"
    try:
        await cache.ping()
        checks["redis"] = "ok"
    except RedisError:
        checks["redis"] = "unavailable"
    if "unavailable" in checks.values():
        raise HTTPException(status_code=503, detail=checks)
    return {"status": "ok", **checks}
