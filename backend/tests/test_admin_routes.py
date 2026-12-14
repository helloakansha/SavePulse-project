"""Automated tests for Phase 4A admin authentication, overview KPIs, and donor directory (/api/admin)."""

import logging
import os
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import (  # noqa: E402
    OTP,
    BloodRequest,
    Booking,
    CampRequest,
    Donation,
    DonationSlot,
    Donor,
)
from app.services.admin_auth import hash_admin_password  # noqa: E402
from app.services.cookies import ADMIN_COOKIE_NAME, DONOR_COOKIE_NAME  # noqa: E402
from app.services.eligibility import today_ist  # noqa: E402
from app.services.jwt_service import create_admin_token, create_donor_token  # noqa: E402

TEST_ADMIN_PASSWORD = "AdminTestPassword#2026"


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
            "COOKIE_SECURE": False,
            "COOKIE_SAMESITE": "Lax",
            "ADMIN_PASSWORD_HASH": hash_admin_password(TEST_ADMIN_PASSWORD),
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


def _create_donor(**overrides) -> Donor:
    data = {
        "name": "Priya Nair",
        "email": "priya@example.com",
        "phone": "+919876543210",
        "city": "Delhi",
        "sex": "female",
        "dob": date(1996, 5, 10),
        "weight_kg": 56,
        "blood_group": "B+",
        "available": True,
        "email_verified": True,
    }
    data.update(overrides)
    donor = Donor(**data)
    db.session.add(donor)
    db.session.commit()
    return donor


def test_admin_login_me_and_logout(client, caplog):
    test_client, app = client

    # Initially unauthenticated
    assert test_client.get("/api/admin?action=me").status_code == 401

    # Invalid password rejected cleanly without leaking password or hash
    with caplog.at_level(logging.WARNING):
        bad_res = test_client.post(
            "/api/admin?action=login",
            json={"password": "WrongPassword!"},
            headers={"Origin": "https://savepulse.vercel.app"},
        )
    assert bad_res.status_code == 401
    assert bad_res.get_json()["field"] == "password"
    assert "Set-Cookie" not in bad_res.headers
    logs_text = "\n".join(r.getMessage() for r in caplog.records)
    assert "WrongPassword!" not in logs_text
    assert TEST_ADMIN_PASSWORD not in logs_text

    # Empty/missing password -> 400
    assert test_client.post("/api/admin?action=login", json={"password": ""}).status_code == 400

    # Valid password -> 200 + HttpOnly sp_admin cookie (no JWT/hash in JSON)
    ok_res = test_client.post(
        "/api/admin?action=login",
        json={"password": TEST_ADMIN_PASSWORD},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert ok_res.status_code == 200
    body = ok_res.get_json()
    assert body == {"ok": True, "admin": True}
    assert "token" not in body

    cookie_hdr = ok_res.headers.get("Set-Cookie", "")
    assert f"{ADMIN_COOKIE_NAME}=" in cookie_hdr
    assert "HttpOnly" in cookie_hdr

    # Session check succeeds
    me_res = test_client.get("/api/admin?action=me")
    assert me_res.status_code == 200
    assert me_res.get_json() == {"admin": True}

    # Logout clears sp_admin cookie
    out_res = test_client.post(
        "/api/admin?action=logout",
        json={},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert out_res.status_code == 200
    assert out_res.get_json() == {"ok": True}
    assert f"{ADMIN_COOKIE_NAME}=;" in out_res.headers.get("Set-Cookie", "")
    assert "Max-Age=0" in out_res.headers.get("Set-Cookie", "")
    assert test_client.get("/api/admin?action=me").status_code == 401


def test_unconfigured_admin_and_no_public_admin_registration(client):
    test_client, app = client

    # No public admin registration
    assert test_client.post("/api/admin?action=register", json={"password": "x"}).status_code == 400

    # Missing/placeholder ADMIN_PASSWORD_HASH returns 503 instead of using a default password
    for bad_cfg in (None, "", "replace-with-werkzeug-password-hash"):
        app.config["ADMIN_PASSWORD_HASH"] = bad_cfg
        res = test_client.post("/api/admin?action=login", json={"password": TEST_ADMIN_PASSWORD})
        assert res.status_code == 503


def test_donor_jwt_and_missing_expired_admin_jwt_rejected(client):
    test_client, app = client

    with app.app_context():
        donor = _create_donor(email="norm@example.com")
        donor_tok = create_donor_token(donor.id)
        expired_admin_tok = create_admin_token(expires_delta=timedelta(seconds=-10))
        tampered_admin_tok = create_admin_token() + "tamper"

    # Missing admin cookie on all admin endpoints
    for action in ("me", "overview", "donors"):
        assert test_client.get(f"/api/admin?action={action}").status_code == 401

    # Valid donor cookie in sp_donor must NEVER grant admin access
    test_client.set_cookie(DONOR_COOKIE_NAME, donor_tok)
    for action in ("me", "overview", "donors"):
        assert test_client.get(f"/api/admin?action={action}").status_code == 401

    # Donor JWT placed inside sp_admin cookie must ALSO be rejected & cleared
    for action in ("me", "overview", "donors"):
        test_client.set_cookie(ADMIN_COOKIE_NAME, donor_tok)
        res = test_client.get(f"/api/admin?action={action}")
        assert res.status_code == 401
        assert "Max-Age=0" in res.headers.get("Set-Cookie", "")

    # Expired or tampered admin token rejected
    test_client.set_cookie(ADMIN_COOKIE_NAME, expired_admin_tok)
    assert test_client.get("/api/admin?action=overview").status_code == 401

    test_client.set_cookie(ADMIN_COOKIE_NAME, tampered_admin_tok)
    assert test_client.get("/api/admin?action=donors").status_code == 401


def test_admin_csrf_and_content_type_enforcement(client):
    test_client, _ = client

    assert (
        test_client.post(
            "/api/admin?action=login",
            json={"password": TEST_ADMIN_PASSWORD},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert (
        test_client.post(
            "/api/admin?action=logout",
            json={},
            headers={"Referer": "https://evil.example/admin"},
        ).status_code
        == 403
    )
    assert (
        test_client.post(
            "/api/admin?action=login",
            data={"password": TEST_ADMIN_PASSWORD},
        ).status_code
        == 415
    )


def test_admin_overview_statistics(client):
    test_client, app = client
    now = datetime.now(timezone.utc)

    with app.app_context():
        d1 = _create_donor(email="o1@example.com", blood_group="B+", city="Delhi")
        d2 = _create_donor(
            email="o2@example.com",
            blood_group="B+",
            city="delhi",
            created_at=now - timedelta(days=2),
        )
        d3 = _create_donor(
            email="o3@example.com",
            blood_group="O-",
            city="Mumbai",
            email_verified=False,
            created_at=now - timedelta(days=15),
        )
        slot = DonationSlot(
            place="AIIMS",
            kind="Blood bank",
            city="Delhi",
            starts_at=now + timedelta(days=2),
            capacity=10,
        )
        past_slot = DonationSlot(
            place="Past",
            kind="Camp",
            city="Delhi",
            starts_at=now - timedelta(days=2),
            capacity=10,
        )
        db.session.add_all([slot, past_slot])
        db.session.flush()

        db.session.add_all(
            [
                Booking(slot_id=slot.id, donor_id=d1.id, status="booked"),
                Booking(slot_id=past_slot.id, donor_id=d2.id, status="booked"),
                Donation(
                    donor_id=d1.id,
                    donated_on=today_ist() - timedelta(days=10),
                    units=Decimal("1.0"),
                    place="AIIMS",
                ),
                BloodRequest(
                    patient_name="P1",
                    blood_group="B+",
                    units=1,
                    hospital="H1",
                    city="Delhi",
                    urgency="urgent",
                    contact_name="C1",
                    contact_phone="+919800000001",
                    contact_email="c1@example.com",
                    status="pending",
                ),
                BloodRequest(
                    patient_name="P2",
                    blood_group="O+",
                    units=2,
                    hospital="H2",
                    city="Delhi",
                    urgency="critical",
                    contact_name="C2",
                    contact_phone="+919800000002",
                    contact_email="c2@example.com",
                    status="open",
                ),
                CampRequest(
                    org_name="Org 1",
                    contact_name="Host 1",
                    phone="+919800000003",
                    email="host1@example.com",
                    city="Delhi",
                    expected_donors=50,
                    status="new",
                ),
                CampRequest(
                    org_name="Org 2",
                    contact_name="Host 2",
                    phone="+919800000004",
                    email="host2@example.com",
                    city="Mumbai",
                    expected_donors=40,
                    status="scheduled",
                ),
            ]
        )
        db.session.commit()
        admin_tok = create_admin_token()

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)
    res = test_client.get("/api/admin?action=overview")
    assert res.status_code == 200
    body = res.get_json()

    assert body["email_ready"] is True
    assert body["donors"] == 3
    assert body["donors_week"] == 2
    assert body["donations"] == 1
    assert body["pending_requests"] == 1
    assert body["open_requests"] == 1
    assert body["upcoming_bookings"] == 1
    assert body["new_camps"] == 1
    assert body["groups"] == [
        {"blood_group": "B+", "n": 2},
        {"blood_group": "O-", "n": 1},
    ]
    assert body["cities"] == [
        {"city": "Delhi", "n": 2},
        {"city": "Mumbai", "n": 1},
    ]

    # When Brevo is placeholder, email_ready reports False
    app.config["BREVO_API_KEY"] = "replace-with-brevo-api-key"
    assert test_client.get("/api/admin?action=overview").get_json()["email_ready"] is False


def test_admin_donors_listing_search_pagination_and_privacy(client):
    test_client, app = client

    with app.app_context():
        d1 = _create_donor(
            name="Aarav Gupta",
            email="aarav@example.com",
            phone="+919811112222",
            city="Delhi",
            blood_group="B+",
            available=True,
            email_verified=True,
        )
        d2 = _create_donor(
            name="Meera Krishnan",
            email="meera@example.com",
            phone="+919833334444",
            city="Bengaluru",
            blood_group="O-",
            available=False,
            email_verified=True,
        )
        d3 = _create_donor(
            name="Unverified User",
            email="unv@example.com",
            phone="+919855556666",
            city="Pune",
            blood_group="AB+",
            available=True,
            email_verified=False,
        )
        last_day = today_ist() - timedelta(days=5)
        db.session.add(
            Donation(
                donor_id=d1.id,
                donated_on=last_day,
                units=Decimal("1.0"),
                place="AIIMS",
            )
        )
        db.session.add(
            OTP(
                donor_id=d1.id,
                email=d1.email,
                code_hash="hmac-sha256$salt$secret",
                purpose="login",
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            )
        )
        db.session.commit()
        admin_tok = create_admin_token()

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # Unfiltered listing + privacy checks
    res = test_client.get("/api/admin?action=donors")
    assert res.status_code == 200
    body = res.get_json()
    assert body["total"] == 3
    assert len(body["donors"]) == 3

    aarav_row = next(d for d in body["donors"] if d["email"] == "aarav@example.com")
    assert aarav_row["donations"] == 1
    assert aarav_row["last_donation"] == last_day.isoformat()
    assert "code_hash" not in aarav_row
    assert "otps" not in aarav_row
    assert "consent_at" not in aarav_row

    # Search by name, city, phone, blood_group
    assert [d["name"] for d in test_client.get("/api/admin?action=donors&search=Meera").get_json()["donors"]] == [
        "Meera Krishnan"
    ]
    assert [d["name"] for d in test_client.get("/api/admin?action=donors&search=985555").get_json()["donors"]] == [
        "Unverified User"
    ]
    assert [d["name"] for d in test_client.get("/api/admin?action=donors&search=O-").get_json()["donors"]] == [
        "Meera Krishnan"
    ]

    # SQL LIKE wildcard '%' must be escaped, not match all rows
    assert test_client.get("/api/admin?action=donors&search=%25").get_json()["donors"] == []

    # Pagination bounds & validation
    p1 = test_client.get("/api/admin?action=donors&limit=2&page=1").get_json()
    p2 = test_client.get("/api/admin?action=donors&limit=2&page=2").get_json()
    assert len(p1["donors"]) == 2
    assert len(p2["donors"]) == 1
    assert p1["total"] == 3

    assert test_client.get("/api/admin?action=donors&limit=500").status_code == 400
    assert test_client.get("/api/admin?action=donors&page=0").status_code == 400
    assert test_client.get("/api/admin?action=donors&search=" + ("x" * 101)).status_code == 400
