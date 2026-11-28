"""Shipping: parcel rate calculation, address validation and a carrier label API.

Pure business logic with dataclasses and enums, plus one external HTTP call.
Indexing fixture only; rates are illustrative, not real carrier pricing.
"""

import math
import re
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum

import httpx

VOLUMETRIC_DIVISOR = 5000  # cm^3 per kg, a common courier convention
FREE_SHIPPING_THRESHOLD = Decimal("75.00")
POSTCODE_PATTERNS = {
    "US": r"^\d{5}(-\d{4})?$",
    "GB": r"^[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}$",
    "IN": r"^\d{6}$",
}


class ServiceLevel(Enum):
    ECONOMY = "economy"
    STANDARD = "standard"
    EXPRESS = "express"


RATE_TABLE = {
    ServiceLevel.ECONOMY: (Decimal("3.50"), Decimal("0.90")),
    ServiceLevel.STANDARD: (Decimal("5.00"), Decimal("1.40")),
    ServiceLevel.EXPRESS: (Decimal("12.00"), Decimal("2.75")),
}


@dataclass(frozen=True)
class Parcel:
    weight_kg: float
    length_cm: float
    width_cm: float
    height_cm: float

    def billable_weight(self) -> float:
        """Charge the greater of actual and volumetric weight, rounded up to 0.5 kg."""
        if min(self.weight_kg, self.length_cm, self.width_cm, self.height_cm) <= 0:
            raise ValueError("Parcel weight and dimensions must be positive")
        volumetric = self.length_cm * self.width_cm * self.height_cm / VOLUMETRIC_DIVISOR
        return math.ceil(max(self.weight_kg, volumetric) * 2) / 2


@dataclass
class Address:
    name: str
    line1: str
    city: str
    postcode: str
    country: str = "US"
    errors: list[str] = field(default_factory=list)


def quote_shipping(parcel: Parcel, level: ServiceLevel, order_total: Decimal) -> Decimal:
    """Return the shipping price for a parcel: base + per-kg rate, free above a threshold.

    Express is never free. Prices are rounded half-up to cents.
    """
    if order_total >= FREE_SHIPPING_THRESHOLD and level is not ServiceLevel.EXPRESS:
        return Decimal("0.00")
    base, per_kg = RATE_TABLE[level]
    price = base + per_kg * Decimal(str(parcel.billable_weight()))
    return price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def validate_address(address: Address) -> Address:
    """Normalise an address and collect human-readable problems instead of raising."""
    address.postcode = address.postcode.strip().upper()
    address.country = address.country.strip().upper()
    if not address.name.strip():
        address.errors.append("Recipient name is required")
    if len(address.line1.strip()) < 3:
        address.errors.append("Street address looks too short")
    pattern = POSTCODE_PATTERNS.get(address.country)
    if pattern is None:
        address.errors.append(f"We do not ship to {address.country} yet")
    elif not re.match(pattern, address.postcode):
        address.errors.append(f"Postcode {address.postcode!r} is not valid for {address.country}")
    return address


def create_label(address: Address, parcel: Parcel, level: ServiceLevel, client: httpx.Client) -> dict:
    """Buy a shipping label from the carrier API and return its tracking code and PDF URL."""
    checked = validate_address(address)
    if checked.errors:
        raise ValueError("; ".join(checked.errors))
    try:
        response = client.post(
            "/labels",
            json={
                "service": level.value,
                "to": {"name": address.name, "line1": address.line1, "city": address.city,
                       "postcode": address.postcode, "country": address.country},
                "weight_kg": parcel.billable_weight(),
            },
            timeout=20,
        )
        response.raise_for_status()
    except httpx.TimeoutException as exc:
        raise RuntimeError("Carrier label service timed out; no label was purchased") from exc
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == 422:
            raise ValueError("Carrier rejected the address") from exc
        raise RuntimeError(f"Carrier error HTTP {exc.response.status_code}") from exc
    data = response.json()
    return {"tracking_code": data["tracking_number"], "label_url": data["label_pdf_url"]}
