"""Regression tests verifying the 19-point SaaS security hardening fixes."""
import io
import os
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.datastructures import Headers
from starlette.datastructures import UploadFile

from backend.main import app
from backend.middleware.csrf import CSRFProtectionMiddleware
from backend.routing.adaptive_router import AdaptiveModelRouter
from backend.routers.auth import _get_jwt_secret, _verify_captcha
from backend.routers.policy import _validate_policy_upload
from backend.security.middlewares import GlobalRateLimitMiddleware, PayloadSizeLimitMiddleware


client = TestClient(app)


def test_cors_blocks_arbitrary_origin():
    resp = client.options(
        "/health",
        headers={
            "Origin": "https://evil.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert resp.headers.get("access-control-allow-origin") != "https://evil.example"
    assert resp.headers.get("access-control-allow-origin") != "*"


def test_security_headers_present():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.headers.get("x-content-type-options") == "nosniff"
    assert resp.headers.get("x-frame-options") == "DENY"
    assert resp.headers.get("x-xss-protection") == "0"
    assert resp.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
    assert "camera=()" in resp.headers.get("permissions-policy", "")
    assert resp.headers.get("cross-origin-opener-policy") == "same-origin"
    assert "frame-ancestors 'none'" in resp.headers.get("content-security-policy", "")


def test_https_redirect_and_hsts_in_production(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    resp = client.get(
        "/",
        headers={"X-Forwarded-Proto": "http", "Host": "api.leo.ai"},
        follow_redirects=False,
    )
    assert resp.status_code == 301
    assert resp.headers["location"].startswith("https://")

    resp_https = client.get("/", headers={"X-Forwarded-Proto": "https", "Host": "api.leo.ai"})
    assert "max-age=31536000" in resp_https.headers.get("strict-transport-security", "")


def test_payload_size_limit_rejects_bad_content_length():
    mini = FastAPI()
    mini.add_middleware(PayloadSizeLimitMiddleware, max_upload_size=10)

    @mini.post("/up")
    def up():
        return {"ok": True}

    c = TestClient(mini)
    assert c.post("/up", headers={"Content-Length": "not-a-number"}).status_code == 400
    assert c.post("/up", headers={"Content-Length": "-5"}).status_code == 400
    assert c.post("/up", content=b"x" * 20).status_code == 413


def test_auth_rate_limit_enforced_with_retry_after(monkeypatch):
    monkeypatch.setenv("LEO_ENFORCE_TEST_RATE_LIMIT", "1")
    mini = FastAPI()
    mini.add_middleware(GlobalRateLimitMiddleware, max_requests=100, auth_max_requests=2, max_tracked_ips=2)

    @mini.post("/api/v1/auth/login")
    def fake_login():
        return {"ok": True}

    c = TestClient(mini)
    assert c.post("/api/v1/auth/login").status_code == 200
    assert c.post("/api/v1/auth/login").status_code == 200
    blocked = c.post("/api/v1/auth/login")
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) >= 1


def test_csrf_fails_closed_for_cookie_sessions():
    mini = FastAPI()
    mini.add_middleware(CSRFProtectionMiddleware, secret_key="test-key", cookie_secure=False)

    @mini.post("/mutate")
    def mutate():
        return {"ok": True}

    c = TestClient(mini)
    c.cookies.set("leo.jwt", "some-jwt")
    c.cookies.set("csrf_token", "expected-token")
    assert c.post("/mutate").status_code == 403
    assert c.post("/mutate", headers={"X-CSRF-Token": "wrong"}).status_code == 403
    assert c.post("/mutate", headers={"X-CSRF-Token": "expected-token"}).status_code == 200


def test_jwt_secret_no_hardcoded_fallback_in_prod(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.delenv("JWT_SECRET", raising=False)
    with pytest.raises(HTTPException) as exc:
        _get_jwt_secret()
    assert exc.value.status_code == 500


def test_captcha_fails_closed_when_required(monkeypatch):
    monkeypatch.setenv("REQUIRE_CAPTCHA", "1")
    monkeypatch.delenv("TURNSTILE_SECRET_KEY", raising=False)
    with pytest.raises(HTTPException) as exc:
        _verify_captcha(None, "127.0.0.1")
    assert exc.value.status_code == 500

    monkeypatch.setenv("TURNSTILE_SECRET_KEY", "dummy-secret")
    with pytest.raises(HTTPException) as exc2:
        _verify_captcha("", "127.0.0.1")
    assert exc2.value.status_code == 400


def test_signup_validates_email_and_password():
    assert client.post("/api/v1/auth/signup", json={"email": "not-an-email", "password": "ValidPassword123!"}).status_code == 400
    assert client.post("/api/v1/auth/signup", json={"email": "ok@example.com", "password": "short"}).status_code == 400


def test_policy_upload_validation_blocks_dangerous_files():
    def make_upload(name: str, ctype: str = "text/plain") -> UploadFile:
        return UploadFile(filename=name, file=io.BytesIO(b"x"), headers=Headers({"content-type": ctype}))

    with pytest.raises(HTTPException):
        _validate_policy_upload(make_upload("malware.exe", "application/octet-stream"), b"MZ\x90\x00")
    with pytest.raises(HTTPException):
        _validate_policy_upload(make_upload("disguised.txt"), b"MZ\x90\x00")
    with pytest.raises(HTTPException):
        _validate_policy_upload(make_upload("bad.pdf", "application/pdf"), b"not-a-pdf")
    with pytest.raises(HTTPException):
        _validate_policy_upload(make_upload("nulls.txt"), b"abc\x00def")
    assert _validate_policy_upload(make_upload("../../etc/policy.txt"), b"Safe text") == "policy.txt"


def test_adaptive_router_uses_safe_ast_no_eval():
    r = AdaptiveModelRouter()
    ok, val = r._check_calculator("2 + 3 * 4")
    assert ok is True and val == "14"
    ok_bad, _ = r._check_calculator("__import__('os').system('echo pwn')")
    assert ok_bad is False


def test_devops_redacts_secrets_and_logs_actor():
    resp = client.get("/api/v1/devops/status")
    assert resp.status_code == 200
    data = resp.json()
    assert data["stripe_signature_checking"] is True
    assert data["pagerduty_integration_key"] != "pd_key_v13_active"

    c_resp = client.post("/api/v1/devops/canary?weight=25")
    assert c_resp.status_code == 200
    log_resp = client.get("/api/v1/devops/audit_log")
    assert log_resp.status_code == 200
    assert any(entry.get("action") == "CANARY_WEIGHT_ADJUST" and entry.get("actor") for entry in log_resp.json())


def test_production_rejects_unauthenticated_memory_and_security_audit(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    assert client.get("/api/v1/memory").status_code == 401
    assert client.get("/api/v1/leo/security/audit").status_code == 401
    assert client.post("/api/v1/leo/memory/decay").status_code == 401
