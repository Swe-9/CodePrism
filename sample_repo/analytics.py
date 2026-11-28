"""Analytics: CSV sales import, streaming aggregation and a SQLite reporting store.

Exercises generators, collections, context managers and local file / SQLite I/O.
Indexing fixture only; it is never imported or executed by the ingestion agent.
"""

import csv
import sqlite3
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator
from datetime import date, datetime
from pathlib import Path

REQUIRED_COLUMNS = {"order_id", "sku", "quantity", "unit_price", "ordered_at"}


def read_sales_csv(path: Path) -> Iterator[dict]:
    """Stream rows from a sales CSV, skipping malformed lines instead of failing the file.

    Yields dicts with typed values. Raises ValueError if required columns are missing.
    """
    with path.open(newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        missing = REQUIRED_COLUMNS - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"{path.name} is missing columns: {', '.join(sorted(missing))}")
        for line_number, row in enumerate(reader, start=2):
            try:
                yield {
                    "order_id": row["order_id"],
                    "sku": row["sku"].strip().upper(),
                    "quantity": int(row["quantity"]),
                    "unit_price": float(row["unit_price"]),
                    "ordered_at": datetime.fromisoformat(row["ordered_at"]).date(),
                }
            except (ValueError, KeyError):
                print(f"Skipping malformed row {line_number} in {path.name}")


def daily_revenue(rows: Iterable[dict]) -> dict[date, float]:
    """Sum quantity x unit price per calendar day."""
    totals: dict[date, float] = defaultdict(float)
    for row in rows:
        totals[row["ordered_at"]] += row["quantity"] * row["unit_price"]
    return dict(sorted(totals.items()))


def top_products(rows: Iterable[dict], limit: int = 5) -> list[tuple[str, int]]:
    """Return the best-selling SKUs by units sold."""
    if limit < 1:
        raise ValueError("limit must be at least 1")
    units = Counter()
    for row in rows:
        units[row["sku"]] += row["quantity"]
    return units.most_common(limit)


def detect_revenue_anomalies(revenue: dict[date, float], threshold: float = 2.5) -> list[date]:
    """Flag days whose revenue is more than `threshold` standard deviations from the mean."""
    if len(revenue) < 3:
        return []
    values = list(revenue.values())
    mean = statistics.fmean(values)
    spread = statistics.pstdev(values)
    if spread == 0:
        return []
    return [day for day, value in revenue.items() if abs(value - mean) / spread > threshold]


class ReportStore:
    """Persists daily revenue to a local SQLite database for the reporting dashboard."""

    def __init__(self, database_path: Path):
        self.connection = sqlite3.connect(database_path)
        self.connection.execute(
            "CREATE TABLE IF NOT EXISTS daily_revenue (day TEXT PRIMARY KEY, revenue REAL NOT NULL)"
        )

    def save(self, revenue: dict[date, float]) -> int:
        """Upsert all days in one transaction; returns the number of rows written."""
        with self.connection:
            self.connection.executemany(
                "INSERT INTO daily_revenue (day, revenue) VALUES (?, ?) "
                "ON CONFLICT(day) DO UPDATE SET revenue = excluded.revenue",
                [(day.isoformat(), round(value, 2)) for day, value in revenue.items()],
            )
        return len(revenue)

    def between(self, start: date, end: date) -> list[tuple[str, float]]:
        """Read stored revenue for an inclusive date range."""
        if end < start:
            raise ValueError("end date is before start date")
        cursor = self.connection.execute(
            "SELECT day, revenue FROM daily_revenue WHERE day BETWEEN ? AND ? ORDER BY day",
            (start.isoformat(), end.isoformat()),
        )
        return cursor.fetchall()

    def close(self) -> None:
        self.connection.close()
