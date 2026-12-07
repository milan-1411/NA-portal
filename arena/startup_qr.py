"""Personal startup QR codes: images, bulk zip, and email delivery.

The QR code holds only a link with the startup's random token, for example
https://<site>/d/s/<token>/. It contains no name, email or other personal data. Opening the link
needs a registration-desk login, so a startup scanning its own code sees only the login page.
"""
import csv
import io
import zipfile

import segno
from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escape


def site_base(request=None):
    if settings.SITE_URL:
        return settings.SITE_URL
    if request is not None:
        return request.build_absolute_uri("/").rstrip("/")
    return ""


def qr_link(startup, request=None):
    return site_base(request) + reverse("desk_scan_token", args=[startup.qr_token])


def qr_image_url(startup, request=None):
    """Public link to the startup's QR picture, for mail merge (e.g. =IMAGE(url) in Google Sheets)."""
    return site_base(request) + reverse("startup_qr_image", args=[startup.qr_token])


def qr_xlsx(startups, request=None):
    """The startup list with each startup's own QR code, as an Excel sheet for mail merge."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    wb = Workbook()
    ws = wb.active
    ws.title = "Startups"
    ws.append(["Registration ID", "Startup Name", "Sector", "Contact Name", "Email", "Phone", "Team size",
               "Co-founders", "QR image link", "QR code (shows in Google Sheets / Excel 365)", "QR emailed"])
    for c in ws[1]:
        c.font = Font(bold=True)
    for s in startups:
        url = qr_image_url(s, request)
        ws.append([s.registration_id, s.name, s.sector.name, s.contact_name, s.email, s.phone, s.team_size,
                   ", ".join(p.get("name", "") for p in s.cofounders or [] if p.get("name")), url,
                   f'=IMAGE("{url}")',
                   timezone.localtime(s.qr_emailed_at).strftime("%d %b %H:%M") if s.qr_emailed_at else ""])
        ws.row_dimensions[ws.max_row].height = 80
    for col, w in zip("ABCDEFGHIJK", (14, 30, 22, 24, 30, 16, 10, 40, 60, 22, 14)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "C2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def qr_png(startup, request=None, scale=8):
    buf = io.BytesIO()
    segno.make(qr_link(startup, request), error="m").save(buf, kind="png", scale=scale, border=4)
    return buf.getvalue()


def qr_svg_inline(startup, request=None, scale=5):
    return segno.make(qr_link(startup, request), error="m").svg_inline(scale=scale)


def qr_filename(startup):
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in startup.registration_id)
    return f"QR_{safe}.png"


def qr_zip(startups, request=None):
    """A zip of every startup's QR PNG plus index.csv (for mail merge or printing)."""
    buf = io.BytesIO()
    index = io.StringIO()
    w = csv.writer(index)
    w.writerow(["Registration ID", "Startup Name", "Sector", "Contact Name", "Email", "QR file", "QR image link"])
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for s in startups:
            name = qr_filename(s)
            z.writestr(name, qr_png(s, request))
            w.writerow([s.registration_id, s.name, s.sector.name, s.contact_name, s.email, name, qr_image_url(s, request)])
        z.writestr("index.csv", index.getvalue())
    return buf.getvalue()


def build_email(startup, event, request=None, to=None):
    greeting = startup.contact_name or startup.name
    subject = f"Your check-in QR code for {event.name}"
    text = (
        f"Hello {greeting},\n\n"
        f"Here is the personal check-in QR code for {startup.name} (registration ID {startup.registration_id}) "
        f"for {event.name}.\n\n"
        "Please show this QR code at the registration desk when you arrive. It is attached to this email "
        "as an image. Keep it private: it is unique to your startup.\n\n"
        "See you at the Networking Arena."
    )
    html = (
        f"<p>Hello {escape(greeting)},</p>"
        f"<p>Here is the personal check-in QR code for <strong>{escape(startup.name)}</strong> "
        f"(registration ID {escape(startup.registration_id)}) for {escape(event.name)}.</p>"
        "<p>Please show this QR code at the registration desk when you arrive. It is attached to this "
        "email as an image. Keep it private: it is unique to your startup.</p>"
        "<p>See you at the Networking Arena.</p>"
    )
    msg = EmailMultiAlternatives(subject, text, settings.DEFAULT_FROM_EMAIL, [to or startup.email])
    msg.attach_alternative(html, "text/html")
    msg.attach(qr_filename(startup), qr_png(startup, request), "image/png")
    return msg


def email_configured():
    return settings.EMAIL_PROVIDER in ("smtp", "resend")


def send_qr_emails(startups, event, request=None, mark=True):
    """Email each startup its QR code over one connection. Returns (sent, failures)."""
    sent, failures = 0, []
    connection = get_connection(fail_silently=False)
    try:
        connection.open()
        for s in startups:
            if not s.email:
                failures.append((s, "no email address"))
                continue
            try:
                connection.send_messages([build_email(s, event, request)])
            except Exception as e:  # report and carry on with the rest
                failures.append((s, str(e)[:200]))
                continue
            sent += 1
            if mark:
                s.qr_emailed_at = timezone.now()
                s.save(update_fields=["qr_emailed_at"])
    finally:
        try:
            connection.close()
        except Exception:
            pass
    return sent, failures
