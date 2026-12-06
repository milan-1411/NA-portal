"""Send Django email through Resend's HTTPS API, using only the standard library.

Railway blocks SMTP on its Trial and Hobby plans, so this is the default way to email startup
QR codes from Railway. Configure with EMAIL_PROVIDER=resend and RESEND_API_KEY.
"""
import base64
import json
import logging
import time
import urllib.error
import urllib.request

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend

log = logging.getLogger(__name__)
API_URL = "https://api.resend.com/emails"


class ResendBackend(BaseEmailBackend):
    def send_messages(self, email_messages):
        key = getattr(settings, "RESEND_API_KEY", "")
        if not key:
            if not self.fail_silently:
                raise RuntimeError("RESEND_API_KEY is not set.")
            return 0
        sent = 0
        for msg in email_messages:
            payload = {"from": msg.from_email, "to": msg.to, "subject": msg.subject, "text": msg.body}
            if msg.cc:
                payload["cc"] = msg.cc
            if msg.reply_to:
                payload["reply_to"] = msg.reply_to
            for alt, mimetype in getattr(msg, "alternatives", []):
                if mimetype == "text/html":
                    payload["html"] = alt
            attachments = []
            for att in msg.attachments:
                filename, content, _mimetype = att
                if isinstance(content, str):
                    content = content.encode()
                attachments.append({"filename": filename, "content": base64.b64encode(content).decode()})
            if attachments:
                payload["attachments"] = attachments
            req = urllib.request.Request(
                API_URL, data=json.dumps(payload).encode(), method="POST",
                headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json",
                         "User-Agent": "networking-arena-portal"},
            )
            try:
                with urllib.request.urlopen(req, timeout=20) as resp:
                    if 200 <= resp.status < 300:
                        sent += 1
            except urllib.error.HTTPError as e:
                detail = e.read().decode(errors="replace")[:300]
                log.error("Resend refused email to %s: %s %s", msg.to, e.code, detail)
                if not self.fail_silently:
                    raise RuntimeError(f"Resend error {e.code}: {detail}") from e
            except urllib.error.URLError as e:
                log.error("Resend unreachable: %s", e)
                if not self.fail_silently:
                    raise
            time.sleep(0.6)  # stay under Resend's default rate limit
        return sent
