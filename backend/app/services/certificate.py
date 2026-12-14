"""PDF generation service for SavePulse donor donation certificates."""

from datetime import date
from decimal import Decimal
from io import BytesIO
import re

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.utils import simpleSplit
from reportlab.pdfgen import canvas

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_SAFE_CODE_RE = re.compile(r"[^A-Za-z0-9_-]")


def _clean_pdf_text(raw: object, max_len: int = 120) -> str:
    """Normalize arbitrary strings to single-line WinAnsi-safe text for PDF canvas drawing."""
    if raw is None:
        return ""
    text = _CTRL_RE.sub(" ", str(raw)).strip()
    text = re.sub(r"\s+", " ", text)
    if max_len > 0 and len(text) > max_len:
        text = text[: max_len - 3].rstrip() + "..."
    # Built-in Type1 Helvetica uses cp1252/WinAnsi; replace unsupported glyphs safely so rendering never fails.
    return text.encode("cp1252", errors="replace").decode("cp1252")


def safe_certificate_filename(certificate_code: str) -> str:
    """Return an ASCII-safe PDF filename free of path separators or header injection chars."""
    cleaned = _SAFE_CODE_RE.sub("", (certificate_code or "").strip())
    slug = cleaned[:32] or "record"
    return f"SavePulse-Certificate-{slug}.pdf"


def _format_units_label(units: Decimal | float | int) -> str:
    dec = Decimal(str(units))
    num = int(dec) if dec == dec.to_integral_value() else float(dec)
    unit_word = "unit" if dec == Decimal("1") or dec == Decimal("1.0") else "units"
    return f"{num} {unit_word}"


def generate_donation_certificate_pdf(
    *,
    donor_name: str,
    donor_code: str,
    blood_group: str,
    donated_on: date,
    units: Decimal | float | int,
    place: str,
    certificate_code: str,
) -> bytes:
    """Render a genuine SavePulse voluntary blood donation certificate as a PDF byte string."""
    safe_name = _clean_pdf_text(donor_name, max_len=80) or "Voluntary Donor"
    safe_donor_code = _clean_pdf_text(donor_code, max_len=32)
    safe_group = _clean_pdf_text(blood_group, max_len=8)
    safe_place = _clean_pdf_text(place, max_len=120)
    safe_cert_code = _clean_pdf_text(certificate_code, max_len=32)
    date_label = donated_on.strftime("%d %B %Y")
    units_label = _format_units_label(units)

    buf = BytesIO()
    width, height = landscape(A4)
    pdf = canvas.Canvas(buf, pagesize=(width, height))
    pdf.setTitle(f"SavePulse Donation Certificate {safe_cert_code}")
    pdf.setAuthor("SavePulse")
    pdf.setSubject("Voluntary Blood Donation Appreciation Record")

    maroon = colors.HexColor("#3A0711")
    red = colors.HexColor("#D7192A")
    blush = colors.HexColor("#FFF5F6")
    border_rose = colors.HexColor("#E7B8BE")
    ink = colors.HexColor("#140306")
    muted = colors.HexColor("#5B4247")

    # Background and outer border frame
    pdf.setFillColor(colors.white)
    pdf.rect(0, 0, width, height, fill=1, stroke=0)

    margin = 34
    pdf.setStrokeColor(maroon)
    pdf.setLineWidth(3)
    pdf.rect(margin, margin, width - 2 * margin, height - 2 * margin, fill=0, stroke=1)

    pdf.setStrokeColor(border_rose)
    pdf.setLineWidth(1)
    pdf.rect(
        margin + 10,
        margin + 10,
        width - 2 * (margin + 10),
        height - 2 * (margin + 10),
        fill=0,
        stroke=1,
    )

    # Top header banner
    header_h = 84
    header_y = height - margin - 10 - header_h
    pdf.setFillColor(maroon)
    pdf.rect(margin + 10, header_y, width - 2 * (margin + 10), header_h, fill=1, stroke=0)
    pdf.setFillColor(red)
    pdf.rect(margin + 10, header_y, width - 2 * (margin + 10), 6, fill=1, stroke=0)

    pdf.setFillColor(colors.white)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawCentredString(width / 2, header_y + 54, "SAVEPULSE  ·  VOLUNTARY BLOOD DONATION")
    pdf.setFont("Helvetica-Bold", 24)
    pdf.drawCentredString(width / 2, header_y + 22, "Certificate of Donation Appreciation")

    # Donor recipient block
    pdf.setFillColor(muted)
    pdf.setFont("Helvetica", 12)
    pdf.drawCentredString(width / 2, header_y - 42, "Presented with gratitude to")

    pdf.setFillColor(ink)
    name_font_size = 28 if len(safe_name) <= 32 else 22
    pdf.setFont("Helvetica-Bold", name_font_size)
    pdf.drawCentredString(width / 2, header_y - 78, safe_name)

    pdf.setStrokeColor(red)
    pdf.setLineWidth(1.5)
    pdf.line(width / 2 - 170, header_y - 90, width / 2 + 170, header_y - 90)

    pdf.setFillColor(muted)
    pdf.setFont("Helvetica-Bold", 12)
    pdf.drawCentredString(
        width / 2,
        header_y - 114,
        f"Donor Code: {safe_donor_code}    |    Blood Group: {safe_group}",
    )

    # Confirmed donation record panel
    box_w = width - 2 * (margin + 56)
    box_h = 140
    box_x = margin + 56
    box_y = header_y - 278

    pdf.setFillColor(blush)
    pdf.setStrokeColor(border_rose)
    pdf.setLineWidth(1)
    pdf.roundRect(box_x, box_y, box_w, box_h, 10, fill=1, stroke=1)

    col_left = box_x + 28
    col_right = box_x + box_w * 0.54

    pdf.setFillColor(muted)
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawString(col_left, box_y + 108, "DATE OF DONATION")
    pdf.drawString(col_right, box_y + 108, "UNITS RECORDED")

    pdf.setFillColor(ink)
    pdf.setFont("Helvetica-Bold", 14)
    pdf.drawString(col_left, box_y + 88, date_label)
    pdf.drawString(col_right, box_y + 88, units_label)

    pdf.setFillColor(muted)
    pdf.setFont("Helvetica-Bold", 9)
    pdf.drawString(col_left, box_y + 52, "DONATION CENTRE")
    pdf.drawString(col_right, box_y + 52, "CERTIFICATE REFERENCE")

    pdf.setFillColor(ink)
    pdf.setFont("Helvetica-Bold", 13)
    place_lines = simpleSplit(safe_place, "Helvetica-Bold", 13, box_w * 0.48)
    for idx, line in enumerate(place_lines[:2]):
        pdf.drawString(col_left, box_y + 32 - (idx * 15), line)
    pdf.drawString(col_right, box_y + 32, safe_cert_code)

    # Honest non-official appreciation disclaimer
    disclaimer = (
        "This record acknowledges a voluntary blood donation confirmed on the SavePulse platform "
        "through an administrator or scheduled session. It serves as personal appreciation and "
        "donation history only, and is not an official medical or government blood-bank license."
    )
    pdf.setFillColor(muted)
    pdf.setFont("Helvetica", 9.5)
    disc_lines = simpleSplit(disclaimer, "Helvetica", 9.5, width - 2 * (margin + 56))
    disc_y = box_y - 36
    for idx, line in enumerate(disc_lines):
        pdf.drawCentredString(width / 2, disc_y - (idx * 13), line)

    pdf.showPage()
    pdf.save()
    return buf.getvalue()
