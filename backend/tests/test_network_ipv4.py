"""Controlled networking, IPv4 preference, IPv6 fallback, proxy, TLS, and Neon tests."""

import os
import socket
import ssl
import sys
import threading
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psycopg
import pytest
import requests
import sqlalchemy as sa
import urllib3.connection
import urllib3.poolmanager
from urllib3.util import connection as urllib3_connection

BACKEND_DIR = Path(__file__).resolve().parent.parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app import create_app  # noqa: E402
from app.config import _apply_ipv4_hostaddr_on_connect, configure_ipv4_db_connect  # noqa: E402
from app.services import email_service  # noqa: E402

_ORIG_GETADDRINFO = socket.getaddrinfo
_ORIG_ALLOWED_GAI_FAMILY = urllib3_connection.allowed_gai_family
_ORIG_CREATE_CONNECTION = urllib3_connection.create_connection
_ORIG_POOL_CLASSES = urllib3.poolmanager.pool_classes_by_scheme.copy()


@pytest.fixture()
def email_app_ctx():
    app = create_app(
        "testing",
        {
            "SQLALCHEMY_DATABASE_URI": "postgresql://test:test@127.0.0.1:59999/test_only",
            "SECRET_KEY": "test-app-secret-key-32-bytes-minimum-padding",
            "JWT_SECRET_KEY": "test-jwt-secret-key-32-bytes-minimum-padding",
            "JWT_ACCESS_EXPIRES": timedelta(days=7),
            "BREVO_API_KEY": "test-brevo-api-key",
            "BREVO_SENDER_EMAIL": "alerts@savepulse.test",
            "BREVO_SENDER_NAME": "SavePulse Test",
        },
    )
    with app.app_context():
        yield app


def _bind_dual_loopback_sockets() -> tuple[socket.socket, socket.socket, int] | None:
    """Bind real IPv4 (127.0.0.1) and IPv6 (::1) listeners on the same port, or return None."""
    if not socket.has_ipv6:
        return None
    for _ in range(10):
        v4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        v6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            v4.bind(("127.0.0.1", 0))
            port = v4.getsockname()[1]
            v6.bind(("::1", port))
            v4.listen(2)
            v6.listen(2)
            return v4, v6, port
        except OSError:
            v4.close()
            v6.close()
    return None


def _bind_ipv6_loopback_only() -> tuple[socket.socket, int] | None:
    if not socket.has_ipv6:
        return None
    sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
    try:
        sock.bind(("::1", 0))
        sock.listen(2)
        return sock, sock.getsockname()[1]
    except OSError:
        sock.close()
        return None


def test_no_global_networking_monkeypatch(email_app_ctx):
    session = email_service._get_brevo_session(prefer_ipv4=True)
    assert session is not None
    assert socket.getaddrinfo is _ORIG_GETADDRINFO
    assert urllib3_connection.allowed_gai_family is _ORIG_ALLOWED_GAI_FAMILY
    assert urllib3_connection.create_connection is _ORIG_CREATE_CONNECTION
    assert urllib3.poolmanager.pool_classes_by_scheme == _ORIG_POOL_CLASSES
    assert (
        urllib3.poolmanager.pool_classes_by_scheme["https"]
        is urllib3.connectionpool.HTTPSConnectionPool
    )


def test_brevo_session_thread_local_reuse_and_cookie_isolation(email_app_ctx):
    s1 = email_service._get_brevo_session(prefer_ipv4=True)
    s2 = email_service._get_brevo_session(prefer_ipv4=True)
    assert s1 is s2
    assert s1.trust_env is True

    other_sessions: list[requests.Session] = []

    def _worker():
        other_sessions.append(email_service._get_brevo_session(prefer_ipv4=True))

    t = threading.Thread(target=_worker)
    t.start()
    t.join()
    assert len(other_sessions) == 1
    assert other_sessions[0] is not s1

    # Cookies must not persist across transactional Brevo calls.
    fake_req = requests.Request("POST", "https://api.brevo.com/v3/smtp/email").prepare()
    raw_resp = MagicMock()
    raw_resp.headers = MagicMock()
    raw_resp.headers.get_all = lambda _k: ["cf_test=secret; Path=/"]
    raw_resp.info = lambda: raw_resp.headers
    resp = requests.Response()
    resp.url = fake_req.url
    resp.request = fake_req
    resp.raw = raw_resp
    from requests.cookies import extract_cookies_to_jar

    extract_cookies_to_jar(s1.cookies, fake_req, raw_resp)
    assert len(s1.cookies) == 0

    # send_email dispatches via _get_brevo_session when requests.post is unpatched.
    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.json.return_value = {"messageId": "<session-msg-1>"}
    with patch.object(s1, "post", return_value=mock_resp) as session_post:
        res = email_service.send_otp_email("donor@example.com", "123456", purpose="login")

    assert res.sent is True
    assert res.message_id == "<session-msg-1>"
    assert session_post.call_args.kwargs["timeout"] == (3.05, 10.0)


def test_ipv4_first_connection_ordering_controlled_integration(monkeypatch):
    sockets = _bind_dual_loopback_sockets()
    if sockets is None:
        pytest.skip("IPv6 loopback sockets are unavailable in this test environment.")

    v4_sock, v6_sock, port = sockets
    v4_sock.settimeout(2.0)
    v6_sock.settimeout(2.0)
    accepted: list[socket.AddressFamily] = []
    ready = threading.Event()

    def _accept_v4():
        ready.set()
        try:
            client_sock, _ = v4_sock.accept()
            accepted.append(socket.AF_INET)
            client_sock.close()
        except OSError:
            pass

    def _accept_v6():
        try:
            client_sock, _ = v6_sock.accept()
            accepted.append(socket.AF_INET6)
            client_sock.close()
        except OSError:
            pass

    t4 = threading.Thread(target=_accept_v4, daemon=True)
    t6 = threading.Thread(target=_accept_v6, daemon=True)
    t4.start()
    t6.start()
    ready.wait(timeout=1.0)

    def _fake_getaddrinfo(host, p, family=0, type=0, proto=0, flags=0):
        if host == "brevo-order.local":
            # Deliberately return IPv6 before IPv4 to confirm adapter reorders AF_INET first.
            return [
                (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", p, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", p)),
            ]
        return _ORIG_GETADDRINFO(host, p, family, type, proto, flags)

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    adapter = email_service._BrevoHTTPAdapter(prefer_ipv4=True)
    try:
        pool = adapter.poolmanager.connection_from_url(f"https://brevo-order.local:{port}")
        conn = pool._get_conn()
        sock = conn._new_conn()
        try:
            assert sock.family == socket.AF_INET
            t4.join(timeout=2.0)
            assert accepted == [socket.AF_INET]
        finally:
            sock.close()
    finally:
        adapter.close()
        v4_sock.close()
        v6_sock.close()
        t6.join(timeout=0.5)


def test_multi_ipv4_continues_to_remaining_ipv4_addresses(monkeypatch):
    v4_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    v4_sock.bind(("127.0.0.1", 0))
    port = v4_sock.getsockname()[1]
    v4_sock.listen(1)
    v4_sock.settimeout(2.0)

    def _accept_one():
        try:
            c, _ = v4_sock.accept()
            c.close()
        except OSError:
            pass

    t = threading.Thread(target=_accept_one, daemon=True)
    t.start()

    attempts: list[str] = []

    def _fake_getaddrinfo(host, p, family=0, type=0, proto=0, flags=0):
        if host == "brevo-multi-v4.local":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.51.100.1", p)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", p)),
                (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", p, 0, 0)),
            ]
        return _ORIG_GETADDRINFO(host, p, family, type, proto, flags)

    def _wrapped_create_connection(address, *args, **kwargs):
        ip_host = address[0]
        attempts.append(ip_host)
        if ip_host == "198.51.100.1":
            raise TimeoutError("first IPv4 timed out")
        return _ORIG_CREATE_CONNECTION(address, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(urllib3_connection, "create_connection", _wrapped_create_connection)

    adapter = email_service._BrevoHTTPAdapter(prefer_ipv4=True)
    try:
        pool = adapter.poolmanager.connection_from_url(f"https://brevo-multi-v4.local:{port}")
        conn = pool._get_conn()
        sock = conn._new_conn()
        try:
            assert attempts == ["198.51.100.1", "127.0.0.1"]
            assert sock.family == socket.AF_INET
            t.join(timeout=2.0)
        finally:
            sock.close()
    finally:
        adapter.close()
        v4_sock.close()


def test_ipv6_fallback_after_all_ipv4_attempts_fail(monkeypatch):
    v6_info = _bind_ipv6_loopback_only()
    if v6_info is None:
        pytest.skip("IPv6 loopback sockets are unavailable in this test environment.")

    v6_sock, port = v6_info
    v6_sock.settimeout(2.0)
    accepted: list[socket.AddressFamily] = []

    def _accept_v6():
        try:
            c, _ = v6_sock.accept()
            accepted.append(socket.AF_INET6)
            c.close()
        except OSError:
            pass

    t = threading.Thread(target=_accept_v6, daemon=True)
    t.start()

    attempts: list[str] = []

    def _fake_getaddrinfo(host, p, family=0, type=0, proto=0, flags=0):
        if host == "brevo-v6-fallback.local":
            return [
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.51.100.1", p)),
                (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("198.51.100.2", p)),
                (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", p, 0, 0)),
            ]
        return _ORIG_GETADDRINFO(host, p, family, type, proto, flags)

    def _wrapped_create_connection(address, *args, **kwargs):
        ip_host = address[0]
        attempts.append(ip_host)
        if ip_host == "198.51.100.1":
            raise TimeoutError("first IPv4 timed out")
        if ip_host == "198.51.100.2":
            raise ConnectionRefusedError("second IPv4 refused")
        return _ORIG_CREATE_CONNECTION(address, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)
    monkeypatch.setattr(urllib3_connection, "create_connection", _wrapped_create_connection)

    adapter = email_service._BrevoHTTPAdapter(prefer_ipv4=True)
    try:
        pool = adapter.poolmanager.connection_from_url(
            f"https://brevo-v6-fallback.local:{port}"
        )
        conn = pool._get_conn()
        sock = conn._new_conn()
        try:
            assert attempts == ["198.51.100.1", "198.51.100.2", "::1"]
            assert sock.family == socket.AF_INET6
            t.join(timeout=2.0)
            assert accepted == [socket.AF_INET6]
        finally:
            sock.close()
    finally:
        adapter.close()
        v6_sock.close()


def test_tls_certificate_validation_and_sni_preserved(monkeypatch):
    session = email_service._build_brevo_session(prefer_ipv4=True)
    try:
        adapter = session.get_adapter(email_service.BREVO_API_URL)
        req = requests.Request("POST", email_service.BREVO_API_URL).prepare()
        pool = adapter.get_connection_with_tls_context(req, verify=True)
        conn = pool._get_conn()
        adapter.cert_verify(conn, email_service.BREVO_API_URL, verify=True, cert=None)

        assert conn.host == "api.brevo.com"
        assert conn.cert_reqs == "CERT_REQUIRED"
        assert conn.assert_hostname is None
        assert conn.ca_certs and os.path.exists(conn.ca_certs)
        assert urllib3.util.ssl_.resolve_cert_reqs(conn.cert_reqs) == ssl.CERT_REQUIRED

        # Confirm connect() passes host="api.brevo.com" as SNI server_hostname and CERT_REQUIRED.
        captured_tls_args: dict = {}
        fake_sock = MagicMock()

        def _fake_ssl_wrap(**kwargs):
            captured_tls_args.update(kwargs)
            wrapped = MagicMock()
            wrapped.selected_alpn_protocol.return_value = "http/1.1"
            return wrapped, True

        with patch.object(conn, "_new_conn", return_value=fake_sock), patch.object(
            urllib3.connection, "_ssl_wrap_socket_and_match_hostname", side_effect=_fake_ssl_wrap
        ):
            conn.connect()

        assert captured_tls_args["server_hostname"] == "api.brevo.com"
        assert captured_tls_args["cert_reqs"] == "CERT_REQUIRED"
        assert captured_tls_args["assert_hostname"] is None
    finally:
        session.close()

    # A real non-TLS endpoint must raise SSLError rather than succeeding silently.
    bad_tls_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    bad_tls_sock.bind(("127.0.0.1", 0))
    bad_port = bad_tls_sock.getsockname()[1]
    bad_tls_sock.listen(1)
    bad_tls_sock.settimeout(2.0)

    def _serve_invalid_tls():
        try:
            c, _ = bad_tls_sock.accept()
            c.recv(512)
            c.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK")
            c.close()
        except OSError:
            pass

    srv = threading.Thread(target=_serve_invalid_tls, daemon=True)
    srv.start()

    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, p, family=0, type=0, proto=0, flags=0: (
            [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", p))]
            if host == "brevo-bad-tls.local"
            else _ORIG_GETADDRINFO(host, p, family, type, proto, flags)
        ),
    )

    tls_session = email_service._build_brevo_session(prefer_ipv4=True)
    try:
        with pytest.raises(requests.exceptions.SSLError):
            tls_session.post(
                f"https://brevo-bad-tls.local:{bad_port}/v3/smtp/email",
                timeout=(2.0, 2.0),
            )
    finally:
        tls_session.close()
        bad_tls_sock.close()
        srv.join(timeout=1.0)


def test_failed_ipv4_attempt_does_not_poison_subsequent_connections(email_app_ctx, monkeypatch):
    # Closed ephemeral port fails on attempt 1, then subsequent request on same Session succeeds.
    closed_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    closed_sock.bind(("127.0.0.1", 0))
    dead_port = closed_sock.getsockname()[1]
    closed_sock.close()

    session = email_service._build_brevo_session(prefer_ipv4=True)
    try:
        with patch.object(
            email_service,
            "BREVO_API_URL",
            f"https://brevo-recover.local:{dead_port}/v3/smtp/email",
        ), patch.object(email_service, "_get_brevo_session", return_value=session), patch(
            "socket.getaddrinfo",
            side_effect=lambda host, p, family=0, type=0, proto=0, flags=0: (
                [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", p))]
                if host == "brevo-recover.local"
                else _ORIG_GETADDRINFO(host, p, family, type, proto, flags)
            ),
        ):
            failed_res = email_service.send_otp_email("donor@example.com", "111222", purpose="login")
            assert failed_res.sent is False

        ok_resp = MagicMock()
        ok_resp.status_code = 201
        ok_resp.json.return_value = {"messageId": "<recovered-1>"}
        with patch.object(email_service, "_get_brevo_session", return_value=session), patch.object(
            session, "post", return_value=ok_resp
        ) as session_post:
            ok_res = email_service.send_otp_email("donor@example.com", "333444", purpose="login")
            assert ok_res.sent is True
            assert ok_res.message_id == "<recovered-1>"
            assert session_post.call_count == 1
    finally:
        session.close()


def test_brevo_proxy_compatibility_with_https_proxy(monkeypatch):
    proxy_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    proxy_sock.bind(("127.0.0.1", 0))
    proxy_port = proxy_sock.getsockname()[1]
    proxy_sock.listen(1)
    proxy_sock.settimeout(2.0)

    received_headers: list[bytes] = []

    def _serve_proxy():
        try:
            c, _ = proxy_sock.accept()
            data = c.recv(1024)
            received_headers.append(data)
            c.sendall(b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\n\r\n")
            c.close()
        except OSError:
            pass

    srv = threading.Thread(target=_serve_proxy, daemon=True)
    srv.start()

    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{proxy_port}")
    session = email_service._build_brevo_session(prefer_ipv4=True)
    try:
        with pytest.raises(requests.exceptions.ProxyError):
            session.post(email_service.BREVO_API_URL, json={"test": True}, timeout=(2.0, 2.0))
        srv.join(timeout=2.0)
        assert received_headers
        assert b"CONNECT api.brevo.com:443 HTTP/1." in received_headers[0]
    finally:
        session.close()
        proxy_sock.close()


def test_neon_ipv4_do_connect_preserves_ssl_and_handles_edge_cases(monkeypatch):
    pg_dialect = SimpleNamespace(name="postgresql")
    sqlite_dialect = SimpleNamespace(name="sqlite")

    # 1. Multiple IPv4s pair host and hostaddr cleanly while keeping SSL and timeout options intact.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, family=0, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("13.228.10.1", 5432)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("13.228.10.2", 5432)),
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("13.228.10.1", 5432)),
        ],
    )
    cparams = {
        "host": "ep-test.ap-southeast-1.aws.neon.tech",
        "port": 5432,
        "dbname": "neondb",
        "user": "u",
        "password": "p",
        "sslmode": "require",
        "connect_timeout": 10,
    }
    _apply_ipv4_hostaddr_on_connect(pg_dialect, None, [], cparams)
    assert cparams["host"] == "ep-test.ap-southeast-1.aws.neon.tech,ep-test.ap-southeast-1.aws.neon.tech"
    assert cparams["hostaddr"] == "13.228.10.1,13.228.10.2"
    assert cparams["sslmode"] == "require"
    assert cparams["connect_timeout"] == 10
    # Ensure libpq accepts the paired host/hostaddr connection string cleanly.
    psycopg.pq.Conninfo.parse(
        f"host={cparams['host']} hostaddr={cparams['hostaddr']} sslmode=require".encode()
    )

    # 2. Single IPv4 keeps host scalar and sets scalar hostaddr.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, family=0, type=0: [
            (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("54.1.2.3", 5432)),
        ],
    )
    single_params = {"host": "ep-single.neon.tech", "port": 5432, "sslmode": "require"}
    _apply_ipv4_hostaddr_on_connect(pg_dialect, None, [], single_params)
    assert single_params["host"] == "ep-single.neon.tech"
    assert single_params["hostaddr"] == "54.1.2.3"
    assert single_params["sslmode"] == "require"

    # 3. IPv6-only / DNS failure falls back cleanly without mutating cparams.
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: (_ for _ in ()).throw(socket.gaierror("no v4")),
    )
    v6_only = {"host": "v6-only.neon.tech", "port": 5432, "sslmode": "require"}
    _apply_ipv4_hostaddr_on_connect(pg_dialect, None, [], v6_only)
    assert v6_only == {"host": "v6-only.neon.tech", "port": 5432, "sslmode": "require"}

    # 4. Non-postgresql dialects, IP literals, Unix sockets, and explicit hostaddr are untouched.
    for dialect, orig in [
        (sqlite_dialect, {"database": ":memory:"}),
        (pg_dialect, {"host": "127.0.0.1", "port": 5432}),
        (pg_dialect, {"host": "::1", "port": 5432}),
        (pg_dialect, {"host": "/var/run/postgresql"}),
        (pg_dialect, {"host": "ep-test.neon.tech", "hostaddr": "9.9.9.9"}),
    ]:
        copy_params = dict(orig)
        _apply_ipv4_hostaddr_on_connect(dialect, None, [], copy_params)
        assert copy_params == orig

    # 5. configure_ipv4_db_connect is idempotent when called multiple times on one engine.
    eng = sa.create_engine("postgresql://u:p@ep-test.neon.tech:5432/neondb?sslmode=require")
    try:
        configure_ipv4_db_connect(eng)
        configure_ipv4_db_connect(eng)
        assert sa.event.contains(eng, "do_connect", _apply_ipv4_hostaddr_on_connect)
    finally:
        eng.dispose()
