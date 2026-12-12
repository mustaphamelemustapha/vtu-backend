import logging
import httpx
from typing import Dict, Any
from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models.integration import IntegrationProvider

settings = get_settings()
logger = logging.getLogger(__name__)

# Persistent connection pool with Keep-Alive to eliminate TLS/TCP handshake latency
_MZDATA_CLIENT = httpx.Client(
    timeout=httpx.Timeout(connect=8.0, read=25.0, write=10.0, pool=10.0),
    limits=httpx.Limits(max_keepalive_connections=20, max_connections=50, keepalive_expiry=60.0),
)

class MZDataProvider:
    def __init__(self, db=None):
        _db = db or SessionLocal()
        try:
            db_prov = _db.query(IntegrationProvider).filter(IntegrationProvider.identifier == "mzdata").first()
            if db_prov and db_prov.is_active:
                self.base_url = str(db_prov.base_url or settings.mzdata_base_url).rstrip("/")
                self.api_key = db_prov.api_key or settings.mzdata_api_key
            else:
                self.base_url = str(settings.mzdata_base_url).rstrip("/")
                self.api_key = settings.mzdata_api_key
        finally:
            if db is None:
                _db.close()
        if self.base_url:
            base = self.base_url.rstrip("/")
            for suffix in ("/developer/data/purchase", "/developer"):
                if base.endswith(suffix):
                    base = base[: -len(suffix)].rstrip("/")
            if not base.endswith("/api/v1"):
                base = f"{base}/api/v1"
            self.base_url = base
        self.timeout = 25.0

    def _get_headers(self):
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json"
        }

    def _json_or_none(self, response: httpx.Response) -> Any:
        try:
            return response.json()
        except Exception:
            return None

    def purchase_data(self, network_id: int, plan_id: str, phone: str, reference: str) -> dict:
        url = f"{self.base_url}/developer/data/purchase"
        
        # Network mapping according to MZDATA API
        # MTN: 1, AIRTEL: 2, GLO: 3, 9MOBILE: 4
        network_map = {
            1: "mtn",
            2: "airtel",
            3: "glo",
            4: "9mobile"
        }
        network_str = network_map.get(int(network_id), "mtn")
        
        if ":" in str(plan_id):
            plan_id = str(plan_id).split(":")[-1]
            
        payload = {
            "network": network_str,
            "phone_number": str(phone),
            "plan_id": int(plan_id) if str(plan_id).isdigit() else plan_id,
            "reference": str(reference)
        }
        
        try:
            response = _MZDATA_CLIENT.post(url, json=payload, headers=self._get_headers())
            logger.info("MZData POST /developer/data/purchase network=%s plan=%s phone=%s status=%d", 
                        network_str, plan_id, phone, response.status_code)
            
            if response.status_code not in (200, 201):
                logger.error("MZData purchase error: status=%d response=%s", response.status_code, response.text)
            
            res_data = self._json_or_none(response)
            if res_data is None:
                return {"status": "failed", "message": f"Non-JSON response (Status {response.status_code}): {response.text[:200]}"}
            return res_data
        except (httpx.TimeoutException, httpx.TransportError) as e:
            logger.warning(f"MZData transport/timeout error: {type(e).__name__}: {e}")
            return {"status": "pending", "message": f"MZData transport timeout/error: {type(e).__name__}: {e}"}
        except Exception as e:
            logger.error(f"MZData purchase_data error: {e}")
            return {"status": "failed", "message": str(e) or type(e).__name__}

    def purchase_network_data(self, network_id: int, phone: str, plan_id: str, client_request_id: str) -> Dict[str, Any]:
        res = self.purchase_data(network_id=network_id, plan_id=plan_id, phone=phone, reference=client_request_id)
        
        is_success = res.get("status") is True
        message = str(res.get("message") or res.get("msg") or res.get("detail") or "")
        
        if is_success:
            data_obj = res.get("data") or {}
            inner_status = str(data_obj.get("status") or "").strip().lower()
            provider_reference = str(data_obj.get("reference") or res.get("reference") or "")
            
            if inner_status in ("success", "successful", "delivered"):
                return {
                    "status": "success",
                    "provider_reference": provider_reference,
                    "error": message
                }
            elif inner_status in ("pending", "processing"):
                return {
                    "status": "pending",
                    "provider_reference": provider_reference,
                    "error": message
                }
            else:
                return {
                    "status": "failed",
                    "provider_reference": provider_reference,
                    "error": message or "Provider reported failure in data block"
                }

        # Fallback for error responses or backward compatibility
        status_value = str(res.get("status") or "").strip().lower()
        provider_reference = str(res.get("reference") or res.get("data", {}).get("reference") or "")
        
        if status_value == "success":
            return {
                "status": "success",
                "provider_reference": provider_reference,
                "error": message
            }
            
        ambiguous_hints = (
            "timeout", "timed out", "connection error", "connection reset", 
            "service unavailable", "remote protocol",
            "network error", "connecterror", "readerror", "transport", "http error"
        )
        lowered = message.lower()
        
        if status_value == "pending" or "processing" in lowered or "pending" in lowered or any(hint in lowered for hint in ambiguous_hints):
            return {
                "status": "pending",
                "provider_reference": provider_reference,
                "error": message
            }
            
        import json
        return {
            "status": "failed",
            "provider_reference": provider_reference,
            "error": message or f"Purchase failed: {json.dumps(res)}"
        }

    def check_transaction_status(self, reference: str) -> Dict[str, Any]:
        """Query MZData's developer transaction status endpoint without re-purchasing."""
        url = f"{self.base_url}/developer/transaction/status"
        try:
            response = _MZDATA_CLIENT.get(
                url,
                params={"ref": str(reference)},
                headers=self._get_headers(),
            )
            if response.status_code == 404:
                return {
                    "status": "failed",
                    "provider_reference": "",
                    "error": "Transaction not found on MZData",
                }
            res = self._json_or_none(response)
            if not isinstance(res, dict):
                return {
                    "status": "pending",
                    "provider_reference": "",
                    "error": f"Non-JSON status response ({response.status_code})",
                }
            if res.get("status") is True:
                data_obj = res.get("data") or {}
                inner = str(data_obj.get("status") or "").strip().lower()
                prov_ref = str(data_obj.get("reference") or reference)
                if inner in ("success", "successful", "delivered"):
                    return {"status": "success", "provider_reference": prov_ref, "error": ""}
                if inner in ("failed", "refunded", "cancelled", "canceled"):
                    return {
                        "status": "failed",
                        "provider_reference": prov_ref,
                        "error": str(data_obj.get("message") or res.get("message") or "MZData reported failure"),
                    }
            return {
                "status": "pending",
                "provider_reference": "",
                "error": str(res.get("message") or "Still pending on MZData"),
            }
        except (httpx.TimeoutException, httpx.TransportError) as e:
            return {"status": "pending", "provider_reference": "", "error": f"MZData status check timeout: {type(e).__name__}"}
        except Exception as e:
            logger.warning("MZData check_transaction_status error for %s: %s", reference, e)
            return {"status": "pending", "provider_reference": "", "error": str(e)}
