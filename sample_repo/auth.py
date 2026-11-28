"""Authentication service: PostgreSQL accounts and expiring Redis sessions.

Indexing fixture only; dependencies are injected and this module is never imported
by the ingestion agent. A real deployment also needs rate limiting and TLS.
"""

import hashlib
import hmac
import json
import secrets

from asyncpg import Connection
from fastapi import HTTPException
from redis.asyncio import Redis
from redis.exceptions import RedisError

SESSION_TTL_SECONDS = 3600
PASSWORD_HASH_ITERATIONS = 600_000


async def authenticate_user(email: str, password: str, db: Connection, cache: Redis) -> dict:
    """Check a PostgreSQL user's password and create a one-hour Redis session.

    Passwords use salted PBKDF2 and constant-time comparison. Disabled users
    cannot log in. The returned token is an opaque random session identifier.
    """
    user = await db.fetchrow(
        "SELECT id, password_salt, password_hash, disabled FROM users WHERE email = $1",
        email.lower().strip(),
    )
    if user is None:
        raise HTTPException(status_code=401, detail="Invalid credentials")
    candidate = hashlib.pbkdf2_hmac(
        "sha256", password.encode(), bytes.fromhex(user["password_salt"]), PASSWORD_HASH_ITERATIONS
    ).hex()
    if not hmac.compare_digest(candidate, user["password_hash"]):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if user["disabled"]:
        raise HTTPException(status_code=403, detail="Account disabled")
    token = secrets.token_urlsafe(32)
    try:
        await cache.setex(f"session:{token}", SESSION_TTL_SECONDS, json.dumps({"user_id": str(user["id"])}))
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="Session store unavailable") from exc
    return {"access_token": token, "token_type": "bearer", "expires_in": SESSION_TTL_SECONDS}


async def get_current_user(token: str, db: Connection, cache: Redis) -> dict:
    """Resolve a Redis session token and fetch the active user from PostgreSQL."""
    try:
        session = await cache.get(f"session:{token}")
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="Session store unavailable") from exc
    if session is None:
        raise HTTPException(status_code=401, detail="Expired or unknown session")
    user_id = json.loads(session)["user_id"]
    user = await db.fetchrow("SELECT id, email, disabled FROM users WHERE id = $1", user_id)
    if user is None:
        raise HTTPException(status_code=401, detail="Session user no longer exists")
    if user["disabled"]:
        raise HTTPException(status_code=403, detail="Account disabled")
    return {"id": str(user["id"]), "email": user["email"]}


async def revoke_session(token: str, cache: Redis) -> dict:
    """Delete an opaque session from Redis; repeated logout is safe."""
    if not token:
        raise HTTPException(status_code=400, detail="Session token is required")
    try:
        deleted = await cache.delete(f"session:{token}")
    except RedisError as exc:
        raise HTTPException(status_code=503, detail="Session store unavailable") from exc
    return {"revoked": bool(deleted)}
