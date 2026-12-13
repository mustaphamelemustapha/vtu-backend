from __future__ import annotations

import logging
import os

import requests

from app.core.config import get_settings

logger = logging.getLogger(__name__)


def send_telegram_alert(message: str) -> bool:
    """Send an operational alert to Telegram if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are configured."""
    settings = get_settings()
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or getattr(settings, "telegram_bot_token", "") or "").strip()
    chat_id = (os.getenv("TELEGRAM_CHAT_ID") or getattr(settings, "telegram_chat_id", "") or "").strip()
    if not token or not chat_id:
        return False

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    try:
        resp = requests.post(
            url,
            json={"chat_id": chat_id, "text": message[:4096], "disable_web_page_preview": True},
            timeout=5,
        )
        if resp.status_code not in (200, 201):
            logger.warning("Telegram alert failed: status=%s body=%s", resp.status_code, resp.text[:200])
            return False
        return True
    except Exception as exc:
        logger.warning("Telegram alert error: %s", exc)
        return False
