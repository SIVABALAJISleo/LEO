import os
import time
from collections import OrderedDict
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse


def _is_production() -> bool:
    return os.getenv("APP_ENV", "development").lower() in ("prod", "production")


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        if request.method == "OPTIONS":
            return await call_next(request)

        # Enforce HTTPS redirect behind a TLS-terminating proxy in production
        if _is_production() and request.url.path != "/health":
            proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
            host = request.headers.get("host", "").split(":")[0].lower()
            if proto == "http" and host not in ("localhost", "127.0.0.1", "testserver"):
                https_url = request.url.replace(scheme="https")
                return RedirectResponse(url=str(https_url), status_code=301)

        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-XSS-Protection"] = "0"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
        response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
        if request.url.path not in ("/docs", "/redoc", "/openapi.json"):
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; frame-ancestors 'none'; base-uri 'self'; object-src 'none'"
            )
        if _is_production() or request.url.scheme == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains; preload"
        return response


class PayloadSizeLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, max_upload_size: int = 5 * 1024 * 1024):
        super().__init__(app)
        self.max_upload_size = max_upload_size

    async def dispatch(self, request: Request, call_next):
        content_length = request.headers.get("content-length")
        if content_length:
            try:
                parsed_len = int(content_length)
            except ValueError:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                )
            if parsed_len < 0:
                return JSONResponse(
                    status_code=400,
                    content={"detail": "Invalid Content-Length header."},
                )
            if parsed_len > self.max_upload_size:
                return JSONResponse(
                    status_code=413,
                    content={"detail": f"Payload too large. Max size is {self.max_upload_size} bytes."},
                )
        return await call_next(request)


class GlobalRateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(
        self,
        app,
        max_requests: int = 600,
        window_seconds: int = 60,
        auth_max_requests: int = 15,
        max_tracked_ips: int = 10_000,
    ):
        super().__init__(app)
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.auth_max_requests = auth_max_requests
        self.max_tracked_ips = max_tracked_ips
        self.auth_paths = {"/api/v1/auth/login", "/api/v1/auth/signup"}
        # Bounded OrderedDict prevents unbounded RAM growth under spoofed IPs
        self.request_records: OrderedDict[str, list[float]] = OrderedDict()
        self.auth_records: OrderedDict[str, list[float]] = OrderedDict()

    def _client_ip(self, request: Request) -> str:
        if os.getenv("TRUST_PROXY", "0") == "1":
            xff = request.headers.get("x-forwarded-for")
            if xff:
                return xff.split(",")[0].strip()
        return request.client.host if request.client else "unknown"

    def _check_bucket(
        self,
        store: OrderedDict[str, list[float]],
        key: str,
        limit: int,
        now: float,
    ) -> int:
        """Returns 0 if allowed, else retry-after seconds."""
        window_start = now - self.window_seconds
        timestamps = [t for t in store.get(key, []) if t > window_start]
        if len(timestamps) >= limit:
            store[key] = timestamps
            store.move_to_end(key)
            oldest = timestamps[0]
            return max(1, int(self.window_seconds - (now - oldest)) + 1)

        timestamps.append(now)
        store[key] = timestamps
        store.move_to_end(key)
        while len(store) > self.max_tracked_ips:
            store.popitem(last=False)
        return 0

    async def dispatch(self, request: Request, call_next):
        client_ip = self._client_ip(request)
        now = time.time()

        if request.method == "POST" and request.url.path in self.auth_paths:
            # Skip auth throttling during pytest unless explicitly testing rate limits
            import sys
            if "pytest" not in sys.modules or os.getenv("LEO_ENFORCE_TEST_RATE_LIMIT") == "1":
                retry_auth = self._check_bucket(self.auth_records, client_ip, self.auth_max_requests, now)
                if retry_auth > 0:
                    return JSONResponse(
                        status_code=429,
                        headers={"Retry-After": str(retry_auth)},
                        content={"detail": "Too Many Requests. Authentication rate limit exceeded."},
                    )

        retry_after = self._check_bucket(self.request_records, client_ip, self.max_requests, now)
        if retry_after > 0:
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(retry_after)},
                content={"detail": "Too Many Requests. Global rate limit exceeded."},
            )

        return await call_next(request)
