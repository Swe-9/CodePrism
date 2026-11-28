"""Audit trail: who did what, stored in a PostgreSQL audit_log table.

Uses contextvars to carry the acting user, an async context manager, and an
``@audited`` decorator that records both successes and failures. Indexing fixture only.
"""

import contextvars
import functools
import json
import logging
from contextlib import asynccontextmanager

from asyncpg import Connection, PostgresError

logger = logging.getLogger(__name__)
current_actor: contextvars.ContextVar[str] = contextvars.ContextVar("current_actor", default="system")
MAX_DETAIL_BYTES = 4096


@asynccontextmanager
async def acting_as(actor: str):
    """Attribute every audit event inside the block to `actor`."""
    if not actor:
        raise ValueError("actor is required")
    token = current_actor.set(actor)
    try:
        yield actor
    finally:
        current_actor.reset(token)


async def record_event(db: Connection, action: str, target: str, details: dict | None = None) -> int:
    """Insert one audit row and return its id. Details must be small JSON-serialisable data."""
    try:
        payload = json.dumps(details or {}, default=str)
    except (TypeError, ValueError) as exc:
        raise ValueError("Audit details must be JSON serialisable") from exc
    if len(payload.encode()) > MAX_DETAIL_BYTES:
        raise ValueError("Audit details exceed 4 KB")
    return await db.fetchval(
        "INSERT INTO audit_log (actor, action, target, details) VALUES ($1, $2, $3, $4::jsonb) RETURNING id",
        current_actor.get(), action, target, payload,
    )


def audited(action: str):
    """Decorator for async service functions that take `db=`: record success or failure."""

    def decorate(func):
        @functools.wraps(func)
        async def wrapper(*args, db: Connection, **kwargs):
            try:
                result = await func(*args, db=db, **kwargs)
            except Exception as exc:
                await record_event(db, action + ".failed", func.__name__, {"error": type(exc).__name__})
                raise
            try:
                await record_event(db, action, func.__name__)
            except PostgresError:
                logger.exception("Audit write failed after %s succeeded", func.__name__)
            return result

        return wrapper

    return decorate


async def recent_events(db: Connection, target: str | None = None, limit: int = 100) -> list[dict]:
    """Newest audit events, optionally for one target."""
    if not 1 <= limit <= 1000:
        raise ValueError("limit must be between 1 and 1000")
    rows = await db.fetch(
        "SELECT id, actor, action, target, details, created_at FROM audit_log "
        "WHERE ($1::text IS NULL OR target = $1) ORDER BY created_at DESC LIMIT $2",
        target, limit,
    )
    return [dict(row) for row in rows]


async def purge_old_events(db: Connection, keep_days: int = 365) -> int:
    """Delete audit rows older than the retention window; never below 30 days."""
    if keep_days < 30:
        raise ValueError("Audit retention cannot be shorter than 30 days")
    status = await db.execute(
        "DELETE FROM audit_log WHERE created_at < now() - make_interval(days => $1)", keep_days,
    )
    return int(status.split()[-1])
