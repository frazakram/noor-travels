"""Transactional email: SMTP (e.g. Gmail) when SMTP_USER/SMTP_PASSWORD are set, else the Resend
HTTP API. Standard library plus httpx only, no extra dependency.

Never raises: a failed or unconfigured send is logged and reported as False, so callers (the
password-reset flow) answer the same way whether or not mail went out.
"""

import logging
import smtplib
from email.message import EmailMessage

import httpx

from app.core.config import get_settings
from app.db import use_sqlite

logger = logging.getLogger(__name__)

RESEND_URL = "https://api.resend.com/emails"

_RESET = {
    "en": (
        "Reset your Noor Safar password",
        "Assalamu alaikum,\n\nUse this link to choose a new Noor Safar password. It works once and expires in 30 minutes:\n\n{link}\n\n"
        "If you did not ask for this, ignore this email; your password stays the same.",
    ),
    "ur": (
        "نور سفر کا پاس ورڈ ری سیٹ کریں",
        "السلام علیکم،\n\nنور سفر کا نیا پاس ورڈ منتخب کرنے کے لیے یہ لنک استعمال کریں۔ یہ صرف ایک بار چلے گا اور 30 منٹ میں ختم ہو جائے گا:\n\n{link}\n\n"
        "اگر آپ نے یہ درخواست نہیں کی تو اس ای میل کو نظر انداز کریں؛ آپ کا پاس ورڈ وہی رہے گا۔",
    ),
    "hi": (
        "नूर सफ़र का पासवर्ड रीसेट करें",
        "अस्सलामु अलैकुम,\n\nनूर सफ़र का नया पासवर्ड चुनने के लिए यह लिंक इस्तेमाल करें। यह सिर्फ़ एक बार काम करेगा और 30 मिनट में समाप्त हो जाएगा:\n\n{link}\n\n"
        "अगर आपने यह अनुरोध नहीं किया है तो इस ईमेल को अनदेखा करें; आपका पासवर्ड वही रहेगा।",
    ),
}


def reset_message(link: str, lang: str) -> tuple[str, str]:
    subject, body = _RESET.get(lang, _RESET["en"])
    return subject, body.format(link=link)


def _smtp_configured(settings) -> bool:
    return bool(str(settings.smtp_user).strip() and str(settings.smtp_password).strip())


def _smtp_sender(settings) -> str:
    """Gmail only sends as the signed-in address (it rewrites any other From), so the default
    Resend sender is replaced by the SMTP account itself."""
    sender = str(settings.mail_from).strip()
    if not sender or "resend.dev" in sender:
        return f"Noor Safar <{str(settings.smtp_user).strip()}>"
    return sender


def _send_smtp(settings, email: str, subject: str, text: str) -> None:
    message = EmailMessage()
    message["From"] = _smtp_sender(settings)
    message["To"] = email
    message["Subject"] = subject
    message.set_content(text)  # UTF-8, so Urdu and Hindi bodies are encoded correctly
    host, port = str(settings.smtp_host).strip(), int(settings.smtp_port)
    smtp_class = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    with smtp_class(host, port, timeout=8) as server:
        if port != 465:
            server.starttls()
        server.login(str(settings.smtp_user).strip(), str(settings.smtp_password).strip())
        server.send_message(message)


def send_password_reset(email: str, token: str, lang: str = "en") -> bool:
    settings = get_settings()
    link = f"{settings.frontend_url.rstrip('/')}/account/reset?token={token}"
    use_smtp = _smtp_configured(settings)
    if not use_smtp and not settings.resend_api_key.strip():
        # The link is a credential: it is only ever logged on a local SQLite dev setup.
        extra: dict = {"event": "password_reset_not_sent", "reason": "no SMTP or Resend credentials are set"}
        if use_sqlite():
            extra["data"] = {"link": link}
        logger.warning("Password reset email not sent: no SMTP or Resend credentials are set", extra=extra)
        return False
    subject, text = reset_message(link, lang)
    try:
        if use_smtp:
            _send_smtp(settings, email, subject, text)
            return True
        response = httpx.post(
            RESEND_URL,
            headers={"Authorization": f"Bearer {settings.resend_api_key.strip()}"},
            json={"from": settings.mail_from, "to": [email], "subject": subject, "text": text},
            timeout=8.0,
        )
        response.raise_for_status()
        return True
    except Exception as exc:
        # What the provider said (never the link or the address) is what tells "bad credentials"
        # from "recipient not allowed" apart in the logs.
        detail = ""
        if isinstance(exc, httpx.HTTPStatusError):
            detail = f"{exc.response.status_code} {exc.response.text[:200]}"
        elif isinstance(exc, smtplib.SMTPResponseException):
            detail = f"{exc.smtp_code} {exc.smtp_error!r}"[:200]
        logger.error(
            "Password reset email failed: %s %s",
            type(exc).__name__,
            detail,
            extra={
                "event": "password_reset_send_failed",
                "reason": type(exc).__name__,
                "transport": "smtp" if use_smtp else "resend",
                "data": {"detail": detail},
            },
        )
        return False
