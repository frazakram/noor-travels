"""Transactional email through the Resend HTTP API (httpx only, no extra dependency).

Never raises: a failed or unconfigured send is logged and reported as False, so callers (the
password-reset flow) answer the same way whether or not mail went out.
"""

import logging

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


def send_password_reset(email: str, token: str, lang: str = "en") -> bool:
    settings = get_settings()
    link = f"{settings.frontend_url.rstrip('/')}/account/reset?token={token}"
    if not settings.resend_api_key.strip():
        # The link is a credential: it is only ever logged on a local SQLite dev setup.
        extra: dict = {"event": "password_reset_not_sent", "reason": "RESEND_API_KEY is not set"}
        if use_sqlite():
            extra["data"] = {"link": link}
        logger.warning("Password reset email not sent: RESEND_API_KEY is not set", extra=extra)
        return False
    subject, text = reset_message(link, lang)
    try:
        response = httpx.post(
            RESEND_URL,
            headers={"Authorization": f"Bearer {settings.resend_api_key.strip()}"},
            json={"from": settings.mail_from, "to": [email], "subject": subject, "text": text},
            timeout=8.0,
        )
        response.raise_for_status()
        return True
    except Exception as exc:
        logger.error(
            "Password reset email failed: %s",
            type(exc).__name__,
            extra={"event": "password_reset_send_failed", "reason": type(exc).__name__},
        )
        return False
