"""Brevo HTTPS transactional email integration and templates."""

import socket
import sys
import threading
import time
from dataclasses import dataclass
from html import escape
from http.cookiejar import DefaultCookiePolicy

import requests
from flask import current_app
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NameResolutionError, NewConnectionError
from urllib3.util import connection as urllib3_connection

BREVO_API_URL = "https://api.brevo.com/v3/smtp/email"
DEFAULT_BREVO_CONNECT_TIMEOUT_SECONDS = 3.05
DEFAULT_BREVO_READ_TIMEOUT_SECONDS = 10.0
DEFAULT_BREVO_TIMEOUT_SECONDS = 10
_PLACEHOLDER_MARKERS = ("replace-with-", "yourdomain.com")
_DEFAULT_REQUESTS_POST = requests.post
_thread_local = threading.local()


class _IPv4PreferredHTTPSConnection(HTTPSConnection):
    """HTTPSConnection that tries all IPv4 addresses before IPv6 fallback without global DNS changes."""

    def _new_conn(self) -> socket.socket:
        port = self.port or 443
        try:
            addr_infos = socket.getaddrinfo(
                self.host,
                port,
                socket.AF_UNSPEC,
                socket.SOCK_STREAM,
            )
        except socket.gaierror as exc:
            raise NameResolutionError(self.host, self, exc) from exc

        if not addr_infos:
            raise NameResolutionError(
                self.host,
                self,
                socket.gaierror("getaddrinfo returns an empty list"),
            )

        ordered_infos = sorted(
            addr_infos,
            key=lambda info: 0 if info[0] == socket.AF_INET else 1,
        )
        ordered_ips = list(dict.fromkeys(info[4][0] for info in ordered_infos if info[4]))

        last_exc: OSError | None = None
        for ip_addr in ordered_ips:
            try:
                sock = urllib3_connection.create_connection(
                    (ip_addr, port),
                    self.timeout,
                    source_address=self.source_address,
                    socket_options=self.socket_options,
                )
                sys.audit("http.client.connect", self, self.host, port)
                return sock
            except OSError as exc:
                last_exc = exc

        if isinstance(last_exc, TimeoutError):
            raise ConnectTimeoutError(
                self,
                f"Connection to {self.host} timed out. (connect timeout={self.timeout})",
            ) from last_exc
        if last_exc is not None:
            raise NewConnectionError(
                self, f"Failed to establish a new connection: {last_exc}"
            ) from last_exc
        raise NewConnectionError(self, f"Failed to establish a new connection to {self.host}")


class _IPv4PreferredHTTPSConnectionPool(HTTPSConnectionPool):
    """HTTPSConnectionPool using _IPv4PreferredHTTPSConnection for direct TLS requests."""

    ConnectionCls = _IPv4PreferredHTTPSConnection


class _BrevoHTTPAdapter(HTTPAdapter):
    """Adapter preferring IPv4 for direct HTTPS pools while leaving proxy routing unmodified."""

    def __init__(self, prefer_ipv4: bool = True, **kwargs):
        self.prefer_ipv4 = prefer_ipv4
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        if self.prefer_ipv4:
            self.poolmanager.pool_classes_by_scheme = {
                **self.poolmanager.pool_classes_by_scheme,
                "https": _IPv4PreferredHTTPSConnectionPool,
            }


def _build_brevo_session(prefer_ipv4: bool = True) -> requests.Session:
    session = requests.Session()
    # Keep trust_env=True for HTTPS_PROXY compatibility; disable cross-request cookie storage.
    session.trust_env = True
    session.cookies.set_policy(DefaultCookiePolicy(allowed_domains=[]))
    if prefer_ipv4:
        session.mount("https://", _BrevoHTTPAdapter(prefer_ipv4=True))
    return session


def _get_brevo_session(prefer_ipv4: bool = True) -> requests.Session:
    attr = "session_v4" if prefer_ipv4 else "session_default"
    session = getattr(_thread_local, attr, None)
    if session is None:
        session = _build_brevo_session(prefer_ipv4=prefer_ipv4)
        setattr(_thread_local, attr, session)
    return session


def _get_brevo_timeout() -> tuple[float, float]:
    explicit_timeout = current_app.config.get("BREVO_TIMEOUT_SECONDS")
    if isinstance(explicit_timeout, (tuple, list)) and len(explicit_timeout) == 2:
        return (float(explicit_timeout[0]), float(explicit_timeout[1]))

    connect_timeout = float(
        current_app.config.get(
            "BREVO_CONNECT_TIMEOUT_SECONDS", DEFAULT_BREVO_CONNECT_TIMEOUT_SECONDS
        )
    )
    if explicit_timeout is not None:
        read_timeout = float(explicit_timeout)
    else:
        read_timeout = float(
            current_app.config.get(
                "BREVO_READ_TIMEOUT_SECONDS", DEFAULT_BREVO_READ_TIMEOUT_SECONDS
            )
        )
    return (connect_timeout, read_timeout)


@dataclass(frozen=True)
class EmailResult:
    """Explicit outcome of an email delivery attempt via Brevo."""

    sent: bool
    status_code: int | None = None
    message_id: str | None = None
    error: str | None = None


def _is_placeholder(value: str | None) -> bool:
    if not value or not value.strip():
        return True
    lowered = value.strip().lower()
    return any(marker in lowered for marker in _PLACEHOLDER_MARKERS)


def is_email_configured() -> bool:
    """Return True only when real Brevo API credentials and sender email are configured."""
    api_key = current_app.config.get("BREVO_API_KEY")
    sender_email = current_app.config.get("BREVO_SENDER_EMAIL")
    return not _is_placeholder(api_key) and not _is_placeholder(sender_email)


def _wrap_html(title: str, body_html: str) -> str:
    safe_title = escape(title)
    return (
        "<!doctype html><html><body style=\"margin:0;padding:24px;background:#FFE4E6;"
        "font-family:Arial,Helvetica,sans-serif;color:#140306;\">"
        "<div style=\"max-width:560px;margin:0 auto;background:#FFFFFF;border-radius:16px;"
        "padding:28px;border:1px solid rgba(20,3,6,0.12);\">"
        "<p style=\"margin:0 0 12px;font-size:13px;font-weight:700;letter-spacing:0.08em;"
        "text-transform:uppercase;color:#D7192A;\">SavePulse</p>"
        f"<h1 style=\"margin:0 0 16px;font-size:22px;line-height:1.25;color:#3A0711;\">{safe_title}</h1>"
        f"{body_html}"
        "<p style=\"margin:24px 0 0;font-size:12px;color:#6b5257;\">"
        "Voluntary blood donation · free · safe</p>"
        "</div></body></html>"
    )


def render_otp_email(
    code: str,
    purpose: str = "login",
    expiry_minutes: int | None = None,
) -> tuple[str, str, str]:
    """Build (subject, html_content, text_content) for registration or login OTP emails."""
    minutes = (
        expiry_minutes
        if expiry_minutes is not None
        else int(current_app.config.get("OTP_EXPIRY_MINUTES", 10))
    )
    safe_code = escape(code)

    if purpose == "register":
        subject = f"{code} is your SavePulse verification code"
        heading = "Verify your email to join SavePulse"
        intro = "Enter this 6-digit code to finish creating your donor account:"
    else:
        subject = f"{code} is your SavePulse login code"
        heading = "Your SavePulse login code"
        intro = "Enter this 6-digit code to sign in to your SavePulse donor account:"

    body_html = (
        f"<p style=\"margin:0 0 16px;font-size:15px;line-height:1.5;\">{escape(intro)}</p>"
        f"<p style=\"margin:0 0 16px;padding:14px 20px;background:#FFE4E6;border-radius:12px;"
        f"font-family:monospace;font-size:28px;font-weight:700;letter-spacing:6px;"
        f"text-align:center;color:#3A0711;\">{safe_code}</p>"
        f"<p style=\"margin:0;font-size:14px;color:#553b40;\">"
        f"This code expires in {minutes} minutes. If you did not request it, you can ignore this email.</p>"
    )
    html_content = _wrap_html(heading, body_html)
    text_content = (
        f"{heading}\n\n"
        f"{intro}\n"
        f"Code: {code}\n\n"
        f"This code expires in {minutes} minutes. If you did not request it, you can ignore this email."
    )
    return subject, html_content, text_content


def render_blood_request_email(
    blood_group: str,
    units: int,
    hospital: str,
    city: str,
    urgency: str,
    needed_by: str | None = None,
    ref_code: str | None = None,
    donor_name: str | None = None,
    action_url: str | None = None,
) -> tuple[str, str, str]:
    """Build (subject, html_content, text_content) for matching donor blood request alerts.

    Patient names and requester contact numbers are intentionally omitted until a donor logs
    in and confirms they can help, matching the privacy notice and dashboard workflow.
    """
    urgency_label = urgency.strip().capitalize() if urgency else "Urgent"
    unit_word = "unit" if units == 1 else "units"

    origin = (action_url or current_app.config.get("FRONTEND_ORIGIN") or "").strip().rstrip("/")
    target_url = f"{origin}/account#requests" if origin else ""

    subject = f"{urgency_label}: {blood_group} blood needed in {city} ({units} {unit_word})"
    greeting = f"Hello {donor_name.strip()}," if donor_name and donor_name.strip() else "Hello,"

    details_rows = [
        ("Blood group needed", blood_group),
        ("Units needed", f"{units} {unit_word}"),
        ("Hospital", hospital),
        ("City", city),
        ("Urgency", urgency_label),
    ]
    if needed_by:
        details_rows.append(("Needed by", needed_by))
    if ref_code:
        details_rows.append(("Reference", ref_code))

    rows_html = "".join(
        f"<tr><td style=\"padding:6px 12px 6px 0;font-size:14px;color:#553b40;\">{escape(k)}</td>"
        f"<td style=\"padding:6px 0;font-size:14px;font-weight:600;\">{escape(str(v))}</td></tr>"
        for k, v in details_rows
    )
    cta_html = (
        f"<p style=\"margin:20px 0 0;\"><a href=\"{escape(target_url)}\" "
        "style=\"display:inline-block;padding:12px 22px;border-radius:999px;background:#D7192A;"
        "color:#FFFFFF;text-decoration:none;font-weight:600;font-size:15px;\">"
        "Respond on SavePulse</a></p>"
        if target_url
        else ""
    )
    body_html = (
        f"<p style=\"margin:0 0 12px;font-size:15px;\">{escape(greeting)}</p>"
        "<p style=\"margin:0 0 16px;font-size:15px;line-height:1.5;\">"
        "A patient near you needs a blood group that matches yours. "
        "Log in to your SavePulse account and tap <b>I can help</b> only if you can reach the hospital.</p>"
        f"<table style=\"border-collapse:collapse;width:100%;\">{rows_html}</table>"
        f"{cta_html}"
    )
    html_content = _wrap_html(f"{blood_group} needed in {city}", body_html)

    lines = [
        greeting,
        "",
        "A patient near you needs a blood group that matches yours.",
        *[f"{k}: {v}" for k, v in details_rows],
    ]
    if target_url:
        lines.extend(["", f"Respond on SavePulse: {target_url}"])
    text_content = "\n".join(lines)
    return subject, html_content, text_content


def render_request_receipt_email(
    ref_code: str,
    blood_group: str,
    units: int,
    hospital: str,
    city: str,
    urgency: str,
    needed_by: str | None = None,
    contact_name: str | None = None,
) -> tuple[str, str, str]:
    """Build (subject, html_content, text_content) confirming a posted SOS blood request."""
    urgency_label = urgency.strip().capitalize() if urgency else "Urgent"
    unit_word = "unit" if units == 1 else "units"
    greeting = f"Hello {contact_name.strip()}," if contact_name and contact_name.strip() else "Hello,"

    subject = f"SavePulse request received · {ref_code}"
    rows = [
        ("Reference", ref_code),
        ("Blood group", blood_group),
        ("Units needed", f"{units} {unit_word}"),
        ("Hospital", hospital),
        ("City", city),
        ("Urgency", urgency_label),
    ]
    if needed_by:
        rows.append(("Needed by", needed_by))

    rows_html = "".join(
        f"<tr><td style=\"padding:6px 12px 6px 0;font-size:14px;color:#553b40;\">{escape(k)}</td>"
        f"<td style=\"padding:6px 0;font-size:14px;font-weight:600;\">{escape(str(v))}</td></tr>"
        for k, v in rows
    )
    body_html = (
        f"<p style=\"margin:0 0 12px;font-size:15px;\">{escape(greeting)}</p>"
        "<p style=\"margin:0 0 16px;font-size:15px;line-height:1.5;\">"
        "We received your blood request. Our team checks it with the hospital first, "
        "then emails matching donors nearby. In an emergency, also contact the hospital's blood bank directly.</p>"
        f"<table style=\"border-collapse:collapse;width:100%;\">{rows_html}</table>"
    )
    html_content = _wrap_html(f"Request {ref_code} received", body_html)
    text_content = "\n".join(
        [
            greeting,
            "",
            "We received your blood request. Our team checks it with the hospital first, "
            "then emails matching donors nearby.",
            *[f"{k}: {v}" for k, v in rows],
        ]
    )
    return subject, html_content, text_content


def send_request_receipt_email(
    to_email: str,
    ref_code: str,
    blood_group: str,
    units: int,
    hospital: str,
    city: str,
    urgency: str,
    needed_by: str | None = None,
    contact_name: str | None = None,
) -> EmailResult:
    """Render and send a confirmation email to the blood request contact."""
    subject, html_content, text_content = render_request_receipt_email(
        ref_code=ref_code,
        blood_group=blood_group,
        units=units,
        hospital=hospital,
        city=city,
        urgency=urgency,
        needed_by=needed_by,
        contact_name=contact_name,
    )
    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
        to_name=contact_name,
    )


def render_booking_confirmation_email(
    place: str,
    kind: str,
    city: str,
    starts_at_display: str,
    address: str | None = None,
    donor_name: str | None = None,
) -> tuple[str, str, str]:
    """Build (subject, html_content, text_content) confirming a donor slot booking."""
    greeting = f"Hello {donor_name.strip()}," if donor_name and donor_name.strip() else "Hello,"
    subject = f"Slot booked · {place} ({starts_at_display})"
    location = f"{address.strip()}, {city}" if address and address.strip() else city

    rows = [
        ("Place", f"{place} ({kind})"),
        ("When (IST)", starts_at_display),
        ("Location", location),
    ]
    rows_html = "".join(
        f"<tr><td style=\"padding:6px 12px 6px 0;font-size:14px;color:#553b40;\">{escape(k)}</td>"
        f"<td style=\"padding:6px 0;font-size:14px;font-weight:600;\">{escape(str(v))}</td></tr>"
        for k, v in rows
    )
    body_html = (
        f"<p style=\"margin:0 0 12px;font-size:15px;\">{escape(greeting)}</p>"
        "<p style=\"margin:0 0 16px;font-size:15px;line-height:1.5;\">"
        "Your donation slot is booked. Please eat a proper meal, drink water, and bring a photo ID. "
        "The blood bank will perform a quick screening on arrival to confirm you can donate on the day.</p>"
        f"<table style=\"border-collapse:collapse;width:100%;\">{rows_html}</table>"
    )
    html_content = _wrap_html("Your donation slot is booked", body_html)
    text_content = "\n".join(
        [
            greeting,
            "",
            "Your donation slot is booked. Eat a proper meal, drink water, and bring a photo ID.",
            *[f"{k}: {v}" for k, v in rows],
            "",
            "Note: The blood bank checks haemoglobin, blood pressure, and weight on the day.",
        ]
    )
    return subject, html_content, text_content


def send_booking_confirmation_email(
    to_email: str,
    place: str,
    kind: str,
    city: str,
    starts_at_display: str,
    address: str | None = None,
    donor_name: str | None = None,
) -> EmailResult:
    """Render and send a donation slot booking confirmation email via Brevo."""
    subject, html_content, text_content = render_booking_confirmation_email(
        place=place,
        kind=kind,
        city=city,
        starts_at_display=starts_at_display,
        address=address,
        donor_name=donor_name,
    )
    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
        to_name=donor_name,
    )


def send_email(
    to_email: str,
    subject: str,
    html_content: str,
    text_content: str | None = None,
    to_name: str | None = None,
) -> EmailResult:
    """Send a transactional email through the Brevo v3 HTTPS API."""
    clean_to = (to_email or "").strip()
    if not clean_to:
        return EmailResult(sent=False, error="Recipient email is required.")

    if not is_email_configured():
        return EmailResult(sent=False, error="Brevo email service is not configured.")

    api_key = str(current_app.config["BREVO_API_KEY"]).strip()
    sender_email = str(current_app.config["BREVO_SENDER_EMAIL"]).strip()
    sender_name = str(current_app.config.get("BREVO_SENDER_NAME") or "SavePulse").strip()
    prefer_ipv4 = bool(current_app.config.get("BREVO_PREFER_IPV4", True))
    timeout = _get_brevo_timeout()

    recipient = {"email": clean_to}
    if to_name and to_name.strip():
        recipient["name"] = to_name.strip()

    payload: dict = {
        "sender": {"name": sender_name, "email": sender_email},
        "to": [recipient],
        "subject": subject,
        "htmlContent": html_content,
    }
    if text_content:
        payload["textContent"] = text_content

    headers = {
        "accept": "application/json",
        "content-type": "application/json",
        "api-key": api_key,
    }

    outcome = "error"
    exc_name = "none"
    status_label: int | str = "none"
    brevo_post_ms: float | None = None
    t_post_start = time.perf_counter()
    try:
        if requests.post is not _DEFAULT_REQUESTS_POST:
            response = requests.post(
                BREVO_API_URL,
                json=payload,
                headers=headers,
                timeout=timeout,
            )
        else:
            response = _get_brevo_session(prefer_ipv4=prefer_ipv4).post(
                BREVO_API_URL,
                json=payload,
                headers=headers,
                timeout=timeout,
            )
        brevo_post_ms = (time.perf_counter() - t_post_start) * 1000.0
        status_label = response.status_code
        outcome = "ok" if 200 <= response.status_code < 300 else "http_error"
    except requests.RequestException as exc:
        brevo_post_ms = (time.perf_counter() - t_post_start) * 1000.0
        outcome = "exception"
        exc_name = type(exc).__name__
        # Log only the exception class name so API keys, OTPs, and recipient addresses never leak.
        current_app.logger.error(
            "Brevo email request failed (%s) elapsed_ms=%.2f",
            exc_name,
            brevo_post_ms,
        )
        return EmailResult(sent=False, error="Email provider request failed.")
    finally:
        if brevo_post_ms is None:
            brevo_post_ms = (time.perf_counter() - t_post_start) * 1000.0
        current_app.logger.info(
            "perf.brevo_post outcome=%s status=%s exc=%s elapsed_ms=%.2f",
            outcome,
            status_label,
            exc_name,
            brevo_post_ms,
        )

    if not (200 <= response.status_code < 300):
        current_app.logger.error(
            "Brevo email rejected with HTTP %s elapsed_ms=%.2f",
            response.status_code,
            brevo_post_ms,
        )
        return EmailResult(
            sent=False,
            status_code=response.status_code,
            error=f"Email provider returned HTTP {response.status_code}.",
        )

    message_id = None
    try:
        data = response.json()
        if isinstance(data, dict):
            raw_id = data.get("messageId")
            message_id = str(raw_id) if raw_id else None
    except ValueError:
        message_id = None

    return EmailResult(sent=True, status_code=response.status_code, message_id=message_id)


def send_otp_email(
    to_email: str,
    code: str,
    purpose: str = "login",
    to_name: str | None = None,
) -> EmailResult:
    """Render and send a 6-digit OTP email via Brevo."""
    subject, html_content, text_content = render_otp_email(code=code, purpose=purpose)
    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
        to_name=to_name,
    )


def send_blood_request_email(
    to_email: str,
    blood_group: str,
    units: int,
    hospital: str,
    city: str,
    urgency: str,
    needed_by: str | None = None,
    ref_code: str | None = None,
    donor_name: str | None = None,
    action_url: str | None = None,
) -> EmailResult:
    """Render and send a matching blood request alert email via Brevo."""
    subject, html_content, text_content = render_blood_request_email(
        blood_group=blood_group,
        units=units,
        hospital=hospital,
        city=city,
        urgency=urgency,
        needed_by=needed_by,
        ref_code=ref_code,
        donor_name=donor_name,
        action_url=action_url,
    )
    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
        to_name=donor_name,
    )


def render_camp_receipt_email(
    ref_code: str,
    org_name: str,
    city: str,
    expected_donors: int,
    preferred_date: str | None = None,
    address: str | None = None,
    contact_name: str | None = None,
) -> tuple[str, str, str]:
    """Build (subject, html_content, text_content) confirming a camp hosting inquiry."""
    greeting = f"Hello {contact_name.strip()}," if contact_name and contact_name.strip() else "Hello,"
    subject = f"SavePulse camp request received · {ref_code}"

    rows = [
        ("Reference", ref_code),
        ("Organisation", org_name),
        ("City", city),
        ("Expected donors", str(expected_donors)),
        ("Preferred date", preferred_date or "Flexible"),
    ]
    if address and address.strip():
        rows.append(("Address", address.strip()))

    rows_html = "".join(
        f"<tr><td style=\"padding:6px 12px 6px 0;font-size:14px;color:#553b40;\">{escape(k)}</td>"
        f"<td style=\"padding:6px 0;font-size:14px;font-weight:600;\">{escape(str(v))}</td></tr>"
        for k, v in rows
    )
    body_html = (
        f"<p style=\"margin:0 0 12px;font-size:15px;\">{escape(greeting)}</p>"
        "<p style=\"margin:0 0 16px;font-size:15px;line-height:1.5;\">"
        "We received your blood donation camp request. Our team will reach out within two "
        "working days to coordinate the date, venue requirements, and licensed blood bank team.</p>"
        f"<table style=\"border-collapse:collapse;width:100%;\">{rows_html}</table>"
    )
    html_content = _wrap_html(f"Camp request {ref_code} received", body_html)
    text_content = "\n".join(
        [
            greeting,
            "",
            "We received your blood donation camp request and will reach out within two working days.",
            *[f"{k}: {v}" for k, v in rows],
        ]
    )
    return subject, html_content, text_content


def send_camp_receipt_email(
    to_email: str,
    ref_code: str,
    org_name: str,
    city: str,
    expected_donors: int,
    preferred_date: str | None = None,
    address: str | None = None,
    contact_name: str | None = None,
) -> EmailResult:
    """Render and send a camp request confirmation email via Brevo."""
    subject, html_content, text_content = render_camp_receipt_email(
        ref_code=ref_code,
        org_name=org_name,
        city=city,
        expected_donors=expected_donors,
        preferred_date=preferred_date,
        address=address,
        contact_name=contact_name,
    )
    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
        to_name=contact_name,
    )


def render_camp_status_email(
    ref_code: str,
    org_name: str,
    status: str,
    city: str,
    preferred_date: str | None = None,
    contact_name: str | None = None,
) -> tuple[str, str, str]:
    """Build (subject, html_content, text_content) when a camp request is scheduled or declined."""
    greeting = f"Hello {contact_name.strip()}," if contact_name and contact_name.strip() else "Hello,"
    clean_status = status.strip().lower()

    if clean_status == "scheduled":
        subject = f"SavePulse camp scheduled · {ref_code}"
        heading = f"Camp {ref_code} confirmed & scheduled"
        summary_text = (
            f"Good news! Your blood donation camp request for {org_name} in {city} has been scheduled. "
            "Our coordinator will share final logistics and donor sign-up slots shortly."
        )
    else:
        subject = f"Update on SavePulse camp request · {ref_code}"
        heading = f"Update on camp request {ref_code}"
        summary_text = (
            f"Thank you for offering to host a blood donation camp with {org_name} in {city}. "
            "Unfortunately we are unable to schedule this camp at the moment."
        )

    rows = [
        ("Reference", ref_code),
        ("Organisation", org_name),
        ("City", city),
        ("Preferred date", preferred_date or "Flexible"),
        ("Status", clean_status.capitalize()),
    ]
    rows_html = "".join(
        f"<tr><td style=\"padding:6px 12px 6px 0;font-size:14px;color:#553b40;\">{escape(k)}</td>"
        f"<td style=\"padding:6px 0;font-size:14px;font-weight:600;\">{escape(str(v))}</td></tr>"
        for k, v in rows
    )
    body_html = (
        f"<p style=\"margin:0 0 12px;font-size:15px;\">{escape(greeting)}</p>"
        f"<p style=\"margin:0 0 16px;font-size:15px;line-height:1.5;\">{escape(summary_text)}</p>"
        f"<table style=\"border-collapse:collapse;width:100%;\">{rows_html}</table>"
    )
    html_content = _wrap_html(heading, body_html)
    text_content = "\n".join(
        [
            greeting,
            "",
            summary_text,
            *[f"{k}: {v}" for k, v in rows],
        ]
    )
    return subject, html_content, text_content


def send_camp_status_email(
    to_email: str,
    ref_code: str,
    org_name: str,
    status: str,
    city: str,
    preferred_date: str | None = None,
    contact_name: str | None = None,
) -> EmailResult:
    """Render and send a camp approval/declination notification email via Brevo."""
    subject, html_content, text_content = render_camp_status_email(
        ref_code=ref_code,
        org_name=org_name,
        status=status,
        city=city,
        preferred_date=preferred_date,
        contact_name=contact_name,
    )
    return send_email(
        to_email=to_email,
        subject=subject,
        html_content=html_content,
        text_content=text_content,
        to_name=contact_name,
    )
