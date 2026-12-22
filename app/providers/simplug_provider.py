import logging
import httpx
from typing import Dict, Any, Optional
from app.core.database import SessionLocal
from app.models.integration import IntegrationProvider

logger = logging.getLogger(__name__)

# Persistent connection pool with Keep-Alive to eliminate TLS/TCP handshake latency
_SIMPLUG_CLIENT = httpx.Client(
    timeout=httpx.Timeout(connect=8.0, read=30.0, write=10.0, pool=10.0),
    limits=httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=60.0),
)


class SIMPlugProvider:
    """Adapter for SIMPlug Cloud Hosting API (https://simplug.com.ng)."""

    DEFAULT_BASE_URL = "https://simplug.com.ng"

    def __init__(self, db=None):
        _db = db or SessionLocal()
        try:
            db_prov = _db.query(IntegrationProvider).filter(
                IntegrationProvider.identifier == "simplug"
            ).first()
            if db_prov and (db_prov.is_active or db_prov.api_key):
                self.base_url = str(db_prov.base_url or self.DEFAULT_BASE_URL).rstrip("/")
                self.api_key = (db_prov.api_key or "").strip()
            else:
                self.base_url = self.DEFAULT_BASE_URL
                self.api_key = ""
        finally:
            if db is None:
                _db.close()

    def _get_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Token {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _json_or_none(self, response: httpx.Response) -> Any:
        try:
            return response.json()
        except Exception:
            return None

    def purchase_network_data(
        self,
        network_id: int,
        phone: str,
        plan_id: Any,
        client_request_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Purchase a mobile data bundle via SIMPlug Cloud Hosting (/api/cloud/api/data)."""
        if not self.api_key:
            return {
                "status": "failed",
                "error": "SIMPlug API key is not configured in Admin -> Integrations.",
            }

        clean_plan = str(plan_id).strip()
        payload: Dict[str, Any] = {
            "network": int(network_id),
            "mobile_number": str(phone).strip(),
            "plan": int(clean_plan) if clean_plan.isdigit() else clean_plan,
        }
        if client_request_id:
            payload["customer_reference"] = str(client_request_id).strip()

        url = f"{self.base_url}/api/cloud/api/data"
        try:
            response = _SIMPLUG_CLIENT.post(url, headers=self._get_headers(), json=payload)
            logger.info("SIMPlug POST /api/cloud/api/data status=%d", response.status_code)
            data = self._json_or_none(response)

            if response.status_code >= 500:
                return {
                    "status": "pending",
                    "error": f"SIMPlug server error HTTP {response.status_code}",
                    "raw": data or response.text,
                }

            if response.status_code >= 400:
                msg = (
                    (data.get("message") or data.get("detail") or data.get("error"))
                    if isinstance(data, dict)
                    else response.text
                )
                return {
                    "status": "failed",
                    "error": msg or f"SIMPlug HTTP {response.status_code}",
                    "raw": data or response.text,
                }

            if isinstance(data, dict):
                inner = data.get("data") if isinstance(data.get("data"), dict) else {}
                raw_status = str(
                    data.get("status")
                    or data.get("Status")
                    or inner.get("status")
                    or ""
                ).strip().lower()
                tx_ref = str(
                    inner.get("transaction_reference")
                    or data.get("transaction_reference")
                    or data.get("reference")
                    or ""
                ).strip()
                msg = str(
                    data.get("message")
                    or data.get("api_response")
                    or "SIMPlug request processed"
                ).strip()

                if raw_status in {"successful", "success", "completed", "ok"}:
                    return {
                        "status": "success",
                        "provider_reference": tx_ref,
                        "raw": data,
                    }
                if raw_status in {"queued", "pending", "processing", "initiated"}:
                    return {
                        "status": "pending",
                        "provider_reference": tx_ref,
                        "raw": data,
                    }
                if raw_status in {"failed", "error", "cancelled", "declined"}:
                    return {
                        "status": "failed",
                        "provider_reference": tx_ref,
                        "error": msg,
                        "raw": data,
                    }
                return {
                    "status": "pending",
                    "provider_reference": tx_ref,
                    "error": msg,
                    "raw": data,
                }

            return {
                "status": "pending",
                "error": "Unexpected non-JSON response from SIMPlug",
                "raw": response.text,
            }
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as e:
            logger.warning("SIMPlug transport timeout/error (marking pending): %s", e)
            return {"status": "pending", "error": f"SIMPlug transport timeout: {e}"}
        except Exception as e:
            logger.error("SIMPlug purchase error: %s", e)
            return {"status": "pending", "error": str(e)}
