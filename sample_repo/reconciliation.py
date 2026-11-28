"""Nightly reconciliation of the payments ledger against the gateway settlement report.

Synchronous psycopg 3 and httpx, unlike the async services. Differences are written to
a reconciliation_reports table for finance review. Indexing fixture only.
"""

from datetime import date

import httpx
import psycopg
from psycopg.types.json import Jsonb

SETTLEMENTS_PATH = "/v1/settlements"
PAGE_LIMIT = 200
MAX_PAGES = 500


def fetch_settlements(gateway: httpx.Client, day: date) -> list[dict]:
    """Page through the gateway's settlement report for one day."""
    items, cursor = [], None
    for _page in range(MAX_PAGES):
        try:
            response = gateway.get(SETTLEMENTS_PATH, params={"day": day.isoformat(), "limit": PAGE_LIMIT,
                                                            **({"cursor": cursor} if cursor else {})}, timeout=30)
            response.raise_for_status()
        except httpx.TimeoutException as exc:
            raise RuntimeError("Settlement report timed out; rerun reconciliation") from exc
        except httpx.HTTPStatusError as exc:
            raise RuntimeError(f"Settlement report failed with HTTP {exc.response.status_code}") from exc
        body = response.json()
        items.extend(body["data"])
        cursor = body.get("next_cursor")
        if not cursor:
            return items
    raise RuntimeError("Settlement report exceeded the page limit")


def load_ledger(conn: psycopg.Connection, day: date) -> dict[str, dict]:
    """Charged payments recorded in the ledger for one day, keyed by gateway id."""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT gateway_id, amount, status FROM payments WHERE created_at::date = %s AND status <> 'failed'",
            (day,),
        )
        return {row[0]: {"amount": row[1], "status": row[2]} for row in cur.fetchall()}


def compare(ledger: dict[str, dict], settlements: list[dict]) -> dict:
    """Find payments missing on either side and amount mismatches."""
    settled = {item["payment_intent"]: item for item in settlements}
    return {
        "missing_at_gateway": sorted(set(ledger) - set(settled)),
        "missing_in_ledger": sorted(set(settled) - set(ledger)),
        "amount_mismatch": sorted(key for key in set(ledger) & set(settled)
                                  if ledger[key]["amount"] != settled[key]["amount"]),
    }


def reconcile_day(conn: psycopg.Connection, gateway: httpx.Client, day: date) -> dict:
    """Compare ledger and settlements and persist the report atomically."""
    differences = compare(load_ledger(conn, day), fetch_settlements(gateway, day))
    clean = not any(differences.values())
    try:
        with conn.transaction():
            conn.execute(
                "INSERT INTO reconciliation_reports (day, clean, differences) VALUES (%s, %s, %s) "
                "ON CONFLICT (day) DO UPDATE SET clean = EXCLUDED.clean, differences = EXCLUDED.differences",
                (day, clean, Jsonb(differences)),
            )
    except psycopg.Error as exc:
        raise RuntimeError("Could not save the reconciliation report") from exc
    return {"day": day.isoformat(), "clean": clean, **{key: len(value) for key, value in differences.items()}}
