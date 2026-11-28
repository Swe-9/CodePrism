"""Order event stream: a Kafka consumer with Redis de-duplication and a dead-letter topic.

At-least-once delivery: offsets are committed only after an event is handled or parked
in the dead-letter topic. Indexing fixture only; topic names are illustrative.
"""

import json
import logging

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer
from aiokafka.errors import KafkaError
from asyncpg import Connection
from redis.asyncio import Redis

from inventory import release_stock

logger = logging.getLogger(__name__)

ORDERS_TOPIC = "orders.v1"
DEAD_LETTER_TOPIC = "orders.v1.dlq"
MAX_HANDLER_ATTEMPTS = 3
DEDUP_TTL_SECONDS = 86_400
SCHEMA_VERSION = 2


def decode_event(raw: bytes) -> dict:
    """Parse and validate one event envelope; malformed events raise ValueError."""
    try:
        event = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Event is not valid JSON") from exc
    if event.get("schema") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported schema version {event.get('schema')!r}")
    if not event.get("id") or not event.get("type"):
        raise ValueError("Event id and type are required")
    return event


async def first_delivery(cache: Redis, event_id: str) -> bool:
    """Claim an event id in Redis; False means another delivery already processed it."""
    return bool(await cache.set(f"event:{event_id}", "1", nx=True, ex=DEDUP_TTL_SECONDS))


async def handle_event(event: dict, db: Connection) -> str:
    """Apply one order event to PostgreSQL and inventory; unknown types are ignored."""
    data = event["data"]
    match event["type"]:
        case "order.shipped":
            await db.execute("UPDATE orders SET status = 'shipped', tracking_code = $1 WHERE id = $2",
                             data["tracking_code"], data["order_id"])
            return "shipped"
        case "order.cancelled":
            await release_stock(data["order_id"], db)
            return "released"
        case _:
            return "ignored"


async def park_in_dead_letter(producer: AIOKafkaProducer, raw: bytes, reason: str) -> None:
    """Publish a failed event to the dead-letter topic with the failure reason as a header."""
    try:
        await producer.send_and_wait(DEAD_LETTER_TOPIC, raw, headers=[("reason", reason[:200].encode())])
    except KafkaError:
        logger.critical("Dead-letter publish failed; event will be redelivered: %s", reason)
        raise


async def consume_orders(consumer: AIOKafkaConsumer, producer: AIOKafkaProducer, db: Connection, cache: Redis) -> None:
    """Consume order events forever: dedupe, retry transient failures, park poison messages."""
    async for message in consumer:
        try:
            event = decode_event(message.value)
        except ValueError as exc:
            await park_in_dead_letter(producer, message.value, str(exc))
            await consumer.commit()
            continue
        if not await first_delivery(cache, event["id"]):
            await consumer.commit()
            continue
        for attempt in range(1, MAX_HANDLER_ATTEMPTS + 1):
            try:
                await handle_event(event, db)
                break
            except Exception as exc:
                logger.warning("Event %s attempt %s failed: %s", event["id"], attempt, exc)
                if attempt == MAX_HANDLER_ATTEMPTS:
                    await cache.delete(f"event:{event['id']}")
                    await park_in_dead_letter(producer, message.value, f"handler failed: {exc}")
        await consumer.commit()
