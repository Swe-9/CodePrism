"""Public deployment support: per-visitor Gemini keys, shared rate limits and storage caps.

In ``DEPLOY_MODE=public`` the app is open to anyone, so:

- every request uses the server's Gemini key by default, or the visitor's own key when the
  browser sends one in the ``X-Gemini-Key`` header. The visitor key is used for that request
  only: never stored, logged or returned;
- imports, uploads and questions are rate limited per client IP, in PostgreSQL, so the limits
  hold across serverless instances;
- each account's private projects are capped, and that account's oldest are removed first. Shared projects
  (the demo and those that predate accounts) are never removed.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections import OrderedDict
from datetime import UTC, datetime

from fastapi import HTTPException, Request
from pydantic import SecretStr

from app.db import Database
from app.llm import AnnotationProvider, GeminiProvider
from app.settings import Settings

KEY_HEADER = "x-gemini-key"
# Google API keys: "AIza" + 35 URL-safe characters. Anything else is rejected before any call.
KEY_PATTERN = re.compile(r"^AIza[0-9A-Za-z_-]{35}$")
_PROVIDERS: OrderedDict[str, AnnotationProvider] = OrderedDict()
_PROVIDERS_LOCK = threading.Lock()
_PROVIDER_CACHE_SIZE = 32


class RateLimited(HTTPException):
    def __init__(self, detail: str):
        super().__init__(status_code=429, detail=detail)


def visitor_key(request: Request) -> str | None:
    """The visitor's own Gemini key from the request header, validated; None if absent."""
    raw = (request.headers.get(KEY_HEADER) or "").strip()
    if not raw:
        return None
    if not KEY_PATTERN.fullmatch(raw):
        raise HTTPException(status_code=400, detail=(
            "That does not look like a Gemini API key (they start with 'AIza'). "
            "Check the key in Settings → API key, or clear it to use the shared key."))
    return raw


def provider_for(request: Request, config: Settings) -> AnnotationProvider:
    """The server's provider, or a Gemini provider for the visitor's own key.

    Providers are cached per key hash (never the key itself) so a visitor's repeated requests reuse
    one client and its rate-limit window instead of rebuilding them on every call.
    """
    key = visitor_key(request)
    if key is None:
        return request.app.state.provider
    digest = hashlib.sha256(key.encode()).hexdigest()
    with _PROVIDERS_LOCK:
        provider = _PROVIDERS.get(digest)
        if provider is not None:
            _PROVIDERS.move_to_end(digest)
            return provider
    # model_copy(update=...) skips validation, so pass SecretStr values explicitly.
    provider = GeminiProvider(config.model_copy(update={"gemini_api_key": SecretStr(key), "google_api_key": SecretStr("")}))
    with _PROVIDERS_LOCK:
        _PROVIDERS[digest] = provider
        while len(_PROVIDERS) > _PROVIDER_CACHE_SIZE:
            _PROVIDERS.popitem(last=False)[1].close()
    return provider


def uses_own_key(request: Request) -> bool:
    return bool((request.headers.get(KEY_HEADER) or "").strip())


def client_ip(request: Request) -> str:
    """The visitor's IP. Vercel sets x-forwarded-for (its edge overwrites any client-supplied value)."""
    forwarded = request.headers.get("x-forwarded-for", "")
    first = forwarded.split(",", 1)[0].strip()
    return first or (request.client.host if request.client else "unknown")


def check_rate(database: Database, request: Request, config: Settings, action: str) -> None:
    """Fixed one-hour window per IP and action. Raises 429 with a friendly message when exceeded."""
    if not config.public:
        return
    own = uses_own_key(request)
    if action == "auth":
        # Sign-in/sign-up attempts per IP per hour: slows password guessing without affecting normal use.
        limit = config.public_auth_attempts_per_hour
        own = False
    else:
        limit = None
    if limit is None:
        limit = {
            ("import", False): config.public_imports_per_hour, ("import", True): config.own_key_imports_per_hour,
            ("ask", False): config.public_questions_per_hour, ("ask", True): config.own_key_questions_per_hour,
        }[(action, own)]
    ip_hash = hashlib.sha256(client_ip(request).encode()).hexdigest()[:24]  # no raw IPs stored
    bucket = f"{action}:{'own' if own else 'shared'}:{ip_hash}"
    window = datetime.now(UTC).replace(minute=0, second=0, microsecond=0)
    with database.connect() as conn:
        hits = conn.execute("""
            INSERT INTO assistant.rate_limits (bucket, window_start, hits) VALUES (%s, %s, 1)
            ON CONFLICT (bucket, window_start) DO UPDATE SET hits = assistant.rate_limits.hits + 1
            RETURNING hits
        """, (bucket, window)).fetchone()["hits"]
        if hits == 1:  # first hit of a new window: drop old windows
            conn.execute("DELETE FROM assistant.rate_limits WHERE window_start < now() - interval '2 hours'")
    if hits > limit:
        if action == "auth":
            raise RateLimited("Too many sign-in attempts from this network. Please wait an hour and try again.")
        noun = "imports" if action == "import" else "questions"
        hint = "" if own else " Or paste your own free Gemini key in Settings → API key for a higher limit."
        raise RateLimited(f"This site allows {limit} {noun} per hour per visitor. Please try again later.{hint}")


def check_function_cap(functions: int, config: Settings) -> None:
    if config.public and functions > config.public_max_functions:
        raise HTTPException(status_code=413, detail=(
            f"This repository has {functions} functions; the public site imports up to "
            f"{config.public_max_functions}. Import a smaller folder with a /tree/<branch>/<folder> URL, "
            "or run CodePrism locally for large repositories."))


def prune_repositories(database: Database, config: Settings, owner_id=None) -> int:
    """Keep each account's newest ``public_max_repositories`` projects. Returns the number removed.

    Only that account's own private projects are ever counted or removed: shared projects (the demo and the
    projects that predate accounts) and other people's work are never touched.
    """
    if not config.public or owner_id is None:
        return 0
    with database.connect() as conn:
        rows = conn.execute("""
            SELECT id FROM assistant.repositories
            WHERE owner_id = %s
            ORDER BY last_ingested_at DESC NULLS LAST
            OFFSET %s
        """, (owner_id, config.public_max_repositories)).fetchall()
        for row in rows:
            # code_units, ingestion_runs and repository_files all cascade from the repository row.
            conn.execute("DELETE FROM assistant.repositories WHERE id = %s", (row["id"],))
    return len(rows)
