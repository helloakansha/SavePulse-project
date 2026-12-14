"""Automated tests for Phase 2B auth, OTP, JWT, cookies, and Brevo email utilities."""

import json
import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import jwt
import pytest
import requests
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import OTP, Donor  # noqa: E402
from app.services.admin_auth import hash_admin_password, verify_admin_password  # noqa: E402
from app.services.cookies import (  # noqa: E402
    ADMIN_COOKIE_NAME,
    DONOR_COOKIE_NAME,
    clear_admin_cookie,
    clear_donor_cookie,
    get_admin_token_from_request,
    get_donor_token_from_request,
    set_admin_cookie,
    set_donor_cookie,
)
from app.services.email_service import (  # noqa: E402
    BREVO_API_URL,
    is_email_configured,
    render_blood_request_email,
    render_otp_email,
    send_blood_request_email,
    send_otp_email,
)
from app.services.jwt_service import (  # noqa: E402
    TokenError,
    create_admin_token,
    create_donor_token,
    decode_token,
    verify_admin_token,
    verify_donor_token,
)
from app.services.otp import (  # noqa: E402
    create_otp,
    expire_otp,
    generate_otp_code,
    hash_otp,
    invalidate_otps,
    verify_otp,
    verify_otp_hash,
)


@pytest.fixture()
def app_ctx():
    """Create an isolated Flask app context without touching production DB or sending emails."""
    test_pg = os.environ.get("TEST_DATABASE_URL")
    app = create_app(
        "testing",
        {
            "SQLALCHEMY_DATABASE_URI": test_pg or "postgresql://test:test@127.0.0.1:59999/test_only",
            "SECRET_KEY": "test-app-secret-key-32-bytes-minimum-padding",
            "JWT_SECRET_KEY": "test-jwt-secret-key-32-bytes-minimum-padding",
            "JWT_ACCESS_EXPIRES": timedelta(days=7),
            "OTP_EXPIRY_MINUTES": 10,
            "COOKIE_SECURE": False,
            "COOKIE_SAMESITE": "Lax",
            "BREVO_API_KEY": "test-brevo-api-key",
            "BREVO_SENDER_EMAIL": "alerts@savepulse.test",
            "BREVO_SENDER_NAME": "SavePulse Test",
            "FRONTEND_ORIGIN": "https://savepulse.example",
        },
    )

    with app.app_context():
        if test_pg:
            db.drop_all()
            db.create_all()
            yield app
            db.session.remove()
            db.drop_all()
        else:
            mem_engine = sa.create_engine("sqlite:///:memory:")

            @sa.event.listens_for(mem_engine, "connect")
            def _enable_sqlite_fk(dbapi_conn, _conn_record):
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

            original_engine = db._app_engines[app][None]
            db._app_engines[app][None] = mem_engine
            db.metadata.create_all(mem_engine)
            try:
                yield app
            finally:
                db.session.remove()
                db._app_engines[app][None] = original_engine
                mem_engine.dispose()


def _create_test_donor(email: str = "donor@example.com") -> Donor:
    donor = Donor(
        name="Priya Nair",
        email=email,
        phone="+919876543210",
        city="Delhi",
        sex="female",
        dob=date(1997, 4, 10),
        weight_kg=55,
        blood_group="B+",
    )
    db.session.add(donor)
    db.session.commit()
    return donor


# ---------------- OTP TESTS ----------------


def test_otp_generation_and_peppered_hashing(app_ctx):
    codes = {generate_otp_code() for _ in range(15)}
    for code in codes:
        assert len(code) == 6
        assert code.isdigit()
    assert len(codes) > 1

    h1 = hash_otp("123456", "User@Example.com", purpose="register")
    h2 = hash_otp("123456", "user@example.com", purpose="register")
    assert "123456" not in h1
    assert h1.startswith("hmac-sha256$")
    assert h1 != h2  # unique per-record random salt
    assert verify_otp_hash("123456", "user@example.com", "register", h1) is True
    assert verify_otp_hash("654321", "user@example.com", "register", h1) is False
    assert verify_otp_hash("123456", "other@example.com", "register", h1) is False
    assert verify_otp_hash("123456", "user@example.com", "login", h1) is False

    # Pepper must affect the hash
    original_secret = app_ctx.config["SECRET_KEY"]
    app_ctx.config["SECRET_KEY"] = "different-pepper"
    assert verify_otp_hash("123456", "user@example.com", "register", h1) is False
    app_ctx.config["SECRET_KEY"] = original_secret


def test_otp_create_verify_and_single_use(app_ctx):
    donor = _create_test_donor("asha@example.com")
    record, code = create_otp(email="Asha@Example.com", purpose="register", donor_id=donor.id)

    assert record.id is not None
    assert record.email == "asha@example.com"
    assert record.code_hash != code
    assert code not in record.code_hash
    assert record.used_at is None

    # Frontend verify endpoint calls verify without passing purpose (supports resend-to-login)
    res = verify_otp(email="asha@example.com", code=code)
    assert res.ok is True
    assert res.reason == "verified"
    assert res.donor_id == donor.id

    # Reusing the same OTP must be blocked
    reuse = verify_otp(email="asha@example.com", code=code)
    assert reuse.ok is False
    assert reuse.reason == "used"


def test_otp_expiry_and_invalidate(app_ctx):
    record, code = create_otp(email="expire@example.com", purpose="login")
    expire_otp(record)

    expired_res = verify_otp(email="expire@example.com", code=code)
    assert expired_res.ok is False
    assert expired_res.reason == "expired"

    # Creating a new OTP invalidates older unused OTPs; explicit invalidate_otps works too
    _, code_a = create_otp(email="multi@example.com", purpose="register")
    _, code_b = create_otp(email="multi@example.com", purpose="login")
    assert verify_otp(email="multi@example.com", code=code_a, purpose="register").reason == "used"

    invalidate_otps("multi@example.com")
    assert verify_otp(email="multi@example.com", code=code_b).reason == "used"


def test_otp_attempt_limits(app_ctx):
    _, code = create_otp(email="brute@example.com", purpose="login")

    r1 = verify_otp(email="brute@example.com", code="000000", max_attempts=3)
    assert r1.ok is False
    assert r1.reason == "invalid_code"
    assert r1.attempts_remaining == 2

    r2 = verify_otp(email="brute@example.com", code="bad", max_attempts=3)
    assert r2.ok is False
    assert r2.reason == "invalid_code"
    assert r2.attempts_remaining == 1

    r3 = verify_otp(email="brute@example.com", code="111111", max_attempts=3)
    assert r3.ok is False
    assert r3.reason == "max_attempts"
    assert r3.attempts_remaining == 0

    # Even the valid code must now fail after max attempts
    r4 = verify_otp(email="brute@example.com", code=code, max_attempts=3)
    assert r4.ok is False
    assert r4.reason in {"used", "max_attempts"}


# ---------------- JWT TESTS ----------------


def test_jwt_create_verify_and_claims(app_ctx):
    token = create_donor_token(42)
    claims = decode_token(token, expected_role="donor")
    assert claims["sub"] == "42"
    assert claims["role"] == "donor"
    assert claims["type"] == "access"
    assert claims["iss"] == "savepulse-api"
    assert isinstance(claims["iat"], int)
    assert isinstance(claims["exp"], int)
    assert claims["exp"] > claims["iat"]
    assert verify_donor_token(token) == 42

    # Admin token must not satisfy donor role and vice versa
    admin_tok = create_admin_token()
    assert verify_admin_token(admin_tok)["role"] == "admin"
    with pytest.raises(TokenError):
        verify_donor_token(admin_tok)
    with pytest.raises(TokenError):
        verify_admin_token(token)


def test_jwt_expiration_tampering_and_invalid_signature(app_ctx):
    expired = create_donor_token(7, expires_delta=timedelta(seconds=-10))
    with pytest.raises(TokenError):
        verify_donor_token(expired)

    valid = create_donor_token(7)
    header, payload, sig = valid.split(".")
    tampered_sig = sig[:-1] + ("A" if sig[-1] != "A" else "B")
    with pytest.raises(TokenError):
        verify_donor_token(f"{header}.{payload}.{tampered_sig}")

    wrong_secret = jwt.encode(
        {
            "sub": "7",
            "role": "donor",
            "type": "access",
            "iss": "savepulse-api",
            "iat": int(datetime.now(timezone.utc).timestamp()),
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()),
            "jti": "abc",
        },
        "completely-wrong-secret-key-at-least-32-bytes",
        algorithm="HS256",
    )
    with pytest.raises(TokenError):
        verify_donor_token(wrong_secret)

    with pytest.raises(TokenError):
        verify_donor_token("not.a.jwt")


# ---------------- ADMIN PASSWORD TESTS ----------------


def test_admin_password_hashing_and_verification(app_ctx):
    hashed = hash_admin_password("CorrectHorseBatteryStaple!")
    assert hashed != "CorrectHorseBatteryStaple!"
    assert "$" in hashed

    assert verify_admin_password("CorrectHorseBatteryStaple!", stored_hash=hashed) is True
    assert verify_admin_password("wrong-password", stored_hash=hashed) is False

    # Config-backed verification
    app_ctx.config["ADMIN_PASSWORD_HASH"] = hashed
    assert verify_admin_password("CorrectHorseBatteryStaple!") is True

    # Missing, placeholder, or corrupted hashes must return False safely
    for bad_hash in (None, "", "replace-with-werkzeug-password-hash", "plaintext", "scrypt$broken"):
        app_ctx.config["ADMIN_PASSWORD_HASH"] = bad_hash
        assert verify_admin_password("anything") is False

    with pytest.raises(ValueError):
        hash_admin_password("   ")


# ---------------- BREVO EMAIL TESTS ----------------


def test_email_templates_escape_html_and_omit_patient_pii(app_ctx):
    subj_reg, html_reg, text_reg = render_otp_email("482910", purpose="register")
    assert "482910" in subj_reg and "482910" in html_reg and "482910" in text_reg
    assert "10 minutes" in html_reg

    subj_log, html_log, _ = render_otp_email("771234", purpose="login")
    assert "login" in subj_log.lower()
    assert "771234" in html_log

    subj_req, html_req, text_req = render_blood_request_email(
        blood_group="B+",
        units=2,
        hospital="<script>alert(1)</script> City Hospital",
        city="Delhi",
        urgency="critical",
        needed_by="2026-12-20",
        ref_code="BR-00012",
        donor_name="Priya",
    )
    assert "B+" in subj_req
    assert "<script>" not in html_req
    assert "&lt;script&gt;" in html_req
    assert "https://savepulse.example/account#requests" in html_req
    assert "https://savepulse.example/account#requests" in text_req


def test_brevo_send_success_and_error_handling(app_ctx, caplog):
    assert is_email_configured() is True

    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = {"messageId": "<brevo-msg-123>"}

    with patch("app.services.email_service.requests.post", return_value=mock_resp) as mock_post:
        result = send_otp_email("donor@example.com", "918273", purpose="register", to_name="Priya")

    assert result.sent is True
    assert result.status_code == 201
    assert result.message_id == "<brevo-msg-123>"

    _, kwargs = mock_post.call_args
    assert mock_post.call_args.args[0] == BREVO_API_URL
    assert kwargs["headers"]["api-key"] == "test-brevo-api-key"
    assert kwargs["timeout"] == (3.05, 10.0)
    assert kwargs["json"]["sender"]["email"] == "alerts@savepulse.test"
    assert kwargs["json"]["to"] == [{"email": "donor@example.com", "name": "Priya"}]
    assert "918273" in kwargs["json"]["htmlContent"]

    # Non-2xx response must report failure and never leak OTP, API key, or recipient email
    caplog.clear()
    with caplog.at_level(logging.ERROR):
        bad_resp = MagicMock()
        bad_resp.status_code = 401
        with patch("app.services.email_service.requests.post", return_value=bad_resp):
            fail_res = send_otp_email("secret-user@example.com", "654987", purpose="login")
        assert fail_res.sent is False
        assert fail_res.status_code == 401

    # Network error must report failure and never leak OTP, API key, or recipient email
    with caplog.at_level(logging.ERROR):
        with patch(
            "app.services.email_service.requests.post",
            side_effect=requests.Timeout("timed out"),
        ):
            net_res = send_blood_request_email(
                to_email="secret-user@example.com",
                blood_group="O-",
                units=1,
                hospital="AIIMS",
                city="Delhi",
                urgency="critical",
            )
        assert net_res.sent is False

    all_logs = "\n".join(r.getMessage() for r in caplog.records)
    for sensitive in ("test-brevo-api-key", "654987", "secret-user@example.com"):
        assert sensitive not in all_logs

    # Missing config must not pretend an email was delivered
    app_ctx.config["BREVO_API_KEY"] = "replace-with-brevo-api-key"
    assert is_email_configured() is False
    with patch("app.services.email_service.requests.post") as uncalled_post:
        unconf_res = send_otp_email("donor@example.com", "112233", purpose="login")
        assert unconf_res.sent is False
        uncalled_post.assert_not_called()


def test_send_email_timing_logs_omit_sensitive_data(app_ctx, caplog):
    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = {"messageId": "<brevo-timing-1>"}

    caplog.clear()
    with caplog.at_level(logging.INFO):
        with patch("app.services.email_service.requests.post", return_value=mock_resp):
            ok_res = send_otp_email(
                "secret-donor@example.com",
                "849201",
                purpose="login",
                to_name="Rohan",
            )
        assert ok_res.sent is True

        bad_resp = MagicMock()
        bad_resp.status_code = 503
        with patch("app.services.email_service.requests.post", return_value=bad_resp):
            http_err_res = send_otp_email(
                "secret-donor@example.com",
                "314159",
                purpose="login",
                to_name="Rohan",
            )
        assert http_err_res.sent is False

        with patch(
            "app.services.email_service.requests.post",
            side_effect=requests.Timeout("slow brevo"),
        ):
            exc_res = send_otp_email(
                "secret-donor@example.com",
                "271828",
                purpose="login",
                to_name="Rohan",
            )
        assert exc_res.sent is False

    messages = [r.getMessage() for r in caplog.records]
    perf_logs = [m for m in messages if m.startswith("perf.brevo_post ")]
    assert len(perf_logs) == 3
    assert any("outcome=ok status=201 exc=none elapsed_ms=" in m for m in perf_logs)
    assert any("outcome=http_error status=503 exc=none elapsed_ms=" in m for m in perf_logs)
    assert any("outcome=exception status=none exc=Timeout elapsed_ms=" in m for m in perf_logs)
    assert any("Brevo email rejected with HTTP 503 elapsed_ms=" in m for m in messages)
    assert any("Brevo email request failed (Timeout) elapsed_ms=" in m for m in messages)

    combined_logs = caplog.text + "\n" + "\n".join(messages)
    for sensitive in (
        "secret-donor@example.com",
        "Rohan",
        "849201",
        "314159",
        "271828",
        "test-brevo-api-key",
        "test-app-secret-key",
        "test-jwt-secret-key",
    ):
        assert sensitive not in combined_logs


# ---------------- COOKIE TESTS ----------------


def test_auth_cookie_set_clear_and_read(app_ctx):
    app_ctx.config["COOKIE_SECURE"] = True
    app_ctx.config["COOKIE_SAMESITE"] = "Strict"
    app_ctx.config["JWT_ACCESS_EXPIRES"] = timedelta(days=3)

    resp = app_ctx.make_response(json.dumps({"ok": True}))
    set_donor_cookie(resp, "donor.jwt.token")
    set_admin_cookie(resp, "admin.jwt.token")

    headers = resp.headers.getlist("Set-Cookie")
    assert len(headers) == 2

    donor_cookie = next(h for h in headers if h.startswith(f"{DONOR_COOKIE_NAME}="))
    assert "HttpOnly" in donor_cookie
    assert "Secure" in donor_cookie
    assert "SameSite=Strict" in donor_cookie
    assert "Path=/" in donor_cookie
    assert f"Max-Age={3 * 24 * 3600}" in donor_cookie

    admin_cookie = next(h for h in headers if h.startswith(f"{ADMIN_COOKIE_NAME}="))
    assert "HttpOnly" in admin_cookie
    assert "Secure" in admin_cookie

    # Clearing cookies emits deletion headers with Max-Age=0
    logout_resp = app_ctx.make_response(json.dumps({"ok": True}))
    clear_donor_cookie(logout_resp)
    clear_admin_cookie(logout_resp)
    clear_headers = logout_resp.headers.getlist("Set-Cookie")
    assert any(h.startswith(f"{DONOR_COOKIE_NAME}=;") and "Max-Age=0" in h for h in clear_headers)
    assert any(h.startswith(f"{ADMIN_COOKIE_NAME}=;") and "Max-Age=0" in h for h in clear_headers)

    # Reading cookies from incoming request
    with app_ctx.test_request_context(
        "/",
        headers={"Cookie": f"{DONOR_COOKIE_NAME}=abc.def.ghi; {ADMIN_COOKIE_NAME}=xyz.123.456"},
    ):
        assert get_donor_token_from_request() == "abc.def.ghi"
        assert get_admin_token_from_request() == "xyz.123.456"


def test_brevo_custom_connect_and_read_timeouts(app_ctx):
    app_ctx.config["BREVO_CONNECT_TIMEOUT_SECONDS"] = 2.5
    app_ctx.config["BREVO_READ_TIMEOUT_SECONDS"] = 12.0
    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = {"messageId": "<brevo-timeout-1>"}

    with patch("app.services.email_service.requests.post", return_value=mock_resp) as mock_post:
        res = send_otp_email("donor@example.com", "918273", purpose="login")

    assert res.sent is True
    assert mock_post.call_args.kwargs["timeout"] == (2.5, 12.0)

    app_ctx.config["BREVO_TIMEOUT_SECONDS"] = 8.0
    with patch("app.services.email_service.requests.post", return_value=mock_resp) as mock_post_legacy:
        res2 = send_otp_email("donor@example.com", "918273", purpose="login")

    assert res2.sent is True
    assert mock_post_legacy.call_args.kwargs["timeout"] == (2.5, 8.0)
