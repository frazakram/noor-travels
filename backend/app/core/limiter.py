"""Shared per-IP rate limiter for the endpoints that call a paid external API (LLM, Deepgram STT,
edge-tts, embeddings) and for login/signup — without it a single client (or a buggy retry loop)
can run up real provider costs or hammer passwords with no limit.

Storage: when RATE_LIMIT_STORAGE_URL is set (an Upstash Redis `rediss://` URL) the counters are
shared by every serverless instance, so a limit means what it says. When it is unset (local dev,
tests) or the `redis` package is missing, counters live in memory per instance: that only
throttles rapid-fire abuse against one warm instance, since cold instances start from zero.

Fails open: if Redis is unreachable at request time the limiter swallows the error and counts in
memory instead (event `rate_limit_degraded`), so a Redis outage never 500s the API.
"""

import logging

from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

logger = logging.getLogger(__name__)


def client_ip(request: Request) -> str:
    # Behind Vercel's edge request.client.host is the proxy, which would put every user in one
    # bucket; Vercel sets x-real-ip / x-forwarded-for itself, so those identify the client.
    real_ip = request.headers.get("x-real-ip", "").strip()
    if real_ip:
        return real_ip
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)


def _usable_storage_uri(uri: str) -> str | None:
    """The URI if a shared store can be used, else None (in-memory). Never raises."""
    uri = (uri or "").strip()
    if not uri:
        return None
    if uri.startswith(("redis://", "rediss://")):
        try:
            import redis  # noqa: F401 - optional dependency, checked only so a missing wheel can't break startup
        except ImportError:
            logger.warning(
                "RATE_LIMIT_STORAGE_URL is set but the redis package is missing — using per-instance limits",
                extra={"event": "rate_limit_degraded", "reason": "redis_missing"},
            )
            return None
        return uri
    logger.warning(
        "RATE_LIMIT_STORAGE_URL has an unsupported scheme — using per-instance limits",
        extra={"event": "rate_limit_degraded", "reason": "bad_scheme"},
    )
    return None


def build_limiter(storage_uri: str = "") -> Limiter:
    uri = _usable_storage_uri(storage_uri)
    if uri is None:
        return Limiter(key_func=client_ip)
    try:
        return Limiter(
            key_func=client_ip,
            storage_uri=uri,
            # Short timeouts: a slow Redis must not stall requests. Errors fall back to memory.
            storage_options={"socket_connect_timeout": 1, "socket_timeout": 1},
            swallow_errors=True,
            in_memory_fallback_enabled=True,
        )
    except Exception as exc:  # bad URL, unreachable at construction, ...
        logger.warning(
            "Shared rate-limit store unavailable — using per-instance limits: %s",
            str(exc)[:200],
            extra={"event": "rate_limit_degraded", "reason": type(exc).__name__},
        )
        return Limiter(key_func=client_ip)


def _configured_uri() -> str:
    from app.core.config import get_settings

    return get_settings().rate_limit_storage_url


limiter = build_limiter(_configured_uri())
