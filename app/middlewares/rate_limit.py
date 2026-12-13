from slowapi import Limiter
from slowapi.util import get_remote_address
from fastapi import Request

from app.core.config import get_settings


def get_real_ip(request: Request) -> str:
    forwarded = request.headers.get("X-Forwarded-For")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return get_remote_address(request)


_settings = get_settings()
_storage_uri = (_settings.redis_url or "").strip() or "memory://"

limiter = Limiter(
    key_func=get_real_ip,
    default_limits=["30/minute"],
    storage_uri=_storage_uri,
)
