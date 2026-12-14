"""Flask application factory for the SavePulse backend."""

from flask import Flask, jsonify, make_response, request
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from app.config import (
    CONFIG_MAP,
    configure_ipv4_db_connect,
    resolve_config_name,
    validate_config,
)
from app.extensions import db, migrate
from app.routes.admin import admin_bp
from app.routes.auth import auth_bp
from app.routes.certificate import certificate_bp
from app.routes.donor import donor_bp
from app.routes.health import health_bp
from app.routes.public import public_bp
from app.services.security import _origin_of, get_allowed_origins


def create_app(config_name: str | None = None, config_overrides: dict | None = None) -> Flask:
    """Create and configure the SavePulse Flask application."""
    app = Flask(__name__)

    resolved_name = resolve_config_name(config_name)
    app.config.from_object(CONFIG_MAP[resolved_name])
    if config_overrides:
        app.config.update(config_overrides)

    validate_config(app.config)

    # Trust proxy headers from Render and Vercel's /api/* reverse proxy.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    db.init_app(app)
    migrate.init_app(app, db)
    if app.config.get("DB_PREFER_IPV4", True):
        with app.app_context():
            configure_ipv4_db_connect(db.engine)

    # Ensure model metadata is registered before Alembic/Flask-Migrate runs.
    from app import models  # noqa: F401

    app.register_blueprint(health_bp)
    app.register_blueprint(auth_bp)
    app.register_blueprint(donor_bp)
    app.register_blueprint(public_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(certificate_bp)
    register_dev_cors(app)
    register_error_handlers(app)

    return app


def register_dev_cors(app: Flask) -> None:
    """Enable credentialed CORS and OPTIONS preflight for trusted dev origins only."""
    if app.config.get("ENV_NAME") != "development":
        return

    @app.before_request
    def _handle_dev_preflight():
        if request.method != "OPTIONS" or not request.path.startswith("/api/"):
            return None

        origin = _origin_of(request.headers.get("Origin"))
        if not origin or origin not in get_allowed_origins():
            return jsonify({"error": "Cross-origin preflight blocked."}), 403

        resp = make_response("", 204)
        resp.headers["Access-Control-Allow-Origin"] = origin
        resp.headers["Access-Control-Allow-Credentials"] = "true"
        resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        resp.headers["Access-Control-Allow-Headers"] = "Content-Type"
        resp.headers["Access-Control-Max-Age"] = "600"
        resp.vary.add("Origin")
        return resp

    @app.after_request
    def _apply_dev_cors_headers(response):
        if not request.path.startswith("/api/"):
            return response

        origin = _origin_of(request.headers.get("Origin"))
        if origin and origin in get_allowed_origins():
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.vary.add("Origin")
        return response


def register_error_handlers(app: Flask) -> None:
    """Return consistent JSON error responses matching frontend expectations."""

    @app.errorhandler(HTTPException)
    def handle_http_exception(exc: HTTPException):
        return jsonify({"error": exc.description or "Request failed."}), exc.code or 500

    @app.errorhandler(Exception)
    def handle_unexpected_exception(exc: Exception):
        app.logger.error("Unhandled server exception (%s)", type(exc).__name__)
        return jsonify({"error": "Internal server error."}), 500
