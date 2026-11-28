"""Invoices: tax totals, PostgreSQL invoice records, S3 archiving and email delivery.

Combines pure Decimal arithmetic, an asyncpg transaction, a boto3 S3 client and the
notification module's EmailSender. Indexing fixture only; tax rates are illustrative.
"""

import logging
from decimal import ROUND_HALF_UP, Decimal

import boto3
from asyncpg import Connection
from botocore.exceptions import ClientError
from fastapi import HTTPException

from notifications import EmailSender, NotificationError

logger = logging.getLogger(__name__)

INVOICE_BUCKET = "acme-invoices"
TAX_RATES = {"US": Decimal("0.00"), "GB": Decimal("0.20"), "DE": Decimal("0.19"), "IN": Decimal("0.18")}
CENT = Decimal("0.01")


def invoice_totals(lines: list[dict], country: str) -> dict:
    """Return subtotal, tax and total for invoice lines, rounded half-up to cents."""
    if country not in TAX_RATES:
        raise ValueError(f"No tax rate configured for {country}")
    subtotal = Decimal("0")
    for line in lines:
        if line["quantity"] <= 0:
            raise ValueError("Invoice line quantities must be positive")
        subtotal += Decimal(str(line["unit_price"])) * line["quantity"]
    tax = (subtotal * TAX_RATES[country]).quantize(CENT, rounding=ROUND_HALF_UP)
    subtotal = subtotal.quantize(CENT, rounding=ROUND_HALF_UP)
    return {"subtotal": subtotal, "tax": tax, "total": subtotal + tax}


def render_invoice_text(invoice: dict, lines: list[dict]) -> str:
    """Render a fixed-width plain-text invoice suitable for email bodies and archiving."""
    rows = [f"INVOICE {invoice['number']}", f"Customer: {invoice['customer_name']}", ""]
    for line in lines:
        rows.append(f"{line['description'][:40]:<40} {line['quantity']:>4} x {line['unit_price']:>9}")
    rows += ["", f"{'Subtotal':<40} {invoice['subtotal']:>16}", f"{'Tax':<40} {invoice['tax']:>16}",
             f"{'TOTAL':<40} {invoice['total']:>16}"]
    return "\n".join(rows)


async def create_invoice(order_id: str, db: Connection) -> dict:
    """Create one invoice and its lines for a confirmed order inside a single transaction."""
    async with db.transaction():
        order = await db.fetchrow("SELECT * FROM orders WHERE id = $1", order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="Order not found")
        if order["status"] != "confirmed":
            raise HTTPException(status_code=409, detail="Only confirmed orders can be invoiced")
        lines = [{"description": order["sku"], "quantity": order["quantity"],
                  "unit_price": Decimal(order["amount"]) / order["quantity"] / 100}]
        totals = invoice_totals(lines, order["country"])
        invoice = await db.fetchrow(
            "INSERT INTO invoices (order_id, subtotal, tax, total) VALUES ($1, $2, $3, $4) RETURNING *",
            order_id, totals["subtotal"], totals["tax"], totals["total"],
        )
        await db.executemany(
            "INSERT INTO invoice_lines (invoice_id, description, quantity, unit_price) VALUES ($1, $2, $3, $4)",
            [(invoice["id"], line["description"], line["quantity"], line["unit_price"]) for line in lines],
        )
    return dict(invoice)


def archive_invoice(invoice_number: str, body: str, s3=None) -> str:
    """Store the rendered invoice in S3 with server-side encryption; returns the object key."""
    s3 = s3 or boto3.client("s3")
    key = f"invoices/{invoice_number}.txt"
    try:
        s3.put_object(Bucket=INVOICE_BUCKET, Key=key, Body=body.encode("utf-8"),
                      ContentType="text/plain", ServerSideEncryption="AES256")
    except ClientError as exc:
        raise RuntimeError(f"Could not archive invoice {invoice_number}: {exc.response['Error']['Code']}") from exc
    return key


def send_invoice(invoice: dict, lines: list[dict], email: EmailSender, s3=None) -> dict:
    """Archive the invoice, then email it. Email failure is logged; the archive is kept."""
    body = render_invoice_text(invoice, lines)
    key = archive_invoice(invoice["number"], body, s3)
    try:
        email.send(invoice["customer_email"], f"Your invoice {invoice['number']}", body)
    except NotificationError as exc:
        logger.error("Invoice %s archived but not emailed: %s", invoice["number"], exc)
        return {"archived": key, "emailed": False}
    return {"archived": key, "emailed": True}
