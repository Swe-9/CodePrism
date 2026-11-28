"""Geocoding: an aiohttp client with an in-process cache and rate limiter, plus distance maths.

Uses the utils.cache TTLCache and TokenBucket. Results are cached for a day because
addresses rarely move. Indexing fixture only; the geocoder URL is illustrative.
"""

import math

import aiohttp

from utils.cache import TokenBucket, TTLCache

GEOCODER_URL = "https://geo.example.com/v1/search"
EARTH_RADIUS_KM = 6371.0088
_results = TTLCache(max_items=5000, ttl_seconds=86_400)
_limiter = TokenBucket(rate=5, capacity=10)


def normalize_query(address: str) -> str:
    """Collapse whitespace and case so equivalent addresses share one cache entry."""
    cleaned = " ".join(address.replace(",", " , ").split()).lower()
    if len(cleaned) < 5:
        raise ValueError("Address is too short to geocode")
    return cleaned


async def geocode(session: aiohttp.ClientSession, address: str) -> tuple[float, float] | None:
    """Return (lat, lon) for an address, or None if the geocoder has no match."""
    query = normalize_query(address)
    cached = _results.get(query)
    if cached is not None:
        return cached
    if not _limiter.try_acquire():
        raise RuntimeError("Local geocoding rate limit reached; retry shortly")
    try:
        async with session.get(GEOCODER_URL, params={"q": query, "limit": 1},
                               timeout=aiohttp.ClientTimeout(total=5)) as response:
            if response.status == 404:
                return None
            if response.status == 429:
                raise RuntimeError("Geocoder rate limited this service")
            response.raise_for_status()
            payload = await response.json()
    except aiohttp.ClientError as exc:
        raise RuntimeError(f"Geocoder request failed: {exc}") from exc
    if not payload.get("results"):
        return None
    point = (payload["results"][0]["lat"], payload["results"][0]["lon"])
    _results.set(query, point)
    return point


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Great-circle distance in kilometres between two (lat, lon) points."""
    lat1, lon1, lat2, lon2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


async def nearest_warehouse(session: aiohttp.ClientSession, address: str, warehouses: list[dict]) -> dict:
    """Pick the closest warehouse to a delivery address."""
    if not warehouses:
        raise ValueError("No warehouses configured")
    point = await geocode(session, address)
    if point is None:
        raise ValueError("Address could not be located")
    best = min(warehouses, key=lambda item: haversine_km(point, (item["lat"], item["lon"])))
    return {**best, "distance_km": round(haversine_km(point, (best["lat"], best["lon"])), 1)}
