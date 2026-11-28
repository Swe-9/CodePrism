"""Browser protections for a loopback-only developer API, not authentication.

Block cross-origin requests before reading their bodies or invoking a provider.
CLI clients without browser headers remain supported. Do not expose this API
publicly without authentication, authorization and deployment-specific controls.
"""

from urllib.parse import urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse


def origin_key(value: str) -> tuple[str, str, int] | None:
    try:
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in {"", "/"}
            or parsed.query
            or parsed.fragment
        ):
            return None
        return parsed.scheme, parsed.hostname.lower(), parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return None


class LocalAPIMiddleware:
    def __init__(self, app, trust_forwarded_proto: bool = False):
        self.app = app
        # Behind a TLS-terminating proxy (Vercel) the app sees http while the browser's Origin is https.
        # Only trust X-Forwarded-Proto when deployed behind such a proxy, never on localhost.
        self.trust_forwarded_proto = trust_forwarded_proto

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        scheme = scope["scheme"]
        if self.trust_forwarded_proto:
            forwarded = headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
            if forwarded in {"http", "https"}:
                scheme = forwarded
        target = origin_key(f"{scheme}://{headers.get('host', '')}")
        if (
            (origin is not None and (target is None or origin_key(origin) != target))
            or headers.get("sec-fetch-site") in {"cross-site", "same-site"}
        ):
            await JSONResponse(
                {"detail": "Cross-origin API requests are blocked. Open this app on its own URL."},
                status_code=403,
            )(scope, receive, send)
            return
        # A DELETE with a body (account deletion) gets the same JSON-only rule as other writes.
        has_body = scope["method"] == "DELETE" and (headers.get("content-length", "0") not in {"", "0"}
                                                    or "transfer-encoding" in headers)
        if scope["method"] in {"POST", "PUT", "PATCH"} or has_body:
            media_type = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if media_type != "application/json":
                await JSONResponse(
                    {"detail": "This API requires Content-Type: application/json."}, status_code=415,
                )(scope, receive, send)
                return
        await self.app(scope, receive, send)
