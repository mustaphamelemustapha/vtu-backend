from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from pydantic import BaseModel
from typing import List, Optional, Dict, Any
import uuid

from app.core.database import get_db
from app.models.integration import IntegrationProvider, PaymentGateway
from app.dependencies import require_admin

router = APIRouter()

# -----------------
# API Integrations
# -----------------

class ProviderBase(BaseModel):
    name: str
    identifier: str
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    api_secret: Optional[str] = None
    additional_config: Optional[Dict[str, Any]] = {}
    is_active: bool = False
    supported_services: Optional[List[str]] = []

class ProviderCreate(ProviderBase):
    pass

class ProviderResponse(ProviderBase):
    id: uuid.UUID
    balance: float
    
    class Config:
        orm_mode = True

@router.get("/providers", response_model=List[ProviderResponse])
def get_providers(db: Session = Depends(get_db), admin=Depends(require_admin)):
    return db.query(IntegrationProvider).all()

@router.post("/providers", response_model=ProviderResponse)
def create_provider(provider: ProviderCreate, db: Session = Depends(get_db), admin=Depends(require_admin)):
    existing = db.query(IntegrationProvider).filter(IntegrationProvider.identifier == provider.identifier).first()
    if existing:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Provider with this identifier already exists")
        
    db_obj = IntegrationProvider(**provider.dict())
    db.add(db_obj)
    db.commit()
    db.refresh(db_obj)
    return db_obj


# -----------------
# Provider Plans Discovery
# -----------------

@router.get("/providers/{identifier}/plans")
def get_provider_plans(identifier: str, network: Optional[str] = None, db: Session = Depends(get_db), admin=Depends(require_admin)):
    """
    Fetch live data plan catalog from a supported integrated provider.
    Used by admin data plans management to inspect and import plan IDs directly.
    """
    clean_identifier = (identifier or "").strip().lower()
    plans = []

    # 0. Central VTU Switch
    if clean_identifier == "switch":
        try:
            import requests
            from app.core.config import get_settings
            settings = get_settings()
            prov_row = db.query(IntegrationProvider).filter(IntegrationProvider.identifier == "switch").first()
            sw_url = ((prov_row.base_url if prov_row and prov_row.base_url else None) or str(getattr(settings, "switch_base_url", "") or "")).strip().rstrip("/")
            sw_key = ((prov_row.api_key if prov_row and prov_row.api_key else None) or str(getattr(settings, "switch_api_key", "") or "")).strip()
            if not sw_url or not sw_key:
                return {"status": False, "message": "Switch Base URL and API Key are not configured.", "plans": []}
            params = {"network": network.strip().lower()} if network else {}
            resp = requests.get(
                f"{sw_url}/v1/plans",
                params=params,
                headers={"X-API-Key": sw_key, "Accept": "application/json"},
                timeout=15,
            )
            if resp.status_code != 200:
                return {"status": False, "message": f"Switch returned HTTP {resp.status_code}", "plans": []}
            raw_items = resp.json() if isinstance(resp.json(), list) else []
            for item in raw_items:
                nw = str(item.get("network") or "").strip().lower()
                if network and nw != network.strip().lower():
                    continue
                code = str(item.get("plan_code") or "").strip()
                plans.append({
                    "network": nw,
                    "plan_code": code,
                    "plan_name": item.get("name") or code,
                    "data_size": item.get("data_size") or item.get("name") or code,
                    "validity": item.get("validity") or "30 Days",
                    "price": float(item.get("price") or 0),
                    "provider": "switch",
                    "provider_plan_id": code,
                })
            return {"status": True, "provider": "switch", "plans": plans}
        except Exception as e:
            return {"status": False, "message": f"Failed to fetch Switch plans: {str(e)}", "plans": []}

    # 1. SMEPlug
    elif clean_identifier == "smeplug":
        try:
            from app.providers.smeplug_provider import SMEPlugProvider
            sme = SMEPlugProvider(db=db)
            all_plans = sme.get_all_plans()
            if network:
                plans = [p for p in all_plans if str(p.get("network", "")).lower() == network.strip().lower()]
            else:
                plans = all_plans
            return {"status": True, "provider": "smeplug", "plans": plans}
        except Exception as e:
            return {"status": False, "message": f"Failed to fetch SMEPlug plans: {str(e)}", "plans": []}

    # 2. Amigo
    elif clean_identifier == "amigo":
        try:
            from app.api.v1.endpoints.data import get_amigo_client
            amigo = get_amigo_client(db)
            res = amigo.fetch_data_plans()
            raw_items = res.get("data", []) if isinstance(res, dict) else []
            for item in raw_items:
                nw = str(item.get("network") or "").lower()
                if network and nw != network.strip().lower():
                    continue
                plans.append({
                    "network": nw,
                    "plan_code": item.get("plan_code") or f"amigo:{nw}:{item.get('plan_id')}",
                    "plan_name": item.get("plan_name") or item.get("name"),
                    "data_size": item.get("data_size") or item.get("size") or item.get("plan_name"),
                    "price": float(item.get("price") or item.get("amount") or 0),
                    "provider": "amigo",
                    "provider_plan_id": str(item.get("plan_id") or item.get("id") or "")
                })
            return {"status": True, "provider": "amigo", "plans": plans}
        except Exception as e:
            return {"status": False, "message": f"Failed to fetch Amigo plans: {str(e)}", "plans": []}

    # 3. ClubKonnect
    elif clean_identifier == "clubkonnect":
        try:
            from app.services.bills import get_bills_provider
            ck = get_bills_provider()
            if hasattr(ck, "fetch_data_variations"):
                target_nw = network or "9mobile"
                raw_items = ck.fetch_data_variations(target_nw)
                for item in raw_items:
                    plans.append({
                        "network": str(item.get("network") or target_nw).lower(),
                        "plan_code": f"clubkonnect:{target_nw}:{item.get('Variation_Code') or item.get('id')}",
                        "plan_name": item.get("name") or item.get("package"),
                        "data_size": item.get("name") or item.get("package"),
                        "price": float(item.get("price") or item.get("amount") or 0),
                        "provider": "clubkonnect",
                        "provider_plan_id": str(item.get("Variation_Code") or item.get("id") or "")
                    })
            return {"status": True, "provider": "clubkonnect", "plans": plans}
        except Exception as e:
            return {"status": False, "message": f"Failed to fetch ClubKonnect plans: {str(e)}", "plans": []}

    # 4. Telecom Abode
    elif clean_identifier in ("telecom_abode", "telecomabode"):
        try:
            from app.providers.telecom_abode_provider import TelecomAbodeProvider
            prov = db.query(IntegrationProvider).filter(IntegrationProvider.identifier.in_(["telecom_abode", "telecomabode"])).first()
            api_key = (prov.api_key if prov else "") or getattr(settings, "telecom_abode_api_key", "")
            base_url = str((prov.base_url if prov else "") or getattr(settings, "telecom_abode_base_url", "https://telecomabode.com.ng/api")).rstrip("/")

            if not api_key:
                return {
                    "status": False,
                    "message": "Telecom Abode API Key is not configured. Please enter your API Key in Integrations settings or .env file.",
                    "plans": []
                }

            telecom = TelecomAbodeProvider(api_key=api_key, base_url=base_url, db=db)
            plans = telecom.fetch_data_plans(network=network)
            if not plans:
                return {
                    "status": False,
                    "message": f"No data plans returned from Telecom Abode for network {network.upper() if network else 'ALL'}. Please check your API key in Integrations settings.",
                    "plans": []
                }
            return {"status": True, "provider": "telecom_abode", "plans": plans}
        except Exception as e:
            return {"status": False, "message": f"Failed to fetch Telecom Abode plans: {str(e)}", "plans": []}

    # 4b. Central VTU Switch
    elif identifier == "switch":
        try:
            from app.core.config import get_settings
            settings = get_settings()
            sw_url = (base_url or str(getattr(settings, "switch_base_url", "") or "")).strip().rstrip("/")
            sw_key = (api_key or str(getattr(settings, "switch_api_key", "") or "")).strip()
            if not sw_url or not sw_key:
                return {"status": False, "message": "Switch Base URL and API Key are required."}
            resp = requests.get(
                f"{sw_url}/v1/wallet/balance",
                headers={"X-API-Key": sw_key, "Accept": "application/json"},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                bal = data.get("balance") if isinstance(data, dict) else None
                _persist_bal(bal)
                return {
                    "status": True,
                    "message": "Connected to Central VTU Switch successfully!",
                    "balance": float(bal) if bal is not None else None,
                    "raw_response": data,
                }
            return {"status": False, "message": f"Switch returned HTTP {resp.status_code}: {resp.text[:200]}"}
        except Exception as e:
            return {"status": False, "message": f"Switch error: {str(e)}"}

    # 5. Generic / MELE DATA / Custom Provider
    else:
        prov = db.query(IntegrationProvider).filter(IntegrationProvider.identifier == clean_identifier).first()
        base_url = str((prov.base_url if prov else None) or ("https://api.meledata.ng/api/v1" if clean_identifier == "meledata" else "")).rstrip("/")
        api_key = (prov.api_key if prov else "") or ""

        if not base_url or not api_key:
            return {
                "status": False,
                "message": f"Provider '{clean_identifier}' is missing API Base URL or API Key in Integrations settings.",
                "plans": []
            }

        import requests
        headers = {
            "Authorization": f"Bearer {api_key}",
            "X-API-Key": api_key,
            "Accept": "application/json"
        }

        candidates = [
            f"{base_url}/developer/data/plans",
            f"{base_url}/data/plans",
            f"{base_url}/api/v1/developer/data/plans",
            f"{base_url}/api/v1/data/plans",
        ]

        last_error = "Could not reach upstream provider"
        for url in candidates:
            try:
                resp = requests.get(url, headers=headers, timeout=12)
                if resp.status_code == 200:
                    data = resp.json() if "application/json" in resp.headers.get("content-type", "") else {}
                    raw_plans = None
                    if isinstance(data, dict):
                        if isinstance(data.get("data"), dict) and "plans" in data["data"]:
                            raw_plans = data["data"]["plans"]
                        elif isinstance(data.get("data"), list):
                            raw_plans = data["data"]
                        elif isinstance(data.get("plans"), list):
                            raw_plans = data["plans"]
                    elif isinstance(data, list):
                        raw_plans = data

                    if isinstance(raw_plans, list) and len(raw_plans) > 0:
                        parsed_plans = []
                        for p in raw_plans:
                            nw = str(p.get("network") or "").lower()
                            if network and nw != network.strip().lower():
                                continue
                            p_id = str(p.get("plan_id") or p.get("id") or p.get("plan_code") or "")
                            parsed_plans.append({
                                "network": nw,
                                "plan_code": p.get("plan_code") or f"{clean_identifier}:{nw}:{p_id}",
                                "plan_name": p.get("plan_name") or p.get("name"),
                                "data_size": p.get("data_size") or p.get("size") or p.get("plan_name"),
                                "price": float(p.get("price") or p.get("amount") or 0),
                                "provider": clean_identifier,
                                "provider_plan_id": p_id
                            })
                        return {"status": True, "provider": clean_identifier, "plans": parsed_plans}
                elif resp.status_code in (401, 403):
                    last_error = f"Authentication failed (HTTP {resp.status_code}). Please verify your API key."
                else:
                    last_error = f"HTTP {resp.status_code}: {resp.text[:120]}"
            except Exception as e:
                last_error = str(e)
                continue

        return {"status": False, "message": f"{clean_identifier.upper()} error: {last_error}", "plans": []}


# -----------------
# Provider Connection Testing (Must be placed before /{provider_id} route)
# -----------------

class TestProviderRequest(BaseModel):
    identifier: Optional[str] = None
    provider_id: Optional[uuid.UUID] = None
    base_url: Optional[str] = None
    api_key: Optional[str] = None
    api_secret: Optional[str] = None

class TestProviderResponse(BaseModel):
    status: bool
    message: str
    balance: Optional[float] = None
    raw_response: Optional[Any] = None

@router.post("/providers/test", response_model=TestProviderResponse)
def test_provider_connection(payload: TestProviderRequest, db: Session = Depends(get_db), admin=Depends(require_admin)):
    import requests
    identifier = (payload.identifier or "").strip().lower()
    base_url = (payload.base_url or "").strip().rstrip("/")
    api_key = (payload.api_key or "").strip()

    prov = None
    if payload.provider_id:
        prov = db.query(IntegrationProvider).filter(IntegrationProvider.id == payload.provider_id).first()
    elif identifier:
        prov = db.query(IntegrationProvider).filter(IntegrationProvider.identifier == identifier).first()

    # If api_key was not sent from client, look it up in the database
    if not api_key and prov:
        api_key = prov.api_key or ""
        base_url = (prov.base_url or "").rstrip("/")
        identifier = prov.identifier.lower()

    if identifier == "meledata":
        if not base_url:
            base_url = "https://api.meledata.ng/api/v1"
        for bad_host in ("https://www.meledata.ng", "https://meledata.ng", "http://www.meledata.ng", "http://meledata.ng"):
            if base_url.lower().startswith(bad_host):
                base_url = "https://api.meledata.ng" + base_url[len(bad_host):]
                break
        if api_key.startswith("mele_test_pub_"):
            api_key = "mele_pub_" + api_key[len("mele_test_pub_"):]
        elif api_key.startswith("mele_test_"):
            api_key = "mele_live_" + api_key[len("mele_test_"):]

    def _persist_bal(b):
        if prov is not None and b is not None:
            try:
                prov.balance = float(b)
                db.commit()
            except Exception:
                db.rollback()

    if not api_key:
        return {"status": False, "message": "No API key found for this provider. Please configure an API key first."}

    # 1. SMEPlug
    if identifier == "smeplug":
        url_candidates = [
            f"{base_url}/account/balance" if base_url else "https://smeplug.ng/api/v1/account/balance",
            f"{base_url}/wallet/balance" if base_url else "https://smeplug.ng/api/v1/wallet/balance",
        ]
        headers = {"Authorization": f"Bearer {api_key}"}
        last_error = "Connection failed"
        for url in url_candidates:
            try:
                resp = requests.get(url, headers=headers, timeout=12)
                data = resp.json() if "application/json" in resp.headers.get("content-type", "") else {"text": resp.text}
                if resp.status_code == 200:
                    bal = None
                    if isinstance(data, dict):
                        if isinstance(data.get("data"), dict):
                            bal = data["data"].get("balance")
                        elif "balance" in data:
                            bal = data.get("balance")
                    _persist_bal(bal)
                    return {
                        "status": True,
                        "message": "Connection to SMEPlug verified successfully!",
                        "balance": float(bal) if bal is not None else None,
                        "raw_response": data
                    }
                err_msg = data.get("msg") or data.get("message") if isinstance(data, dict) else resp.text
                last_error = f"HTTP {resp.status_code}: {err_msg}"
            except Exception as e:
                last_error = str(e)
        return {"status": False, "message": f"SMEPlug error: {last_error}"}

    # 2. Amigo
    elif identifier == "amigo":
        url = f"{base_url}/user" if base_url else "https://amigo.ng/api/user"
        headers = {"Authorization": f"Bearer {api_key}", "Token": api_key}
        try:
            resp = requests.get(url, headers=headers, timeout=12)
            data = resp.json() if "application/json" in resp.headers.get("content-type", "") else {"text": resp.text}
            if resp.status_code == 200:
                bal = data.get("balance") if isinstance(data, dict) else None
                _persist_bal(bal)
                return {
                    "status": True,
                    "message": "Connection to Amigo verified successfully!",
                    "balance": float(bal) if bal is not None else None,
                    "raw_response": data
                }
            return {
                "status": False,
                "message": f"Amigo returned HTTP {resp.status_code}",
                "raw_response": data
            }
        except Exception as e:
            return {"status": False, "message": f"Connection error to Amigo: {str(e)}"}

    # 3. ClubKonnect
    elif identifier == "clubkonnect":
        try:
            from app.services.bills import ClubKonnectBillsProvider
            ck = ClubKonnectBillsProvider()
            bal = ck.get_balance()
            if isinstance(bal, (int, float)):
                _persist_bal(bal)
            return {
                "status": True,
                "message": f"ClubKonnect balance retrieved successfully",
                "balance": float(bal) if isinstance(bal, (int, float)) else None,
                "raw_response": {"balance": bal}
            }
        except Exception as e:
            return {"status": False, "message": f"ClubKonnect error: {str(e)}"}

    # 4. Telecom Abode
    elif identifier in ("telecom_abode", "telecomabode"):
        try:
            from app.providers.telecom_abode_provider import TelecomAbodeProvider
            telecom = TelecomAbodeProvider(api_key=api_key, base_url=base_url or "https://telecomabode.com.ng/api", db=db)
            bal = telecom.get_balance()
            if bal is not None:
                _persist_bal(bal)
                return {
                    "status": True,
                    "message": "Connection to Telecom Abode verified successfully!",
                    "balance": float(bal),
                    "raw_response": {"balance": bal}
                }
            return {
                "status": False,
                "message": "Telecom Abode returned an error or invalid response. Please verify your API Key."
            }
        except Exception as e:
            return {"status": False, "message": f"Telecom Abode error: {str(e)}"}

    # 4b. Central VTU Switch
    elif identifier == "switch":
        try:
            from app.core.config import get_settings
            settings = get_settings()
            sw_url = (base_url or str(getattr(settings, "switch_base_url", "") or "")).strip().rstrip("/")
            sw_key = (api_key or str(getattr(settings, "switch_api_key", "") or "")).strip()
            if not sw_url or not sw_key:
                return {"status": False, "message": "Switch Base URL and API Key are required."}
            resp = requests.get(
                f"{sw_url}/v1/wallet/balance",
                headers={"X-API-Key": sw_key, "Accept": "application/json"},
                timeout=10,
            )
            if resp.status_code == 200:
                data = resp.json()
                bal = data.get("balance") if isinstance(data, dict) else None
                _persist_bal(bal)
                return {
                    "status": True,
                    "message": "Connected to Central VTU Switch successfully!",
                    "balance": float(bal) if bal is not None else None,
                    "raw_response": data,
                }
            return {"status": False, "message": f"Switch returned HTTP {resp.status_code}: {resp.text[:200]}"}
        except Exception as e:
            return {"status": False, "message": f"Switch error: {str(e)}"}

    # 5. Generic / MELE DATA / Custom Provider
    else:
        if not base_url:
            return {"status": False, "message": "API Base URL is required to test custom provider connection."}
        headers = {"Authorization": f"Bearer {api_key}", "X-API-Key": api_key} if api_key else {}
        
        clean_base = base_url.rstrip("/")
        endpoints_to_try = []
        if not clean_base.endswith("/api/v1"):
            api_base = f"{clean_base}/api/v1"
            endpoints_to_try.extend([
                f"{api_base}/developer/wallet/balance",
                f"{api_base}/developer/user",
                f"{api_base}/wallet/balance"
            ])
        endpoints_to_try.extend([
            f"{clean_base}/developer/wallet/balance",
            f"{clean_base}/developer/user",
            f"{clean_base}/wallet/balance",
            f"{clean_base}/account/balance",
            f"{clean_base}/balance",
            f"{clean_base}/user",
            clean_base
        ])

        for test_url in endpoints_to_try:
            try:
                resp = requests.get(test_url, headers=headers, timeout=10)
                if resp.status_code in (200, 201):
                    data = resp.json() if "application/json" in resp.headers.get("content-type", "") else {"text": resp.text}
                    bal = None
                    if isinstance(data, dict):
                        if isinstance(data.get("data"), dict) and "balance" in data["data"]:
                            bal = data["data"]["balance"]
                        elif "balance" in data:
                            bal = data["balance"]
                    _persist_bal(bal)
                    return {
                        "status": True,
                        "message": f"Connected successfully to {test_url} (HTTP {resp.status_code})",
                        "balance": float(bal) if bal is not None else None,
                        "raw_response": data
                    }
            except Exception:
                continue
        return {"status": False, "message": f"Could not reach {base_url} with provided credentials."}


@router.put("/providers/{provider_id}", response_model=ProviderResponse)
def update_provider(provider_id: uuid.UUID, provider: ProviderBase, db: Session = Depends(get_db), admin=Depends(require_admin)):
    db_obj = db.query(IntegrationProvider).filter(IntegrationProvider.id == provider_id).first()
    if not db_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
        
    for key, value in provider.dict(exclude_unset=True).items():
        setattr(db_obj, key, value)
        
    db.commit()
    db.refresh(db_obj)
    return db_obj

@router.delete("/providers/{provider_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_provider(provider_id: uuid.UUID, db: Session = Depends(get_db), admin=Depends(require_admin)):
    db_obj = db.query(IntegrationProvider).filter(IntegrationProvider.id == provider_id).first()
    if not db_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Provider not found")
        
    db.delete(db_obj)
    db.commit()


# -----------------
# Payment Gateways
# -----------------

class GatewayBase(BaseModel):
    name: str
    identifier: str
    public_key: Optional[str] = None
    secret_key: Optional[str] = None
    contract_code: Optional[str] = None
    webhook_url: Optional[str] = None
    additional_config: Optional[Dict[str, Any]] = {}
    charge_percentage: float = 0.0
    charge_flat: float = 0.0
    is_active: bool = False

class GatewayCreate(GatewayBase):
    pass

class GatewayResponse(GatewayBase):
    id: uuid.UUID
    
    class Config:
        orm_mode = True

@router.get("/gateways", response_model=List[GatewayResponse])
def get_gateways(db: Session = Depends(get_db), admin=Depends(require_admin)):
    return db.query(PaymentGateway).all()

@router.post("/gateways", response_model=GatewayResponse)
def create_gateway(gateway: GatewayCreate, db: Session = Depends(get_db), admin=Depends(require_admin)):
    existing = db.query(PaymentGateway).filter(PaymentGateway.identifier == gateway.identifier).first()
    if existing:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Gateway with this identifier already exists")
        
    db_obj = PaymentGateway(**gateway.dict())
    db.add(db_obj)
    db.commit()
    db.refresh(db_obj)
    return db_obj

@router.put("/gateways/{gateway_id}", response_model=GatewayResponse)
def update_gateway(gateway_id: uuid.UUID, gateway: GatewayBase, db: Session = Depends(get_db), admin=Depends(require_admin)):
    db_obj = db.query(PaymentGateway).filter(PaymentGateway.id == gateway_id).first()
    if not db_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gateway not found")
        
    for key, value in gateway.dict(exclude_unset=True).items():
        setattr(db_obj, key, value)
        
    db.commit()
    db.refresh(db_obj)
    return db_obj

@router.delete("/gateways/{gateway_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_gateway(gateway_id: uuid.UUID, db: Session = Depends(get_db), admin=Depends(require_admin)):
    db_obj = db.query(PaymentGateway).filter(PaymentGateway.id == gateway_id).first()
    if not db_obj:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Gateway not found")
        
    db.delete(db_obj)
    db.commit()
