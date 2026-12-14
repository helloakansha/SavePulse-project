"""Environment-based configuration for the SavePulse Flask backend."""

import ipaddress
import os
import socket
from datetime import timedelta
from pathlib import Path

import sqlalchemy as sa
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")

_PLACEHOLDER_MARKERS = ("replace-with-", "your_neon_host", "db_user:db_password")


def _as_bool(value: str | None, default: bool = False) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _is_placeholder(value: str | None) -> bool:
    if not value:
        return True
    lowered = value.strip().lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def normalize_database_url(raw_url: str | None) -> str | None:
    """Validate and normalize PostgreSQL URLs for SQLAlchemy 2.1 + Psycopg 3 + Neon."""
    if not raw_url or not raw_url.strip():
        return None

    url = raw_url.strip()
    lowered = url.lower()

    if lowered.startswith("sqlite"):
        raise RuntimeError(
            "SQLite is not supported. Set DATABASE_URL to your Neon PostgreSQL connection string."
        )

    if lowered.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]
    elif lowered.startswith("postgresql+psycopg2://"):
        url = "postgresql://" + url[len("postgresql+psycopg2://") :]
    elif lowered.startswith("postgresql+psycopg://"):
        url = "postgresql://" + url[len("postgresql+psycopg://") :]
    elif lowered.startswith("postgresql://"):
        url = "postgresql://" + url[len("postgresql://") :]
    else:
        raise RuntimeError(
            "Invalid DATABASE_URL scheme. Expected a PostgreSQL connection string (postgresql://...)."
        )

    return url


class BaseConfig:
    """Shared defaults across environments; secrets are loaded dynamically from env."""

    ENV_NAME = "base"
    DEBUG = False
    TESTING = False

    SQLALCHEMY_DATABASE_URI = None
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,
        "pool_recycle": 300,
        "pool_size": 5,
        "max_overflow": 5,
        "connect_args": {"connect_timeout": 10},
    }

    COOKIE_HTTPONLY = True


class DevelopmentConfig(BaseConfig):
    ENV_NAME = "development"
    DEBUG = True


class ProductionConfig(BaseConfig):
    ENV_NAME = "production"
    DEBUG = False


class TestingConfig(BaseConfig):
    ENV_NAME = "testing"
    TESTING = True


CONFIG_MAP = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
    "testing": TestingConfig,
}


def resolve_config_name(explicit_name: str | None = None) -> str:
    if explicit_name:
        return explicit_name.lower()
    if os.environ.get("RENDER", "").strip().lower() == "true":
        return "production"
    env_name = (os.environ.get("FLASK_ENV") or os.environ.get("APP_ENV") or "development").strip().lower()
    return env_name if env_name in CONFIG_MAP else "development"


def load_env_settings(config: dict) -> None:
    """Populate environment-driven settings dynamically on app creation."""
    env_name = config.get("ENV_NAME", "development")

    defaults = {
        "SECRET_KEY": os.environ.get("SECRET_KEY") or None,
        "JWT_SECRET_KEY": os.environ.get("JWT_SECRET_KEY") or None,
        "JWT_ACCESS_EXPIRES": timedelta(days=int(os.environ.get("JWT_ACCESS_EXPIRES_DAYS", "7"))),
        "COOKIE_SECURE": _as_bool(os.environ.get("COOKIE_SECURE"), default=(env_name == "production")),
        "COOKIE_SAMESITE": os.environ.get("COOKIE_SAMESITE", "Lax"),
        "ADMIN_PASSWORD_HASH": os.environ.get("ADMIN_PASSWORD_HASH") or None,
        "BREVO_API_KEY": os.environ.get("BREVO_API_KEY") or None,
        "BREVO_SENDER_EMAIL": os.environ.get("BREVO_SENDER_EMAIL") or None,
        "BREVO_SENDER_NAME": os.environ.get("BREVO_SENDER_NAME", "SavePulse"),
        "BREVO_PREFER_IPV4": _as_bool(os.environ.get("BREVO_PREFER_IPV4"), default=True),
        "BREVO_CONNECT_TIMEOUT_SECONDS": float(
            os.environ.get("BREVO_CONNECT_TIMEOUT_SECONDS", "3.05")
        ),
        "BREVO_READ_TIMEOUT_SECONDS": float(
            os.environ.get("BREVO_READ_TIMEOUT_SECONDS", "10.0")
        ),
        "DB_PREFER_IPV4": _as_bool(os.environ.get("DB_PREFER_IPV4"), default=True),
        "OTP_EXPIRY_MINUTES": int(os.environ.get("OTP_EXPIRY_MINUTES", "10")),
        "FRONTEND_ORIGIN": os.environ.get("FRONTEND_ORIGIN") or None,
    }
    for key, value in defaults.items():
        if config.get(key) is None:
            config[key] = value


def validate_config(config: dict) -> None:
    """Validate database and secret settings without hardcoding or falling back to SQLite."""
    load_env_settings(config)

    testing = bool(config.get("TESTING"))
    env_name = config.get("ENV_NAME", "development")

    raw_db = config.get("SQLALCHEMY_DATABASE_URI") or os.environ.get("DATABASE_URL")
    normalized_db = normalize_database_url(raw_db)

    if not normalized_db:
        raise RuntimeError(
            "DATABASE_URL is not configured. Copy backend/.env.example to backend/.env "
            "and set your Neon PostgreSQL connection string."
        )

    config["SQLALCHEMY_DATABASE_URI"] = normalized_db

    if env_name == "production" and not testing:
        if _is_placeholder(normalized_db):
            raise RuntimeError("DATABASE_URL contains a placeholder value in production.")
        if _is_placeholder(config.get("SECRET_KEY")):
            raise RuntimeError("SECRET_KEY must be configured with a real secret in production.")
        if _is_placeholder(config.get("JWT_SECRET_KEY")):
            raise RuntimeError("JWT_SECRET_KEY must be configured with a real secret in production.")


def _is_ip_literal(value: str) -> bool:
    try:
        ipaddress.ip_address(value.strip("[]"))
        return True
    except ValueError:
        return False


def _apply_ipv4_hostaddr_on_connect(dialect, conn_rec, cargs, cparams) -> None:
    """Resolve IPv4 hostaddr dynamically per PostgreSQL connect while preserving host for TLS/SNI."""
    if dialect.name != "postgresql" or "hostaddr" in cparams:
        return

    raw_host = cparams.get("host")
    if not isinstance(raw_host, str):
        return
    host = raw_host.strip()
    if not host or "," in host or host.startswith("/") or _is_ip_literal(host):
        return

    port = cparams.get("port") or 5432
    try:
        addr_infos = socket.getaddrinfo(host, port, socket.AF_INET, socket.SOCK_STREAM)
    except OSError:
        return

    ipv4_addrs = list(dict.fromkeys(info[4][0] for info in addr_infos if info[4]))
    if not ipv4_addrs:
        return

    # libpq requires host and hostaddr to have matching comma-separated counts.
    if len(ipv4_addrs) == 1:
        cparams["hostaddr"] = ipv4_addrs[0]
    else:
        cparams["host"] = ",".join([host] * len(ipv4_addrs))
        cparams["hostaddr"] = ",".join(ipv4_addrs)


def configure_ipv4_db_connect(engine: sa.Engine) -> None:
    """Attach the IPv4 hostaddr hook once to a PostgreSQL SQLAlchemy engine."""
    if not sa.event.contains(engine, "do_connect", _apply_ipv4_hostaddr_on_connect):
        sa.event.listen(engine, "do_connect", _apply_ipv4_hostaddr_on_connect)
