"""Automated tests for Phase 4C public camp intake and admin camp management."""

from datetime import date, timedelta
import os
import sys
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
from app.models import CampRequest, Donor  # noqa: E402
from app.services.admin_auth import hash_admin_password  # noqa: E402
from app.services.cookies import ADMIN_COOKIE_NAME, DONOR_COOKIE_NAME  # noqa: E402
from app.services.eligibility import today_ist  # noqa: E402
from app.services.email_service import (  # noqa: E402
    render_camp_receipt_email,
    render_camp_status_email,
)
from app.services.jwt_service import create_admin_token, create_donor_token  # noqa: E402

TEST_ADMIN_PASSWORD = "ControlRoom-Secret-2026!"
SAME_ORIGIN_HEADERS = {"Origin": "https://savepulse.vercel.app"}


def _mock_brevo_success(message_id: str = "<camp-msg>") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 201
    resp.json.return_value = {"messageId": message_id}
    return resp


def _mock_brevo_failure(status_code: int = 500) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    return resp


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
        "name": "Camp Donor",
        "email": "donor_camp@example.com",
        "phone": "+919876543210",
        "city": "Delhi",
        "sex": "female",
        "dob": date(1996, 4, 20),
        "weight_kg": 56,
        "blood_group": "A+",
        "available": True,
        "email_verified": True,
    }
    data.update(overrides)
    donor = Donor(**data)
    db.session.add(donor)
    db.session.commit()
    return donor


def _valid_camp_payload(**overrides) -> dict:
    payload = {
        "org_name": "Indraprastha Tech Park",
        "contact_name": "Neha Kapoor",
        "phone": "98111 44556",
        "email": "Neha.Kapoor@TechPark.IN",
        "city": "Gurugram",
        "address": "Tower B Auditorium, Sector 44",
        "expected_donors": 80,
        "preferred_date": (today_ist() + timedelta(days=14)).isoformat(),
        "notes": "Parking arranged for blood bank van.",
        "website": "",
    }
    payload.update(overrides)
    return payload


# ---------------- PUBLIC CAMP SUBMISSION ----------------


def test_public_camp_submission_privacy_and_confirmation_email(client):
    test_client, app = client

    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_post:
        res = test_client.post(
            "/api/public?action=camp",
            json=_valid_camp_payload(),
            headers=SAME_ORIGIN_HEADERS,
        )

    assert res.status_code == 201
    body = res.get_json()
    assert body == {
        "ref": "CP-00001",
        "id": 1,
        "status": "new",
        "email_sent": True,
    }
    # Ensure private organizer contact info is never returned publicly
    for private_key in ("org_name", "contact_name", "phone", "email", "address", "notes"):
        assert private_key not in body

    assert mock_post.call_count == 1
    sent_payload = mock_post.call_args.kwargs["json"]
    assert sent_payload["to"] == [{"email": "neha.kapoor@techpark.in", "name": "Neha Kapoor"}]
    assert "CP-00001" in sent_payload["subject"]

    # Optional fields omitted works cleanly
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()):
        res_min = test_client.post(
            "/api/public?action=camp",
            json=_valid_camp_payload(
                org_name="St Xavier College",
                preferred_date="",
                address="",
                notes="",
                expected_donors="120",
            ),
            headers=SAME_ORIGIN_HEADERS,
        )
    assert res_min.status_code == 201
    assert res_min.get_json()["ref"] == "CP-00002"

    with app.app_context():
        camps = CampRequest.query.order_by(CampRequest.id.asc()).all()
        assert len(camps) == 2
        assert camps[0].phone == "+919811144556"
        assert camps[0].email == "neha.kapoor@techpark.in"
        assert camps[0].status == "new"
        assert camps[1].preferred_date is None
        assert camps[1].address is None
        assert camps[1].expected_donors == 120

    # No public listing of camps exposes organizer data
    assert test_client.get("/api/public?action=camps").status_code == 400


def test_public_camp_validation_dates_and_email_failure(client):
    test_client, app = client

    bad_cases = [
        (_valid_camp_payload(website="http://spam.example"), None),
        (_valid_camp_payload(org_name="X"), "org_name"),
        (_valid_camp_payload(org_name="O" * 121), "org_name"),
        (_valid_camp_payload(contact_name="A"), "contact_name"),
        (_valid_camp_payload(phone="12345"), "phone"),
        (_valid_camp_payload(email="not-an-email"), "email"),
        (_valid_camp_payload(city="C"), "city"),
        (_valid_camp_payload(address="A" * 201), "address"),
        (_valid_camp_payload(expected_donors=9), "expected_donors"),
        (_valid_camp_payload(expected_donors=5001), "expected_donors"),
        (_valid_camp_payload(expected_donors=40.5), "expected_donors"),
        (_valid_camp_payload(expected_donors=True), "expected_donors"),
        (_valid_camp_payload(preferred_date="2026-02-30"), "preferred_date"),
        (_valid_camp_payload(preferred_date="invalid-date"), "preferred_date"),
        (_valid_camp_payload(preferred_date=12345), "preferred_date"),
        (_valid_camp_payload(preferred_date=(today_ist() - timedelta(days=1)).isoformat()), "preferred_date"),
        (_valid_camp_payload(notes="N" * 801), "notes"),
    ]
    for payload, expected_field in bad_cases:
        res = test_client.post("/api/public?action=camp", json=payload, headers=SAME_ORIGIN_HEADERS)
        assert res.status_code == 400
        if expected_field:
            assert res.get_json()["field"] == expected_field

    # Security checks on public camp endpoint
    assert test_client.get("/api/public?action=camp").status_code == 405
    assert (
        test_client.post(
            "/api/public?action=camp",
            json=_valid_camp_payload(),
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert test_client.post("/api/public?action=camp", data="not-json").status_code == 415

    # Honest email_sent=False when Brevo fails (HTTP 500 or network error) without losing DB save
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_failure(500)):
        res_fail = test_client.post(
            "/api/public?action=camp",
            json=_valid_camp_payload(),
            headers=SAME_ORIGIN_HEADERS,
        )
    assert res_fail.status_code == 201
    assert res_fail.get_json()["email_sent"] is False
    assert res_fail.get_json()["status"] == "new"

    with patch(
        "app.services.email_service.requests.post",
        side_effect=requests.ConnectionError("network down"),
    ):
        res_net_fail = test_client.post(
            "/api/public?action=camp",
            json=_valid_camp_payload(email="netfail@example.com"),
            headers=SAME_ORIGIN_HEADERS,
        )
    assert res_net_fail.status_code == 201
    assert res_net_fail.get_json()["email_sent"] is False

    with app.app_context():
        assert CampRequest.query.count() == 2


def test_camp_email_templates_escape_html(client):
    _, app = client
    with app.app_context():
        subj, html, _ = render_camp_receipt_email(
            ref_code="CP-00010",
            org_name="<script>alert(1)</script> Org",
            city="Delhi",
            expected_donors=50,
            contact_name="<b>Host</b>",
        )
        assert "CP-00010" in subj
        assert "<script>" not in html
        assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
        assert "&lt;b&gt;Host&lt;/b&gt;" in html

        _, html2, text2 = render_camp_status_email(
            ref_code="CP-00010",
            org_name="<img src=x onerror=alert(1)>",
            status="scheduled",
            city="Delhi",
        )
        assert "<img" not in html2
        assert "&lt;img src=x onerror=alert(1)&gt;" in html2
        assert "scheduled" in text2.lower()


# ---------------- ADMIN CAMP LISTING & STATUS WORKFLOWS ----------------


def test_admin_camp_listing_approval_rejection_and_transitions(client):
    test_client, app = client

    with app.app_context():
        c1 = CampRequest(
            org_name="Alpha Corp",
            contact_name="Ramesh",
            phone="+919810000001",
            email="ramesh@alpha.in",
            city="Delhi",
            address="Block A",
            expected_donors=60,
            preferred_date=today_ist() + timedelta(days=10),
            notes="2nd floor",
            status="new",
        )
        c2 = CampRequest(
            org_name="Beta Society",
            contact_name="Sonia",
            phone="+919810000002",
            email="sonia@beta.in",
            city="Mumbai",
            expected_donors=40,
            status="new",
        )
        c3 = CampRequest(
            org_name="Gamma College",
            contact_name="Arjun",
            phone="+919810000003",
            email="arjun@gamma.in",
            city="Pune",
            expected_donors=100,
            status="new",
        )
        db.session.add_all([c1, c2, c3])
        db.session.commit()
        c1_id, c2_id, c3_id = c1.id, c2.id, c3.id
        admin_tok = create_admin_token()

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # Admin camp listing + overview count
    overview = test_client.get("/api/admin?action=overview").get_json()
    assert overview["new_camps"] == 3

    list_res = test_client.get("/api/admin?action=camps")
    assert list_res.status_code == 200
    camps = list_res.get_json()["camps"]
    assert len(camps) == 3
    by_id = {c["id"]: c for c in camps}
    assert by_id[c1_id]["org_name"] == "Alpha Corp"
    assert by_id[c1_id]["email"] == "ramesh@alpha.in"
    assert by_id[c1_id]["preferred_date"] is not None
    assert by_id[c2_id]["preferred_date"] is None

    # c1 workflow: new -> contacted (no email) -> scheduled (sends email) -> done (no email)
    with patch("app.services.email_service.requests.post") as mock_contacted:
        r_contact = test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c1_id, "status": "contacted"},
            headers=SAME_ORIGIN_HEADERS,
        )
        mock_contacted.assert_not_called()
    assert r_contact.status_code == 200
    assert r_contact.get_json()["email_sent"] is False

    # Cannot skip contacted -> done without scheduling first
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c1_id, "status": "done"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 409
    )

    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_sched:
        r_sched = test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c1_id, "status": "scheduled"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_sched.status_code == 200
        assert r_sched.get_json()["email_sent"] is True
        assert mock_sched.call_count == 1

        # Re-submitting identical scheduled status prevents duplicate email side effects
        r_idem = test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c1_id, "status": "scheduled"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r_idem.status_code == 200
        assert r_idem.get_json()["email_sent"] is False
        assert mock_sched.call_count == 1

    # Cannot jump backwards from scheduled -> new or contacted
    for backward in ("new", "contacted"):
        assert (
            test_client.post(
                "/api/admin?action=camp_status",
                json={"id": c1_id, "status": backward},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 409
        )

    # Complete c1: scheduled -> done (no email)
    with patch("app.services.email_service.requests.post") as mock_done:
        r_done = test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c1_id, "status": "done"},
            headers=SAME_ORIGIN_HEADERS,
        )
        mock_done.assert_not_called()
    assert r_done.status_code == 200

    # c2 direct approval new -> scheduled sends email; c3 declined new -> declined sends email
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_success()) as mock_direct:
        r2 = test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c2_id, "status": "scheduled"},
            headers=SAME_ORIGIN_HEADERS,
        )
        r3 = test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c3_id, "status": "declined"},
            headers=SAME_ORIGIN_HEADERS,
        )
        assert r2.status_code == 200 and r2.get_json()["email_sent"] is True
        assert r3.status_code == 200 and r3.get_json()["email_sent"] is True
        assert mock_direct.call_count == 2

    # Terminal states (done & declined) reject all status changes (409)
    for term_id, target in ((c1_id, "scheduled"), (c1_id, "declined"), (c3_id, "scheduled"), (c3_id, "new")):
        assert (
            test_client.post(
                "/api/admin?action=camp_status",
                json={"id": term_id, "status": target},
                headers=SAME_ORIGIN_HEADERS,
            ).status_code
            == 409
        )

    # Bad inputs
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": 999999, "status": "scheduled"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 404
    )
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c2_id, "status": "unknown"},
            headers=SAME_ORIGIN_HEADERS,
        ).status_code
        == 400
    )

    # Overview new_camps dropped to 0
    assert test_client.get("/api/admin?action=overview").get_json()["new_camps"] == 0


def test_camp_status_email_failure_does_not_corrupt_committed_status(client):
    test_client, app = client

    with app.app_context():
        c1 = CampRequest(
            org_name="Resilient Org",
            contact_name="Meera",
            phone="+919822233344",
            email="meera@resilient.in",
            city="Chennai",
            expected_donors=45,
            status="new",
        )
        c2 = CampRequest(
            org_name="Second Org",
            contact_name="Vikram",
            phone="+919822233355",
            email="vikram@second.in",
            city="Kochi",
            expected_donors=30,
            status="contacted",
        )
        db.session.add_all([c1, c2])
        db.session.commit()
        c1_id, c2_id = c1.id, c2.id
        admin_tok = create_admin_token()

    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)

    # HTTP 500 from Brevo after DB commit -> status remains scheduled, response reports email_failed
    with patch("app.services.email_service.requests.post", return_value=_mock_brevo_failure(500)):
        res1 = test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c1_id, "status": "scheduled"},
            headers=SAME_ORIGIN_HEADERS,
        )
    assert res1.status_code == 200
    assert res1.get_json()["status"] == "scheduled"
    assert res1.get_json()["email_sent"] is False
    assert res1.get_json()["email_failed"] is True

    # Unexpected exception inside email helper after commit -> status remains declined
    with patch(
        "app.routes.admin.send_camp_status_email",
        side_effect=RuntimeError("unexpected mail failure"),
    ):
        res2 = test_client.post(
            "/api/admin?action=camp_status",
            json={"id": c2_id, "status": "declined"},
            headers=SAME_ORIGIN_HEADERS,
        )
    assert res2.status_code == 200
    assert res2.get_json()["status"] == "declined"
    assert res2.get_json()["email_sent"] is False
    assert res2.get_json()["email_failed"] is True

    with app.app_context():
        assert db.session.get(CampRequest, c1_id).status == "scheduled"
        assert db.session.get(CampRequest, c2_id).status == "declined"


def test_camp_admin_auth_donor_jwt_rejection_csrf_and_content_type(client):
    test_client, app = client

    with app.app_context():
        donor = _create_donor()
        donor_tok = create_donor_token(donor.id)
        admin_tok = create_admin_token()

    # Missing cookie -> 401
    assert test_client.get("/api/admin?action=camps").status_code == 401
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": 1, "status": "scheduled"},
        ).status_code
        == 401
    )

    # Donor JWT rejected (in sp_donor and placed inside sp_admin) -> 401
    test_client.set_cookie(DONOR_COOKIE_NAME, donor_tok)
    assert test_client.get("/api/admin?action=camps").status_code == 401
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": 1, "status": "scheduled"},
        ).status_code
        == 401
    )

    test_client.set_cookie(ADMIN_COOKIE_NAME, donor_tok)
    assert test_client.get("/api/admin?action=camps").status_code == 401
    test_client.set_cookie(ADMIN_COOKIE_NAME, donor_tok)
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": 1, "status": "scheduled"},
        ).status_code
        == 401
    )

    # CSRF & JSON content-type enforcement with valid admin token
    test_client.set_cookie(ADMIN_COOKIE_NAME, admin_tok)
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": 1, "status": "scheduled"},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": 1, "status": "scheduled"},
            headers={"Referer": "https://evil.example/admin"},
        ).status_code
        == 403
    )
    assert (
        test_client.post(
            "/api/admin?action=camp_status",
            json={"id": 1, "status": "scheduled"},
            headers={"Sec-Fetch-Site": "cross-site"},
        ).status_code
        == 403
    )
    assert test_client.post("/api/admin?action=camp_status", data="raw").status_code == 415
    assert test_client.get("/api/admin?action=camp_status").status_code == 405
    assert test_client.post("/api/admin?action=camps", json={}).status_code == 405
