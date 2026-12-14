"""Automated route tests for Phase 3A donor authentication (/api/auth)."""

import logging
import os
import re
import sys
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import requests
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import OTP, Donor  # noqa: E402
from app.services.cookies import DONOR_COOKIE_NAME  # noqa: E402
from app.services.jwt_service import create_admin_token, create_donor_token  # noqa: E402
from app.services.otp import create_otp, expire_otp  # noqa: E402


def _mock_brevo_success(message_id: str = "<msg-1>") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 201
    resp.json.return_value = {"messageId": message_id}
    return resp


def _extract_otp_from_brevo_call(mock_post: MagicMock) -> str:
    payload = mock_post.call_args.kwargs["json"]
    match = re.search(r"\b(\d{6})\b", payload["textContent"])
    assert match is not None, "Expected 6-digit OTP in mocked Brevo email textContent"
    return match.group(1)


def _valid_registration_payload(**overrides) -> dict:
    payload = {
        "name": "Aarav Sharma",
        "email": "Aarav.Sharma@Example.com",
        "phone": "98765 43210",
        "city": "Delhi",
        "sex": "male",
        "dob": "1998-06-15",
        "weight_kg": 68,
        "blood_group": "B+",
        "consent": True,
        "website": "",
    }
    payload.update(overrides)
    return payload


@pytest.fixture()
def client():
    """Isolated Flask test client with in-memory DB unless TEST_DATABASE_URL is provided."""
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
            "FRONTEND_ORIGIN": "https://savepulse.vercel.app",
        },
    )

    if test_pg:
        with app.app_context():
            db.drop_all()
            db.create_all()
        with app.test_client() as test_client:
            yield test_client, app
        with app.app_context():
            db.session.remove()
            db.drop_all()
    else:
        mem_engine = sa.create_engine("sqlite:///:memory:")

        @sa.event.listens_for(mem_engine, "connect")
        def _enable_sqlite_fk(dbapi_conn, _conn_record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        with app.app_context():
            original_engine = db._app_engines[app][None]
            db._app_engines[app][None] = mem_engine
            db.metadata.create_all(mem_engine)
            try:
                with app.test_client() as test_client:
                    yield test_client, app
            finally:
                db.session.remove()
                db._app_engines[app][None] = original_engine
                mem_engine.dispose()


def test_successful_donor_registration_and_verification(client):
    test_client, app = client

    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
        res = test_client.post(
            "/api/auth?action=register",
            json=_valid_registration_payload(),
            headers={"Origin": "https://savepulse.vercel.app"},
        )

    assert res.status_code == 201
    body = res.get_json()
    assert body["email"] == "aarav.sharma@example.com"
    assert "code" not in body
    assert "devCode" not in body
    assert "token" not in body
    assert "Set-Cookie" not in res.headers

    otp_code = _extract_otp_from_brevo_call(mock_post)

    with app.app_context():
        donor = Donor.query.filter_by(email="aarav.sharma@example.com").one()
        assert donor.phone == "+919876543210"
        assert donor.email_verified is False
        otp_row = OTP.query.filter_by(email="aarav.sharma@example.com").one()
        assert otp_row.purpose == "register"
        assert otp_code not in otp_row.code_hash

    # Verify registration OTP -> sets HttpOnly cookie and marks email_verified = True
    verify_res = test_client.post(
        "/api/auth?action=verify",
        json={"email": "aarav.sharma@example.com", "code": otp_code},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert verify_res.status_code == 200
    vbody = verify_res.get_json()
    assert vbody["ok"] is True
    assert vbody["donor"]["email"] == "aarav.sharma@example.com"
    assert vbody["donor"]["email_verified"] is True
    assert "token" not in vbody

    cookie_hdr = verify_res.headers.get("Set-Cookie", "")
    assert f"{DONOR_COOKIE_NAME}=" in cookie_hdr
    assert "HttpOnly" in cookie_hdr

    with app.app_context():
        donor = Donor.query.filter_by(email="aarav.sharma@example.com").one()
        assert donor.email_verified is True


def test_duplicate_email_registration(client):
    test_client, app = client

    with app.app_context():
        donor = Donor(
            name="Verified Donor",
            email="verified@example.com",
            phone="+919876543210",
            city="Mumbai",
            sex="female",
            dob=date(1996, 2, 10),
            weight_kg=55,
            blood_group="O+",
            email_verified=True,
        )
        db.session.add(donor)
        db.session.commit()

    with patch("app.services.email_service.requests.post") as mock_post:
        res = test_client.post(
            "/api/auth?action=register",
            json=_valid_registration_payload(email="VERIFIED@example.com"),
        )
        mock_post.assert_not_called()

    assert res.status_code == 409
    body = res.get_json()
    assert body["login"] is True
    assert body["field"] == "email"


def test_invalid_registration_input(client):
    test_client, _ = client

    bad_cases = [
        (_valid_registration_payload(website="https://spam.invalid"), None),
        (_valid_registration_payload(name="A"), "name"),
        (_valid_registration_payload(email="not-an-email"), "email"),
        (_valid_registration_payload(phone="12345"), "phone"),
        (_valid_registration_payload(city="X"), "city"),
        (_valid_registration_payload(sex="unknown"), "sex"),
        (_valid_registration_payload(dob="2020-01-01"), "dob"),
        (_valid_registration_payload(weight_kg=10), "weight_kg"),
        (_valid_registration_payload(blood_group="Z+"), "blood_group"),
        (_valid_registration_payload(consent=False), "consent"),
    ]
    for payload, expected_field in bad_cases:
        res = test_client.post("/api/auth?action=register", json=payload)
        assert res.status_code == 400
        if expected_field:
            assert res.get_json().get("field") == expected_field


def test_registration_otp_email_delivery_failure(client):
    test_client, app = client

    with patch(
        "app.services.email_service.requests.post",
        side_effect=requests.Timeout("Brevo unreachable"),
    ):
        res = test_client.post(
            "/api/auth?action=register",
            json=_valid_registration_payload(email="failmail@example.com"),
        )

    assert res.status_code == 502
    assert "error" in res.get_json()
    assert "devCode" not in res.get_json()

    with app.app_context():
        assert Donor.query.filter_by(email="failmail@example.com").first() is None
        otp_row = OTP.query.filter_by(email="failmail@example.com").first()
        assert otp_row is None or otp_row.used_at is not None


def test_login_otp_flow_and_purpose_isolation(client):
    test_client, app = client

    with app.app_context():
        donor = Donor(
            name="Meera Iyer",
            email="meera@example.com",
            phone="+919811112222",
            city="Chennai",
            sex="female",
            dob=date(1995, 8, 20),
            weight_kg=58,
            blood_group="A+",
            email_verified=True,
        )
        db.session.add(donor)
        db.session.commit()
        # Plant a leftover registration OTP to confirm it cannot verify a login session
        _, old_reg_code = create_otp("meera@example.com", purpose="register", donor_id=donor.id)

    # Registration OTP must not authenticate a verified donor's login verification
    bad_purpose = test_client.post(
        "/api/auth?action=verify",
        json={"email": "meera@example.com", "code": old_reg_code},
    )
    assert bad_purpose.status_code == 400

    # Login endpoint sends login OTP and does NOT set cookie yet
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
        login_res = test_client.post(
            "/api/auth?action=login",
            json={"email": "Meera@Example.com"},
        )
    assert login_res.status_code == 200
    assert "Set-Cookie" not in login_res.headers
    login_code = _extract_otp_from_brevo_call(mock_post)

    verify_res = test_client.post(
        "/api/auth?action=verify",
        json={"email": "meera@example.com", "code": login_code},
    )
    assert verify_res.status_code == 200
    assert verify_res.get_json()["ok"] is True
    assert f"{DONOR_COOKIE_NAME}=" in verify_res.headers.get("Set-Cookie", "")


def test_unverified_donor_cannot_use_login_otp_to_verify_registration(client):
    test_client, app = client

    with app.app_context():
        donor = Donor(
            name="Unverified",
            email="unverified@example.com",
            phone="+919833334444",
            city="Pune",
            sex="other",
            dob=date(1999, 1, 5),
            weight_kg=62,
            blood_group="O-",
            email_verified=False,
        )
        db.session.add(donor)
        db.session.commit()
        _, login_code = create_otp("unverified@example.com", purpose="login", donor_id=donor.id)

    res = test_client.post(
        "/api/auth?action=verify",
        json={"email": "unverified@example.com", "code": login_code},
    )
    assert res.status_code == 400


def test_incorrect_expired_and_reused_otp(client):
    test_client, app = client

    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
        test_client.post(
            "/api/auth?action=register",
            json=_valid_registration_payload(email="otpchecks@example.com"),
        )
    code = _extract_otp_from_brevo_call(mock_post)

    # Incorrect OTP
    wrong_res = test_client.post(
        "/api/auth?action=verify",
        json={"email": "otpchecks@example.com", "code": "000000" if code != "000000" else "111111"},
    )
    assert wrong_res.status_code == 400
    assert "Set-Cookie" not in wrong_res.headers

    # Valid OTP succeeds once, reuse fails
    ok_res = test_client.post(
        "/api/auth?action=verify",
        json={"email": "otpchecks@example.com", "code": code},
    )
    assert ok_res.status_code == 200

    reuse_res = test_client.post(
        "/api/auth?action=verify",
        json={"email": "otpchecks@example.com", "code": code},
    )
    assert reuse_res.status_code == 400

    # Expired OTP fails
    with app.app_context():
        donor = Donor.query.filter_by(email="otpchecks@example.com").one()
        otp_row, fresh_code = create_otp("otpchecks@example.com", purpose="login", donor_id=donor.id)
        expire_otp(otp_row)

    exp_res = test_client.post(
        "/api/auth?action=verify",
        json={"email": "otpchecks@example.com", "code": fresh_code},
    )
    assert exp_res.status_code == 400


def test_login_unknown_or_unverified_donor(client):
    test_client, app = client

    with app.app_context():
        donor = Donor(
            name="Pending Verify",
            email="pending@example.com",
            phone="+919844445555",
            city="Jaipur",
            sex="male",
            dob=date(1994, 3, 12),
            weight_kg=70,
            blood_group="AB+",
            email_verified=False,
        )
        db.session.add(donor)
        db.session.commit()

    with patch("app.services.email_service.requests.post") as mock_post:
        r_unknown = test_client.post("/api/auth?action=login", json={"email": "nobody@example.com"})
        r_unverified = test_client.post("/api/auth?action=login", json={"email": "pending@example.com"})
        mock_post.assert_not_called()

    # Non-enumerating responses, no OTPs created, no cookies set
    assert r_unknown.status_code == 200
    assert r_unverified.status_code == 200
    assert "Set-Cookie" not in r_unknown.headers
    assert "Set-Cookie" not in r_unverified.headers

    with app.app_context():
        assert OTP.query.count() == 0

    assert (
        test_client.post(
            "/api/auth?action=verify", json={"email": "nobody@example.com", "code": "123456"}
        ).status_code
        == 401
    )
    assert (
        test_client.post(
            "/api/auth?action=verify", json={"email": "pending@example.com", "code": "123456"}
        ).status_code
        == 400
    )


def test_session_retrieval_invalid_expired_jwt_and_logout(client):
    test_client, app = client

    # Missing cookie -> 401
    assert test_client.get("/api/auth?action=me").status_code == 401

    with app.app_context():
        donor = Donor(
            name="Kiran Das",
            email="kiran@example.com",
            phone="+919855556666",
            city="Kolkata",
            sex="male",
            dob=date(1992, 11, 2),
            weight_kg=72,
            blood_group="B-",
            email_verified=True,
        )
        db.session.add(donor)
        db.session.commit()
        donor_id = donor.id
        valid_token = create_donor_token(donor_id)
        expired_token = create_donor_token(donor_id, expires_delta=timedelta(seconds=-5))
        admin_token = create_admin_token()

    # Valid cookie -> 200 with donor payload
    test_client.set_cookie(DONOR_COOKIE_NAME, valid_token)
    me_res = test_client.get("/api/auth?action=me")
    assert me_res.status_code == 200
    me_body = me_res.get_json()
    assert me_body["donor"]["id"] == donor_id
    assert me_body["donor"]["email"] == "kiran@example.com"
    assert "code_hash" not in me_body["donor"]

    # Logout clears cookie and invalidates session
    logout_res = test_client.post("/api/auth?action=logout", json={})
    assert logout_res.status_code == 200
    assert logout_res.get_json() == {"ok": True}
    assert f"{DONOR_COOKIE_NAME}=;" in logout_res.headers.get("Set-Cookie", "")
    assert "Max-Age=0" in logout_res.headers.get("Set-Cookie", "")
    assert test_client.get("/api/auth?action=me").status_code == 401

    # Expired, tampered, and admin tokens must be rejected
    for bad_tok in (expired_token, valid_token + "tamper", admin_token):
        test_client.set_cookie(DONOR_COOKIE_NAME, bad_tok)
        bad_res = test_client.get("/api/auth?action=me")
        assert bad_res.status_code == 401
        assert "Max-Age=0" in bad_res.headers.get("Set-Cookie", "")


def test_csrf_same_origin_protection(client):
    test_client, _ = client

    # Cross-origin POST must be blocked
    bad_origin = test_client.post(
        "/api/auth?action=logout",
        json={},
        headers={"Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    bad_referer = test_client.post(
        "/api/auth?action=login",
        json={"email": "a@example.com"},
        headers={"Referer": "https://evil.example/phish.html"},
    )
    assert bad_referer.status_code == 403

    # Non-JSON form submission must be rejected
    form_csrf = test_client.post("/api/auth?action=logout", data={"x": "1"})
    assert form_csrf.status_code == 415

    # Proxied Vercel origin must be allowed
    ok_origin = test_client.post(
        "/api/auth?action=logout",
        json={},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert ok_origin.status_code == 200


def test_otp_resend_for_signup_and_login_with_rate_limit_and_privacy(client):
    test_client, app = client

    # 1. Register unverified donor -> resend issues fresh register OTP & invalidates previous OTP
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
        reg_res = test_client.post(
            "/api/auth?action=register",
            json=_valid_registration_payload(email="ResendUser@Example.com"),
        )
        assert reg_res.status_code == 201
        first_code = _extract_otp_from_brevo_call(mock_post)

        # Purpose mismatch on unverified donor ("login") returns non-enumerating 200 without sending email
        mismatch_unverified = test_client.post(
            "/api/auth?action=resend",
            json={"email": "resenduser@example.com", "purpose": "login"},
        )
        assert mismatch_unverified.status_code == 200
        assert mock_post.call_count == 1

        # Unknown email returns identical non-enumerating 200 without sending email
        unknown_res = test_client.post(
            "/api/auth?action=resend",
            json={"email": "ghost@example.com", "purpose": "register"},
        )
        assert unknown_res.status_code == 200
        assert unknown_res.get_json()["message"] == mismatch_unverified.get_json()["message"]
        assert mock_post.call_count == 1

        # Legitimate signup resend generates a new register OTP and emails it
        resend_reg = test_client.post(
            "/api/auth?action=resend",
            json={"email": "resenduser@example.com", "purpose": "register"},
        )
        assert resend_reg.status_code == 200
        assert resend_reg.get_json()["message"] == unknown_res.get_json()["message"]
        assert mock_post.call_count == 2
        second_code = _extract_otp_from_brevo_call(mock_post)

    # First OTP was invalidated; second OTP verifies registration
    assert (
        test_client.post(
            "/api/auth?action=verify",
            json={"email": "resenduser@example.com", "code": first_code},
        ).status_code
        == 400
    )
    verify_res = test_client.post(
        "/api/auth?action=verify",
        json={"email": "resenduser@example.com", "code": second_code},
    )
    assert verify_res.status_code == 200
    assert verify_res.get_json()["donor"]["email_verified"] is True

    # 2. Verified donor resend: "register" purpose returns generic 200 without email; "login" resends OTP
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_login_post:
        assert (
            test_client.post(
                "/api/auth?action=resend",
                json={"email": "resenduser@example.com", "purpose": "register"},
            ).status_code
            == 200
        )
        mock_login_post.assert_not_called()

        resend_login = test_client.post(
            "/api/auth?action=resend",
            json={"email": "resenduser@example.com", "purpose": "login"},
        )
        assert resend_login.status_code == 200
        assert mock_login_post.call_count == 1
        login_code = _extract_otp_from_brevo_call(mock_login_post)

    assert (
        test_client.post(
            "/api/auth?action=verify",
            json={"email": "resenduser@example.com", "code": login_code},
        ).status_code
        == 200
    )

    # 3. Brevo delivery failure on resend returns 502 and invalidates generated OTP
    fail_resp = MagicMock()
    fail_resp.status_code = 500
    with patch("app.services.email_service.requests.post", return_value=fail_resp):
        fail_res = test_client.post(
            "/api/auth?action=resend",
            json={"email": "resenduser@example.com", "purpose": "login"},
        )
    assert fail_res.status_code == 502

    # 4. Rate limiting on resend blocks excessive requests (429) & bad inputs rejected
    assert (
        test_client.post(
            "/api/auth?action=resend",
            json={"email": "bad-email", "purpose": "login"},
        ).status_code
        == 400
    )
    assert (
        test_client.post(
            "/api/auth?action=resend",
            json={"email": "resenduser@example.com", "purpose": "admin"},
        ).status_code
        == 400
    )
    assert (
        test_client.post(
            "/api/auth?action=resend",
            json={"email": "resenduser@example.com", "purpose": "login"},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert test_client.post("/api/auth?action=resend", data="raw").status_code == 415

    # Exceed OTP_MAX_REQUESTS_PER_WINDOW (default 5) -> 429
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()):
        statuses = [
            test_client.post(
                "/api/auth?action=resend",
                json={"email": "resenduser@example.com", "purpose": "login"},
            ).status_code
            for _ in range(3)
        ]
    assert 429 in statuses


def test_donor_login_timing_logs_and_sensitive_data_redaction(client, caplog):
    test_client, app = client

    with app.app_context():
        donor = Donor(
            name="Sensitive Donor",
            email="sensitive.donor@example.com",
            phone="+919822223333",
            city="Mumbai",
            sex="female",
            dob=date(1994, 4, 12),
            weight_kg=56,
            blood_group="O+",
            email_verified=True,
        )
        db.session.add(donor)
        db.session.commit()
        existing_jwt = create_donor_token(donor.id)

    secret_auth_header = "Bearer super-secret-auth-token-value"
    caplog.clear()
    with caplog.at_level(logging.INFO):
        with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
            res = test_client.post(
                "/api/auth?action=login",
                json={
                    "email": "Sensitive.Donor@Example.com",
                    "password": "user-supplied-password-secret",
                },
                headers={
                    "Authorization": secret_auth_header,
                    "Cookie": f"{DONOR_COOKIE_NAME}={existing_jwt}",
                },
            )
            unknown_res = test_client.post(
                "/api/auth?action=login",
                json={"email": "unknown.person@example.com"},
            )
            bad_res = test_client.post(
                "/api/auth?action=login",
                json={"email": "not-an-email"},
            )

        with patch(
            "app.services.email_service.requests.post",
            side_effect=requests.Timeout("brevo stalled"),
        ):
            fail_res = test_client.post(
                "/api/auth?action=login",
                json={"email": "sensitive.donor@example.com"},
            )

    assert res.status_code == 200
    assert unknown_res.status_code == 200
    assert bad_res.status_code == 400
    assert fail_res.status_code == 502

    login_code = _extract_otp_from_brevo_call(mock_post)
    messages = [r.getMessage() for r in caplog.records]

    for step in ("donor_lookup", "rate_limit", "otp_create_commit", "brevo_email"):
        assert any(f"perf.donor_login.step step={step} elapsed_ms=" in m for m in messages)

    ok_summary = next(
        (m for m in messages if m.startswith("perf.donor_login.total outcome=ok status=200 ")),
        None,
    )
    assert ok_summary is not None
    match = re.search(
        r"donor_lookup_ms=(\d+\.\d+) rate_limit_ms=(\d+\.\d+) "
        r"otp_create_commit_ms=(\d+\.\d+) brevo_email_ms=(\d+\.\d+) total_ms=(\d+\.\d+)",
        ok_summary,
    )
    assert match is not None
    assert all(float(val) >= 0.0 for val in match.groups())

    assert any(
        m.startswith(
            "perf.donor_login.total outcome=ignored status=200 "
            "donor_lookup_ms="
        )
        and "rate_limit_ms=na otp_create_commit_ms=na brevo_email_ms=na" in m
        for m in messages
    )
    assert any(
        m.startswith("perf.donor_login.total outcome=invalid_email status=400 ") for m in messages
    )
    assert any(
        m.startswith("perf.donor_login.total outcome=email_failed status=502 ") for m in messages
    )
    assert any(
        "perf.brevo_post outcome=ok status=201 exc=none elapsed_ms=" in m for m in messages
    )
    assert any(
        "perf.brevo_post outcome=exception status=none exc=Timeout elapsed_ms=" in m
        for m in messages
    )

    combined_logs = caplog.text + "\n" + "\n".join(messages)
    for sensitive in (
        login_code,
        "sensitive.donor@example.com",
        "Sensitive.Donor@Example.com",
        "unknown.person@example.com",
        "not-an-email",
        "Sensitive Donor",
        "user-supplied-password-secret",
        "test-brevo-api-key",
        "super-secret-auth-header",
        secret_auth_header,
        existing_jwt,
        DONOR_COOKIE_NAME,
        "test-app-secret-key",
        "test-jwt-secret-key",
    ):
        assert sensitive not in combined_logs
