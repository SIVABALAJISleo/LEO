"""CSRF Protection Middleware configuration for FastAPI."""
import os
import secrets
from fastapi import FastAPI, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse


class CSRFProtectionMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, secret_key: str, cookie_secure: bool = False):
        super().__init__(app)
        self.secret_key = secret_key
        self.cookie_secure = cookie_secure
        self.safe_methods = {"GET", "HEAD", "OPTIONS", "TRACE"}
        self.exempt_paths = {
            "/api/v1/auth/login",
            "/api/v1/auth/signup",
            "/api/v1/billing/webhook",
        }

    async def dispatch(self, request: Request, call_next):
        if request.method in self.safe_methods:
            response = await call_next(request)
            if "csrf_token" not in request.cookies:
                token = secrets.token_hex(32)
                response.set_cookie(
                    "csrf_token",
                    token,
                    secure=self.cookie_secure,
                    httponly=False,
                    samesite="lax",
                )
            return response

        # Bearer-token API clients and signed webhooks are not vulnerable to ambient-cookie CSRF
        if request.headers.get("Authorization") or request.url.path in self.exempt_paths:
            return await call_next(request)

        # Fail closed when a session cookie is sent without a valid matching CSRF header
        if request.cookies.get("leo.jwt"):
            csrf_cookie = request.cookies.get("csrf_token")
            csrf_header = request.headers.get("X-CSRF-Token")
            if not (csrf_cookie and csrf_header and secrets.compare_digest(csrf_cookie, csrf_header)):
                return JSONResponse(
                    status_code=403,
                    content={"detail": "CSRF validation failed."},
                )

        return await call_next(request)


def setup_csrf_protection(app: FastAPI) -> None:
    """Add CSRF protection middleware to FastAPI application."""
    is_production = os.getenv("APP_ENV", "dev").lower() in ("prod", "production")
    secret_key = os.getenv("SECRET_KEY")
    if is_production and not secret_key:
        raise RuntimeError("CRITICAL SECURITY ERROR: SECRET_KEY is required in production for CSRF protection.")
    if not secret_key:
        secret_key = secrets.token_hex(32)

    app.add_middleware(
        CSRFProtectionMiddleware,
        secret_key=secret_key,
        cookie_secure=is_production,
    )
