from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from app.core.config import get_settings
from app.services.alerts import send_telegram_alert

logger = logging.getLogger(__name__)
settings = get_settings()

_DEFAULT_FAILURE_THRESHOLD = 5
_DEFAULT_COOLDOWN_SECONDS = 120

_USER_ERROR_HINTS = (
    "invalid phone",
    "invalid number",
    "invalid recipient",
    "invalid msisdn",
)

_TRANSPORT_TIMEOUT_HINTS = (
    "timeout",
    "timed out",
    "connecterror",
    "readerror",
    "connection error",
    "connection reset",
    "service unavailable",
    "bad gateway",
    "502",
    "503",
    "504",
)

_lock = threading.Lock()
_failures: dict[str, int] = {}
_open_until: dict[str, float] = {}
_redis_client = None
_redis_checked = False


def _get_redis():
    global _redis_client, _redis_checked
    if _redis_checked:
        return _redis_client
    _redis_checked = True
    url = (getattr(settings, "redis_url", "") or "").strip()
    if not url:
        return None
    try:
        import redis
        client = redis.from_url(url, socket_connect_timeout=1, socket_timeout=1, decode_responses=True)
        client.ping()
        _redis_client = client
    except Exception as exc:
        logger.debug("Circuit breaker using in-memory store (Redis unavailable: %s)", exc)
        _redis_client = None
    return _redis_client


def _norm(provider: Optional[str]) -> str:
    return str(provider or "").strip().lower()


def is_circuit_open(provider: Optional[str]) -> bool:
    name = _norm(provider)
    if not name:
        return False

    r = _get_redis()
    if r is not None:
        try:
            return bool(r.exists(f"cb:open:{name}"))
        except Exception:
            pass

    now = time.monotonic()
    with _lock:
        until = _open_until.get(name, 0.0)
        if until > now:
            return True
        if name in _open_until:
            del _open_until[name]
            _failures.pop(name, None)
        return False


def record_provider_outcome(
    provider: Optional[str],
    result: Optional[dict],
    failure_threshold: int = _DEFAULT_FAILURE_THRESHOLD,
    cooldown_seconds: int = _DEFAULT_COOLDOWN_SECONDS,
) -> None:
    name = _norm(provider)
    if not name or not isinstance(result, dict):
        return

    status = str(result.get("status") or "").strip().lower()
    err = str(result.get("error") or result.get("message") or "").strip().lower()

    if status == "success":
        r = _get_redis()
        if r is not None:
            try:
                r.delete(f"cb:fail:{name}", f"cb:open:{name}")
            except Exception:
                pass
        with _lock:
            _failures.pop(name, None)
            _open_until.pop(name, None)
        return

    should_count = False
    if status == "failed":
        if not any(hint in err for hint in _USER_ERROR_HINTS):
            should_count = True
    elif status == "pending":
        if any(hint in err for hint in _TRANSPORT_TIMEOUT_HINTS):
            should_count = True

    if not should_count:
        return

    r = _get_redis()
    if r is not None:
        try:
            fail_key = f"cb:fail:{name}"
            count = int(r.incr(fail_key))
            if count == 1:
                r.expire(fail_key, max(60, cooldown_seconds))
            if count >= failure_threshold:
                r.setex(f"cb:open:{name}", cooldown_seconds, "1")
                r.delete(fail_key)
                logger.warning(
                    "Circuit breaker OPENED for provider '%s' for %ds after %d consecutive failures",
                    name, cooldown_seconds, count,
                )
                send_telegram_alert(
                    f"Circuit Breaker OPENED for {name.upper()} ({cooldown_seconds}s) after {count} consecutive failures. Routing to fallback."
                )
            return
        except Exception:
            pass

    with _lock:
        count = _failures.get(name, 0) + 1
        if count >= failure_threshold:
            _open_until[name] = time.monotonic() + cooldown_seconds
            _failures.pop(name, None)
            logger.warning(
                "Circuit breaker OPENED for provider '%s' for %ds after %d consecutive failures",
                name, cooldown_seconds, count,
            )
            send_telegram_alert(
                f"Circuit Breaker OPENED for {name.upper()} ({cooldown_seconds}s) after {count} consecutive failures. Routing to fallback."
            )
        else:
            _failures[name] = count


def select_provider_with_circuit_breaker(
    primary_provider: Optional[str],
    primary_plan_id: Optional[str],
    fallback_provider: Optional[str],
    fallback_plan_id: Optional[str],
) -> tuple[Optional[str], Optional[str], bool]:
    """Return (chosen_provider, chosen_plan_id, bypassed_primary)."""
    primary = _norm(primary_provider)
    fallback = _norm(fallback_provider)
    if primary and fallback and primary != fallback:
        if is_circuit_open(primary) and not is_circuit_open(fallback):
            logger.warning(
                "Circuit breaker active for '%s'; routing directly to fallback '%s'",
                primary, fallback,
            )
            return fallback, (fallback_plan_id or primary_plan_id), True
    return primary_provider, primary_plan_id, False


def reset_circuit_breakers() -> None:
    """Clear all in-memory circuit breaker state (useful in tests)."""
    with _lock:
        _failures.clear()
        _open_until.clear()
