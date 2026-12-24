import logging
from typing import Any, Optional
import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)
_TIMEOUT = httpx.Timeout(connect=5.0, read=25.0, write=10.0, pool=5.0)


class SwitchProvider:
    """Client adapter for the standalone Central VTU Switch."""

    def __init__(self, db=None) -> None:
        settings = get_settings()
        self.base_url = str(getattr(settings, "switch_base_url", "") or "").strip().rstrip("/")
        self.api_key = str(getattr(settings, "switch_api_key", "") or "").strip()

    def _headers(self, idempotency_key: Optional[str] = None) -> dict[str, str]:
        headers = {
            "X-API-Key": self.api_key,
            "Content-Type": "application/json",
        }
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key.strip()
        return headers

    def purchase_network_data(
        self,
        *,
        network: str,
        phone: str,
        plan_id: str,
        client_request_id: str,
    ) -> dict[str, Any]:
        if not self.base_url or not self.api_key:
            return {"status": "failed", "error": "SWITCH_BASE_URL or SWITCH_API_KEY not configured"}

        url = f"{self.base_url}/v1/purchase/data"
        payload = {
            "plan_code": str(plan_id).strip(),
            "phone": str(phone).strip(),
            "network": str(network).strip().lower(),
        }
        try:
            with httpx.Client(timeout=_TIMEOUT) as client:
                resp = client.post(url, json=payload, headers=self._headers(client_request_id))
            data = resp.json() if resp.content else {}
            if resp.status_code in (200, 201):
                st = str(data.get("status") or "").strip().lower()
                sw_ref = str(data.get("reference") or "") or None
                if st == "success":
                    return {"status": "success", "provider_reference": sw_ref, "raw": data}
                if st == "pending":
                    return {"status": "pending", "provider_reference": sw_ref, "raw": data}
                return {
                    "status": "failed",
                    "provider_reference": sw_ref,
                    "error": str(data.get("failure_reason") or "Switch order failed"),
                    "raw": data,
                }
            detail = data.get("detail") if isinstance(data, dict) else resp.text[:200]
            return {"status": "failed", "error": f"Switch HTTP {resp.status_code}: {detail}"}
        except httpx.TimeoutException as exc:
            logger.warning("Switch purchase timeout for ref=%s: %s", client_request_id, exc)
            return {"status": "pending", "error": f"Switch timeout: {exc}"}
        except httpx.HTTPError as exc:
            logger.warning("Switch transport error for ref=%s: %s", client_request_id, exc)
            return {"status": "pending", "error": f"Switch transport error: {exc}"}

    def query_transaction(self, reference: str, external_reference: Optional[str] = None) -> dict[str, Any]:
        if not self.base_url or not self.api_key:
            return {"status": "pending", "error": "Switch credentials not configured"}

        lookup = str(external_reference or reference).strip()
        url = f"{self.base_url}/v1/transactions/{lookup}"
        try:
            with httpx.Client(timeout=_TIMEOUT) as client:
                resp = client.get(url, headers=self._headers())
            if resp.status_code != 200:
                return {"status": "pending", "error": f"Switch query HTTP {resp.status_code}"}
            data = resp.json() if resp.content else {}
            st = str(data.get("status") or "").strip().lower()
            sw_ref = str(data.get("reference") or lookup)
            if st == "success":
                return {"status": "success", "provider_reference": sw_ref, "raw": data}
            if st in {"failed", "refunded"}:
                return {
                    "status": "failed",
                    "provider_reference": sw_ref,
                    "error": str(data.get("failure_reason") or f"Switch status: {st}"),
                    "raw": data,
                }
            return {"status": "pending", "provider_reference": sw_ref, "raw": data}
        except httpx.HTTPError as exc:
            return {"status": "pending", "error": f"Switch query error: {exc}"}
