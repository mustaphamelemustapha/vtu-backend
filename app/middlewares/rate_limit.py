import logging
from slowapi import Limiter
from slowapi.util import get_remote_address
from fastapi import Request

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def get_real_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)


def _resolve_storage_uri(raw_uri: str) -> str:
    uri = (raw_uri or "").strip()
    if not uri:
        return "memory://"
    if uri.startswith(("redis://", "rediss://", "unix://")):
        try:
            import redis
            client = redis.from_url(uri, socket_connect_timeout=2, socket_timeout=2)
            client.ping()
            return uri
        except Exception as exc:
            logger.warning("Redis rate-limit storage unreachable (%s); falling back to memory://", exc)
            return "memory://"
    return uri


_settings = get_settings()
_storage_uri = _resolve_storage_uri(_settings.redis_url)

limiter = Limiter(
    key_func=get_real_ip,
    default_limits=["30/minute"],
    storage_uri=_storage_uri,
    in_memory_fallback_enabled=True,
    swallow_errors=True,
)
