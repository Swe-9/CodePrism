/**
 * Checkout BFF (TypeScript/Express): validates a cart, applies a Redis-cached price list,
 * and forwards the charge to the payment gateway. Indexing fixture only.
 */
import express, { Request, Response } from "express";
import Redis from "ioredis";
import Stripe from "stripe";
import { Pool } from "pg";
import { quoteCart, CartLine } from "./pricing";

const redis = new Redis(process.env.REDIS_URL ?? "redis://localhost:6379");
const stripe = new Stripe(process.env.STRIPE_KEY ?? "", { apiVersion: "2024-06-20", timeout: 10_000 });
const pool = new Pool({ connectionString: process.env.DATABASE_URL });
export const router = express.Router();

/** Load the current price list, caching it in Redis for 60 seconds. */
export async function loadPriceList(): Promise<Record<string, number>> {
  const cached = await redis.get("prices:v1");
  if (cached) {
    return JSON.parse(cached);
  }
  const { rows } = await pool.query("SELECT sku, unit_price_cents FROM products WHERE active = true");
  const prices = Object.fromEntries(rows.map((row) => [row.sku, row.unit_price_cents]));
  await redis.setex("prices:v1", 60, JSON.stringify(prices));
  return prices;
}

/** Charge a cart: 400 on an invalid cart, 402 when the card is declined, 502 on gateway errors. */
export async function chargeCart(userId: string, lines: CartLine[], idempotencyKey: string) {
  if (!lines.length) {
    throw new HttpError(400, "Cart is empty");
  }
  const prices = await loadPriceList();
  const total = quoteCart(lines, prices);
  try {
    const intent = await stripe.paymentIntents.create(
      { amount: total, currency: "usd", metadata: { userId } },
      { idempotencyKey },
    );
    await pool.query(
      "INSERT INTO payments (order_id, amount, currency, gateway_id, idempotency_key, status) VALUES ($1, $2, 'usd', $3, $4, 'charged')",
      [idempotencyKey, total, intent.id, idempotencyKey],
    );
    return { paymentId: intent.id, total };
  } catch (error: any) {
    if (error?.type === "StripeCardError") {
      throw new HttpError(402, "Payment declined");
    }
    throw new HttpError(502, "Payment gateway failed");
  }
}

export class HttpError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

router.post("/checkout", async (req: Request, res: Response) => {
  try {
    const result = await chargeCart(req.body.userId, req.body.lines ?? [], req.header("Idempotency-Key") ?? "");
    res.status(201).json(result);
  } catch (error) {
    const status = error instanceof HttpError ? error.status : 500;
    res.status(status).json({ error: (error as Error).message });
  }
});
