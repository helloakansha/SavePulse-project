"""Automated tests for Phase 4D donation PDF certificates and admin CSV exports."""

import base64
import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import io
import os
from pathlib import Path
import re
import sys
import zlib

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.models import (  # noqa: E402
    BloodRequest,
    Booking,
    CampRequest,
    Donation,
    DonationSlot,
    Donor,
    DonorResponse,
    OTP,
)
from app.services.admin_auth import hash_admin_password  # noqa: E402
from app.services.cookies import ADMIN_COOKIE_NAME, DONOR_COOKIE_NAME  # noqa: E402
from app.services.eligibility import today_ist  # noqa: E402
from app.services.exports import ALLOWED_EXPORT_TYPES, sanitize_csv_cell  # noqa: E402
from app.services.jwt_service import create_admin_token, create_donor_token  # noqa: E402

TEST_ADMIN_PASSWORD = "ControlRoom-Secret-2026!"


def _extract_pdf_text_tokens(pdf_bytes: bytes) -> str:
    """Decode ASCII85 + FlateDecode PDF content streams so tests can verify rendered text."""
    parts = [pdf_bytes.decode("latin-1", errors="replace")]
    for match in re.finditer(rb"stream\r?\n(.*?)\r?\n?endstream", pdf_bytes, flags=re.DOTALL):
        raw_stream = match.group(1).strip()
        decoded = raw_stream
        if decoded.endswith(b"~>"):
            a85_input = decoded if decoded.startswith(b"<~") else b"<~" + decoded
            decoded = base64.a85decode(a85_input, adobe=True)
        try:
            decompressed = zlib.decompress(decoded)
            parts.append(decompressed.decode("latin-1", errors="replace"))
        except zlib.error:
            parts.append(raw_stream.decode("latin-1", errors="replace"))
    return "\n".join(parts)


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
            "ADMIN_PASSWORD_HASH": hash_admin_password(TEST_ADMIN_PASSWORD),
            "JWT_ACCESS_EXPIRES": timedelta(days=7),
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


def _create_donor(**overrides) -> Donor:
    data = {
        "name": "Ananya Iyer",
        "email": "ananya@example.com",
        "phone": "+919876543210",
        "city": "Chennai",
        "sex": "female",
        "dob": date(1996, 8, 12),
        "weight_kg": 58,
        "blood_group": "O-",
        "available": True,
        "email_verified": True,
    }
    data.update(overrides)
    donor = Donor(**data)
    db.session.add(donor)
    db.session.commit()
    return donor


# ---------------- DONATION CERTIFICATES ----------------


def test_certificate_pdf_generation_content_and_headers(client):
    test_client, app = client

    with app.app_context():
        donor = _create_donor(
            name="Riya <script>alert(1)</script> Nair",
            email="secret.riya@example.com",
            phone="+919811122233",
        )
        don = Donation(
            donor_id=donor.id,
            donated_on=date(2026, 11, 20),
            units=Decimal("1.5"),
            place="Apollo Blood Bank, Chennai",
            certificate_code="CERT-99AABB1122",
        )
        db.session.add(don)
        db.session.commit()

        don_id = don.id
        donor_code = donor.code
        tok = create_donor_token(donor.id)

    test_client.set_cookie(DONOR_COOKIE_NAME, tok)
    res = test_client.get(f"/api/certificate?id={don_id}")

    assert res.status_code == 200
    assert res.mimetype == "application/pdf"
    assert res.headers.get("X-Content-Type-Options") == "nosniff"
    assert res.headers.get("Cache-Control") == "no-store"
    assert (
        res.headers.get("Content-Disposition")
        == 'attachment; filename="SavePulse-Certificate-CERT-99AABB1122.pdf"'
    )
    assert res.data.startswith(b"%PDF-")

    extracted = _extract_pdf_text_tokens(res.data)
    # Real database content & honest disclaimer present
    assert donor_code in extracted
    assert "CERT-99AABB1122" in extracted
    assert "O-" in extracted
    assert "20 November 2026" in extracted
    assert "1.5 units" in extracted
    assert "Apollo Blood Bank, Chennai" in extracted
    assert "not an official medical or government" in extracted
    # Internal IDs and unnecessary PII excluded from generated PDF
    assert "secret.riya@example.com" not in extracted
    assert "9811122233" not in extracted
    assert "1996-08-12" not in extracted
    # Method enforcement
    assert test_client.post(f"/api/certificate?id={don_id}").status_code == 405


def test_certificate_auth_ownership_and_booking_without_donation(client):
    test_client, app = client

    with app.app_context():
        donor_a = _create_donor(email="cert_a@example.com", code="SP-CERTAAAA")
        donor_b = _create_donor(email="cert_b@example.com", code="SP-CERTBBBB")
        slot = DonationSlot(
            place="Red Cross",
            kind="Blood bank",
            city="Delhi",
            starts_at=datetime.now(timezone.utc) + timedelta(days=2),
            capacity=5,
            active=True,
        )
        db.session.add(slot)
        db.session.flush()

        # Booking with NO Donation record
        bk_no_don = Booking(slot_id=slot.id, donor_id=donor_a.id, status="booked")
        don_a = Donation(
            donor_id=donor_a.id,
            donated_on=today_ist() - timedelta(days=3),
            units=Decimal("1.0"),
            place="AIIMS Delhi",
            certificate_code="CERT-DONORA1",
        )
        db.session.add_all([bk_no_don, don_a])
        db.session.commit()

        don_a_id = don_a.id
        bk_only_id = bk_no_don.id
        tok_a = create_donor_token(donor_a.id)
        tok_b = create_donor_token(donor_b.id)
        admin_tok = create_admin_token()

    # Unauthenticated & admin token in donor cookie rejected
    assert test_client.get(f"/api/certificate?id={don_a_id}").status_code == 401
    test_client.set_cookie(DONOR_COOKIE_NAME, admin_tok)
    assert test_client.get(f"/api/certificate?id={don_a_id}").status_code == 401

    # Missing & invalid donation IDs rejected
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_a)
    for bad_qs in ("", "?id=", "?id=abc", "?id=0", "?id=-7"):
        assert test_client.get(f"/api/certificate{bad_qs}").status_code == 400
    assert test_client.get("/api/certificate?id=999999").status_code == 404

    # Booking without Donation record does NOT generate a certificate
    with app.app_context():
        # Ensure bk_only_id doesn't match any Donation id
        if db.session.get(Donation, bk_only_id) is None:
            assert test_client.get(f"/api/certificate?id={bk_only_id}").status_code == 404

    # Another donor cannot download Donor A's certificate
    test_client.set_cookie(DONOR_COOKIE_NAME, tok_b)
    assert test_client.get(f"/api/certificate?id={don_a_id}").status_code == 404
    with app.app_context():
        assert Donation.query.count() == 1


# ---------------- ADMIN CSV EXPORTS ----------------


def test_export_auth_donor_rejection_and_type_validation(client):
    test_client, app = client

    with app.app_context():
        donor = _create_donor(email="exp_donor@example.com")
        donor_tok = create_donor_token(donor.id)
        admin_tok = create_admin_token()

    # Unauthenticated rejected on all 5 export types
    for export_type in ALLOWED_EXPORT_TYPES:
        assert test_client.get(f"/api/admin?action=export&type={export_type}").status_code == 401

    # Donor JWT rejected even if placed into sp_admin cookie
    test_client.set_cookie(DONOR_COOKIE_NAME, donor_tok)
    for export_type in ALLOWED_EXPORT_TYPES:
        assert test_client.get(f"/api/admin?action=export&type={export_type}").status_code == 401
        test_client.set_cookie(ADMIN_COOKIE_NAME, donor_tok)
        assert test_client.get(f"/api/admin?action=export&type={export_type}").status_code == 401

    # Public export does not exist
    assert test_client.get("/api/public?action=export&type=donors").status_code == 400

    # Admin validation & HTTP method checks
    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)
    assert test_client.get("/api/admin?action=export").status_code == 400
    assert test_client.get("/api/admin?action=export&type=users").status_code == 400
    assert test_client.get("/api/admin?action=export&type=otps").status_code == 400
    assert test_client.post("/api/admin?action=export&type=donors", json={}).status_code == 405


def test_export_csv_columns_formula_injection_unicode_and_privacy(client):
    test_client, app = client
    future_slot_time = datetime.now(timezone.utc) + timedelta(days=5)

    with app.app_context():
        # Include CSV formula-injection payloads, quotes, commas, newlines, and Unicode
        donor = _create_donor(
            code="SP-EXP001",
            name='=CMD("calc"), "quoted"\nline2',
            email="csv.donor@example.com",
            phone="+919876500001",
            city="-Delhi @East",
            blood_group="A+",
        )
        otp = OTP(
            donor_id=donor.id,
            email=donor.email,
            code_hash="TOP_SECRET_OTP_HASH_DO_NOT_EXPORT",
            purpose="login",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
        )
        slot = DonationSlot(
            place='@AIIMS, "Ward 1"',
            kind="Hospital",
            city="Delhi",
            starts_at=future_slot_time,
            capacity=10,
            active=True,
        )
        db.session.add_all([otp, slot])
        db.session.flush()

        booking = Booking(slot_id=slot.id, donor_id=donor.id, status="attended")
        db.session.add(booking)
        db.session.flush()

        don_slot = Donation(
            donor_id=donor.id,
            booking_id=booking.id,
            donated_on=today_ist() - timedelta(days=2),
            units=Decimal("1.0"),
            place=slot.place,
            certificate_code="CERT-EXP001",
        )
        don_walkin = Donation(
            donor_id=donor.id,
            booking_id=None,
            donated_on=today_ist() - timedelta(days=1),
            units=Decimal("2.0"),
            place="=HYPERLINK(\"http://evil\",\"Click\")",
            certificate_code="CERT-EXP002",
        )
        req = BloodRequest(
            patient_name="+Patient Formula",
            blood_group="A+",
            units=2,
            hospital="Safdarjung, Block B",
            city="Delhi",
            urgency="critical",
            contact_name="-Attendant",
            contact_phone="+919800000002",
            contact_email="family@example.com",
            notes="Line1\nLine2",
            status="open",
            notified_count=3,
        )
        camp = CampRequest(
            org_name="Neha – Gurugram · रक्त Camp",
            contact_name="=EVIL()",
            phone="+919800000003",
            email="camp@example.org",
            city="Gurugram",
            address="Sector 44",
            expected_donors=120,
            preferred_date=today_ist() + timedelta(days=12),
            notes="Stage & tent",
            status="scheduled",
        )
        db.session.add_all([don_slot, don_walkin, req, camp])
        db.session.flush()
        db.session.add(DonorResponse(request_id=req.id, donor_id=donor.id))
        db.session.commit()

        admin_tok = create_admin_token()

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # Direct unit test of cell sanitizer
    assert sanitize_csv_cell("=1+1") == "'=1+1"
    assert sanitize_csv_cell("+919876543210") == "'+919876543210"
    assert sanitize_csv_cell("-2+3") == "'-2+3"
    assert sanitize_csv_cell("@SUM(A1)") == "'@SUM(A1)"
    assert sanitize_csv_cell("  =HYPERLINK()") == "'  =HYPERLINK()"
    assert sanitize_csv_cell("\t=cmd") == "'\t=cmd"
    assert sanitize_csv_cell(42) == 42

    parsed_exports = {}
    for export_type in ALLOWED_EXPORT_TYPES:
        res = test_client.get(f"/api/admin?action=export&type={export_type}")
        assert res.status_code == 200
        assert res.mimetype == "text/csv"
        assert "charset=utf-8" in res.headers.get("Content-Type", "").lower()
        assert res.headers.get("X-Content-Type-Options") == "nosniff"
        disp = res.headers.get("Content-Disposition", "")
        assert disp.startswith(f'attachment; filename="savepulse-{export_type}-')
        assert disp.endswith('.csv"')

        text = res.get_data(as_text=True)
        # No OTP hashes, secret keys, DOBs, or consent_at leaked in any CSV
        assert "TOP_SECRET_OTP_HASH" not in text
        assert "test-jwt-secret-key" not in text
        assert "1996-08-12" not in text
        assert "consent_at" not in text

        rows = list(csv.reader(io.StringIO(text)))
        assert len(rows) >= 2
        parsed_exports[export_type] = rows

    # Verify Donors CSV columns + formula escaping + newline/quote round-trip
    d_hdr, d_row = parsed_exports["donors"][0], parsed_exports["donors"][1]
    assert d_hdr == [
        "code",
        "name",
        "blood_group",
        "sex",
        "weight_kg",
        "phone",
        "email",
        "city",
        "email_verified",
        "available",
        "donations",
        "last_donation",
        "created_at",
    ]
    d_map = dict(zip(d_hdr, d_row))
    assert d_map["code"] == "SP-EXP001"
    assert d_map["name"] == '\'=CMD("calc"), "quoted"\nline2'
    assert d_map["phone"] == "'+919876500001"
    assert d_map["city"] == "'-Delhi @East"
    assert d_map["donations"] == "2"

    # Verify Donations CSV (most recent first: walk-in then slot)
    don_rows = parsed_exports["donations"]
    assert don_rows[0] == [
        "certificate_code",
        "donor_code",
        "donor_name",
        "blood_group",
        "city",
        "donated_on",
        "units",
        "place",
        "source",
        "created_at",
    ]
    don1 = dict(zip(don_rows[0], don_rows[1]))
    don2 = dict(zip(don_rows[0], don_rows[2]))
    assert don1["source"] == "walk_in"
    assert don1["place"].startswith("'=")
    assert don2["source"] == "slot"
    assert don2["place"].startswith("'@")

    # Verify Bookings CSV
    bk_rows = parsed_exports["bookings"]
    assert bk_rows[0] == [
        "booking_id",
        "slot_id",
        "slot_place",
        "slot_kind",
        "slot_city",
        "slot_starts_at",
        "donor_code",
        "donor_name",
        "blood_group",
        "phone",
        "status",
        "created_at",
    ]
    bk1 = dict(zip(bk_rows[0], bk_rows[1]))
    assert bk1["slot_place"] == '\'@AIIMS, "Ward 1"'
    assert bk1["status"] == "attended"

    # Verify Requests CSV
    rq_rows = parsed_exports["requests"]
    rq1 = dict(zip(rq_rows[0], rq_rows[1]))
    assert rq1["ref"] == "BR-00001"
    assert rq1["patient_name"] == "'+Patient Formula"
    assert rq1["contact_name"] == "'-Attendant"
    assert rq1["responses"] == "1"
    assert rq1["notes"] == "Line1\nLine2"

    # Verify Camps CSV & Unicode preservation
    cp_rows = parsed_exports["camps"]
    cp1 = dict(zip(cp_rows[0], cp_rows[1]))
    assert cp1["ref"] == "CP-00001"
    assert cp1["org_name"] == "Neha – Gurugram · रक्त Camp"
    assert cp1["contact_name"] == "'=EVIL()"
    assert cp1["expected_donors"] == "120"
