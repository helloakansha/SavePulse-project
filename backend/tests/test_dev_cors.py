"""Tests verifying development-only credentialed CORS and strict production isolation."""

from datetime import timedelta
import os
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.extensions import db  # noqa: E402
from app.services.admin_auth import hash_admin_password  # noqa: E402


def _make_isolated_client(config_name: str):
    test_pg = os.environ.get("TEST_DATABASE_URL")
    app = create_app(
        config_name,
        {
            "SQLALCHEMY_DATABASE_URI": test_pg or "postgresql://test:test@127.0.0.1:59999/test_only",
            "SECRET_KEY": "test-app-secret-key-32-bytes-minimum-padding",
            "JWT_SECRET_KEY": "test-jwt-secret-key-32-bytes-minimum-padding",
            "ADMIN_PASSWORD_HASH": hash_admin_password("ControlRoom-Secret-2026!"),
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
        with app.test_client() as tc:
            yield tc, app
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
                with app.test_client() as tc:
                    yield tc, app
            finally:
                db.session.remove()
                db._app_engines[app][None] = original_engine
                mem_engine.dispose()


@pytest.fixture()
def dev_client():
    yield from _make_isolated_client("development")


@pytest.fixture()
def prod_client():
    yield from _make_isolated_client("production")


def test_dev_cors_allows_approved_local_origins_and_preflight(dev_client):
    tc, _ = dev_client

    for allowed_origin in ("http://127.0.0.1:5501", "http://localhost:5501"):
        # OPTIONS preflight succeeds for approved local origins
        pre = tc.options(
            "/api/auth?action=login",
            headers={
                "Origin": allowed_origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type",
            },
        )
        assert pre.status_code == 204
        assert pre.headers.get("Access-Control-Allow-Origin") == allowed_origin
        assert pre.headers.get("Access-Control-Allow-Origin") != "*"
        assert pre.headers.get("Access-Control-Allow-Credentials") == "true"
        assert "POST" in pre.headers.get("Access-Control-Allow-Methods", "")
        assert "Content-Type" in pre.headers.get("Access-Control-Allow-Headers", "")
        assert "Origin" in pre.headers.get("Vary", "")

        # GET (even 401 unauthenticated auth?action=me) includes exact credentialed CORS headers
        get_me = tc.get("/api/auth?action=me", headers={"Origin": allowed_origin})
        assert get_me.status_code == 401
        assert get_me.headers.get("Access-Control-Allow-Origin") == allowed_origin
        assert get_me.headers.get("Access-Control-Allow-Credentials") == "true"

        get_stats = tc.get("/api/public?action=stats", headers={"Origin": allowed_origin})
        assert get_stats.status_code == 200
        assert get_stats.headers.get("Access-Control-Allow-Origin") == allowed_origin
        assert get_stats.headers.get("Access-Control-Allow-Credentials") == "true"

        # State-changing POST passes verify_same_origin_request()
        post_res = tc.post(
            "/api/auth?action=logout",
            json={},
            headers={"Origin": allowed_origin},
        )
        assert post_res.status_code == 200
        assert post_res.headers.get("Access-Control-Allow-Origin") == allowed_origin
        assert post_res.headers.get("Access-Control-Allow-Credentials") == "true"


def test_dev_cors_rejects_disallowed_origins_and_untrusted_ports(dev_client):
    tc, _ = dev_client

    for bad_origin in ("https://evil.example", "http://127.0.0.1:9999", "http://localhost:4200"):
        pre = tc.options(
            "/api/auth?action=login",
            headers={"Origin": bad_origin, "Access-Control-Request-Method": "POST"},
        )
        assert pre.status_code == 403
        assert "Access-Control-Allow-Origin" not in pre.headers
        assert "Access-Control-Allow-Credentials" not in pre.headers

        get_res = tc.get("/api/public?action=stats", headers={"Origin": bad_origin})
        assert "Access-Control-Allow-Origin" not in get_res.headers

        post_res = tc.post(
            "/api/auth?action=logout",
            json={},
            headers={"Origin": bad_origin},
        )
        assert post_res.status_code == 403
        assert "Access-Control-Allow-Origin" not in post_res.headers


def test_production_disables_dev_cors_and_blocks_local_dev_origins(prod_client):
    tc, app = prod_client
    assert app.config["ENV_NAME"] == "production"

    # Flask's automatic OPTIONS response does NOT return credentialed CORS headers in production
    pre = tc.options("/api/auth?action=login", headers={"Origin": "http://127.0.0.1:5501"})
    assert pre.status_code == 200
    assert "Access-Control-Allow-Origin" not in pre.headers
    assert "Access-Control-Allow-Credentials" not in pre.headers

    get_res = tc.get("/api/public?action=stats", headers={"Origin": "http://127.0.0.1:5501"})
    assert get_res.status_code == 200
    assert "Access-Control-Allow-Origin" not in get_res.headers
    assert "Access-Control-Allow-Credentials" not in get_res.headers

    # Local dev origins MUST NOT be trusted in production POST requests
    for dev_origin in ("http://127.0.0.1:5501", "http://localhost:5501", "http://127.0.0.1:5500"):
        bad_post = tc.post(
            "/api/auth?action=logout",
            json={},
            headers={"Origin": dev_origin},
        )
        assert bad_post.status_code == 403
        assert "Access-Control-Allow-Origin" not in bad_post.headers

    # Production FRONTEND_ORIGIN (proxied same-origin via Vercel) continues to work with zero CORS headers
    prod_post = tc.post(
        "/api/auth?action=logout",
        json={},
        headers={"Origin": "https://savepulse.vercel.app"},
    )
    assert prod_post.status_code == 200
    assert "Access-Control-Allow-Origin" not in prod_post.headers
