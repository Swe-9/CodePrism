/** Pure cart pricing shared by the checkout BFF. Indexing fixture only. */
export interface CartLine {
  sku: string;
  quantity: number;
}

const BULK_DISCOUNT_THRESHOLD = 10;

/** Sum line totals in cents; unknown SKUs are rejected, 10+ units get 5% off that line. */
export function quoteCart(lines: CartLine[], prices: Record<string, number>): number {
  let total = 0;
  for (const line of lines) {
    const unit = prices[line.sku];
    if (unit === undefined) {
      throw new RangeError(`Unknown SKU ${line.sku}`);
    }
    if (line.quantity <= 0 || !Number.isInteger(line.quantity)) {
      throw new RangeError("Quantity must be a positive integer");
    }
    const lineTotal = unit * line.quantity;
    total += line.quantity >= BULK_DISCOUNT_THRESHOLD ? Math.round(lineTotal * 0.95) : lineTotal;
  }
  return total;
}

export const formatCents = (cents: number): string => {
  return `$${(cents / 100).toFixed(2)}`;
};
