"""Reusable HttpOnly authentication cookie helpers for donor and admin sessions."""

from datetime import timedelta

from flask import Request, Response, current_app, request

DONOR_COOKIE_NAME = "sp_donor"
ADMIN_COOKIE_NAME = "sp_admin"
_VALID_SAMESITE = {"Lax", "Strict", "None"}


def _normalize_samesite(raw: str | None) -> str:
    value = (raw or "Lax").strip().capitalize()
    if value not in _VALID_SAMESITE:
        raise ValueError(f"Invalid COOKIE_SAMESITE value: {raw!r}")
    return value


def get_cookie_settings(max_age: int | None = None) -> dict:
    """Build consistent cookie attributes from Flask configuration."""
    if max_age is None:
        expires = current_app.config.get("JWT_ACCESS_EXPIRES")
        if isinstance(expires, timedelta):
            max_age = max(0, int(expires.total_seconds()))
        else:
            max_age = 7 * 24 * 60 * 60

    return {
        "httponly": True,
        "secure": bool(current_app.config.get("COOKIE_SECURE", False)),
        "samesite": _normalize_samesite(current_app.config.get("COOKIE_SAMESITE", "Lax")),
        "path": "/",
        "max_age": max_age,
    }


def set_auth_cookie(
    response: Response,
    cookie_name: str,
    token: str,
    max_age: int | None = None,
) -> Response:
    """Attach a signed JWT in an HttpOnly cookie on the response."""
    if not token:
        raise ValueError("Cannot set an empty authentication token cookie.")
    settings = get_cookie_settings(max_age=max_age)
    response.set_cookie(cookie_name, token, **settings)
    return response


def clear_auth_cookie(response: Response, cookie_name: str) -> Response:
    """Clear an authentication cookie using matching path and security attributes."""
    settings = get_cookie_settings(max_age=0)
    response.delete_cookie(
        cookie_name,
        path=settings["path"],
        httponly=settings["httponly"],
        secure=settings["secure"],
        samesite=settings["samesite"],
    )
    return response


def set_donor_cookie(response: Response, token: str, max_age: int | None = None) -> Response:
    return set_auth_cookie(response, DONOR_COOKIE_NAME, token, max_age=max_age)


def clear_donor_cookie(response: Response) -> Response:
    return clear_auth_cookie(response, DONOR_COOKIE_NAME)


def set_admin_cookie(response: Response, token: str, max_age: int | None = None) -> Response:
    return set_auth_cookie(response, ADMIN_COOKIE_NAME, token, max_age=max_age)


def clear_admin_cookie(response: Response) -> Response:
    return clear_auth_cookie(response, ADMIN_COOKIE_NAME)


def get_token_from_request(cookie_name: str, req: Request | None = None) -> str | None:
    """Extract a JWT string from the named cookie on an incoming request."""
    target = req or request
    token = target.cookies.get(cookie_name)
    return token.strip() if isinstance(token, str) and token.strip() else None


def get_donor_token_from_request(req: Request | None = None) -> str | None:
    return get_token_from_request(DONOR_COOKIE_NAME, req=req)


def get_admin_token_from_request(req: Request | None = None) -> str | None:
    return get_token_from_request(ADMIN_COOKIE_NAME, req=req)
