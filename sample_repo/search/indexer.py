"""Product search: bulk indexing from PostgreSQL into Elasticsearch and query helpers.

Search is a read model; PostgreSQL stays the source of truth, so search outages degrade
to empty results rather than failing checkout. Indexing fixture only.
"""

import logging

from asyncpg import Connection
from elasticsearch import AsyncElasticsearch, NotFoundError
from elasticsearch import ConnectionError as SearchConnectionError
from elasticsearch.helpers import async_bulk
from fastapi import HTTPException

logger = logging.getLogger(__name__)

PRODUCT_INDEX = "products-v2"
MAX_QUERY_LENGTH = 200


def product_document(row: dict) -> dict:
    """Map a products row to the search document shape (price in major units)."""
    return {
        "_index": PRODUCT_INDEX, "_id": row["sku"],
        "_source": {"sku": row["sku"], "name": row["name"], "description": row.get("description") or "",
                    "price": row["unit_price_cents"] / 100, "in_stock": row["available"] > 0},
    }


async def reindex_products(db: Connection, es: AsyncElasticsearch, batch_size: int = 500) -> dict:
    """Stream every product from PostgreSQL into the search index in bulk batches."""
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    indexed = failed = 0
    batch = []
    async with db.transaction():
        async for row in db.cursor(
            "SELECT p.sku, p.name, p.description, p.unit_price_cents, s.available "
            "FROM products p JOIN stock s ON s.sku = p.sku"
        ):
            batch.append(product_document(dict(row)))
            if len(batch) >= batch_size:
                ok, errors = await async_bulk(es, batch, raise_on_error=False)
                indexed, failed, batch = indexed + ok, failed + len(errors), []
    if batch:
        ok, errors = await async_bulk(es, batch, raise_on_error=False)
        indexed, failed = indexed + ok, failed + len(errors)
    if failed:
        logger.warning("Product reindex finished with %s failed documents", failed)
    return {"indexed": indexed, "failed": failed}


async def search_products(es: AsyncElasticsearch, query: str, limit: int = 20) -> list[dict]:
    """Full-text product search. Returns an empty list (not an error) when search is down."""
    query = query.strip()
    if not query or len(query) > MAX_QUERY_LENGTH:
        raise HTTPException(status_code=400, detail="Query must be 1-200 characters")
    try:
        result = await es.search(
            index=PRODUCT_INDEX, size=min(limit, 50), request_timeout=3,
            query={"multi_match": {"query": query, "fields": ["name^3", "description", "sku"]}},
        )
    except SearchConnectionError:
        logger.warning("Search cluster unreachable; returning no results")
        return []
    return [hit["_source"] for hit in result["hits"]["hits"]]


async def delete_product(es: AsyncElasticsearch, sku: str) -> bool:
    """Remove one product from the index; deleting an unknown SKU is not an error."""
    try:
        await es.delete(index=PRODUCT_INDEX, id=sku)
    except NotFoundError:
        return False
    return True
