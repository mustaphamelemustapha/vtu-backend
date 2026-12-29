import hashlib
import os
import secrets
import time
import logging
from decimal import Decimal
from datetime import datetime, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Security, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.orm import Session
from sqlalchemy import func

from app.core.config import get_settings
from app.core.database import get_db
from app.core.public_sanitizer import (
    branded_plan_code,
    parse_branded_plan_code,
    redact_vendor_text,
    resolve_public_network,
    resolve_public_plan_code,
    sanitize_public_error,
)
from app.models import User, UserRole, Transaction, TransactionStatus, TransactionType, DataPlan, ApiLog
from app.models.service_transaction import ServiceTransaction
from app.schemas.developer import (
    DeveloperStatusResponse,
    DeveloperApplyRequest,
    ApiKeyResponse,
    DeveloperWalletBalanceResponse,
    DeveloperDataPurchaseRequest,
    DeveloperAirtimePurchaseRequest,
    DeveloperPurchaseResponse,
    WebhookConfigRequest,
    DeveloperDataPlansResponse,
    DeveloperDataStatusResponse,
    SupportTransactionStatusResponse,
)
from app.services.wallet import get_or_create_wallet, debit_wallet, credit_wallet
from app.services.pricing import get_price_for_user
from app.services.fraud import enforce_purchase_limits
from app.services.circuit_breaker import record_provider_outcome, select_provider_with_circuit_breaker

# Providers/Clients
from app.providers.smeplug_provider import SMEPlugProvider
from app.providers.simplug_provider import SIMPlugProvider
from app.providers.mzdata_provider import MZDataProvider
from app.models.integration import IntegrationProvider
from app.services.amigo import AmigoClient, AmigoApiError, resolve_network_id, normalize_plan_code
from app.services.bills import get_bills_provider
from app.dependencies import get_current_user
from app.middlewares.rate_limit import limiter

router = APIRouter()
logger = logging.getLogger(__name__)
security_bearer = HTTPBearer(auto_error=False)


# --- API Key Helpers ---
def generate_key_pair() -> tuple[str, str, str]:
    pub = f"mele_pub_{secrets.token_hex(16)}"
    sec_plain = f"mele_live_{secrets.token_hex(24)}"
    sec_hash = hashlib.sha256(sec_plain.encode("utf-8")).hexdigest()
    return pub, sec_plain, sec_hash


def _build_developer_client_ref(user_id: int, raw_ref: str) -> str:
    """Build a deterministic <=52-char internal reference so it and any suffix (_err_refund, _reversal, _pN) fit VARCHAR(64)."""
    clean = raw_ref.strip()
    candidate = f"DEV_{user_id}_{clean}"
    if len(candidate) <= 52:
        return candidate
    digest = hashlib.sha256(f"{user_id}:{clean}".encode("utf-8")).hexdigest()[:40]
    return f"DEV_{user_id}_{digest}"


# --- Developer Auth Dependency ---
def get_developer_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security_bearer),
    db: Session = Depends(get_db)
) -> User:
    # 1. Try X-API-Key header first
    token = request.headers.get("X-API-Key")
    
    # 2. Try Authorization header (Bearer / Token)
    if not token and request.headers.get("Authorization"):
        auth_val = request.headers.get("Authorization").strip()
        parts = auth_val.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in {"bearer", "token"}:
            token = parts[1]
            
    # 3. Fallback to HTTPBearer credentials
    if not token and credentials:
        token = credentials.credentials.strip()

    # 4. Fallback to Query Parameter (?api_key=... or ?token=...)
    if not token:
        token = (
            request.query_params.get("api_key")
            or request.query_params.get("token")
            or request.query_params.get("apiKey")
        )
        
    if not token:
        from app.core.exceptions import DeveloperAPIException
        raise DeveloperAPIException("Missing or invalid authentication credentials. Pass X-API-Key or Authorization header.", 401)
        
    token = token.strip()
    is_test_mode = token.startswith("mele_test_") or token.startswith("mele_test_pub_")
    lookup_token = token
    if token.startswith("mele_test_pub_"):
        # Swap test public prefix to live public prefix for database lookup
        lookup_token = "mele_pub_" + token[len("mele_test_pub_"):]
    elif token.startswith("mele_test_"):
        # Swap test secret prefix to live secret prefix for hash lookup
        lookup_token = "mele_live_" + token[len("mele_test_"):]
        
    if not (token.startswith("MELE_SEC_") or token.startswith("mele_live_") or token.startswith("mele_test_") or token.startswith("mele_pub_")):
        from app.core.exceptions import DeveloperAPIException
        raise DeveloperAPIException("Invalid API key format.", 401)
        
    token_hash = hashlib.sha256(lookup_token.encode("utf-8")).hexdigest()
    user = db.query(User).filter(
        ((User.api_public_key == lookup_token) | (User.api_secret_key_hash == token_hash)),
        User.developer_status == "approved",
        User.is_developer == True
    ).first()
    
    if not user:
        from app.core.exceptions import DeveloperAPIException
        raise DeveloperAPIException("Authentication failed. Invalid developer API key or account suspended.", 401)
    if not user.is_active:
        from app.core.exceptions import DeveloperAPIException
        raise DeveloperAPIException("Developer account is inactive.", 403)
        
    # Attach the dynamic test mode flag
    user.is_test_mode = is_test_mode
    return user


def verify_support_lookup_key(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Security(security_bearer),
) -> None:
    """Authenticate internal/support-agent requests against SUPPORT_LOOKUP_API_KEY."""
    from app.core.exceptions import DeveloperAPIException

    expected_key = (os.getenv("SUPPORT_LOOKUP_API_KEY") or get_settings().support_lookup_api_key or "").strip()
    if not expected_key:
        raise DeveloperAPIException("Support lookup authentication is not configured.", 401)

    token = request.headers.get("X-API-Key")
    if not token and request.headers.get("Authorization"):
        auth_val = request.headers.get("Authorization").strip()
        parts = auth_val.split(None, 1)
        if len(parts) == 2 and parts[0].lower() in {"bearer", "token"}:
            token = parts[1]
    if not token and credentials:
        token = credentials.credentials

    provided_key = (token or "").strip()
    if not provided_key or not secrets.compare_digest(provided_key.encode("utf-8"), expected_key.encode("utf-8")):
        raise DeveloperAPIException("Invalid or missing support API key.", 401)


# --- Developer Management Endpoints (User Panel) ---

@router.get("/status", response_model=DeveloperStatusResponse)
def get_status(user: User = Depends(get_current_user)):
    secret_prefix = f"{user.webhook_secret[:10]}..." if getattr(user, "webhook_secret", None) else None
    test_pub = user.api_public_key.replace("mele_pub_", "mele_test_pub_") if user.api_public_key else None
    return {
        "is_developer": user.is_developer,
        "developer_status": user.developer_status,
        "api_public_key": user.api_public_key,
        "test_api_public_key": test_pub,
        "has_keys": user.api_secret_key_hash is not None,
        "webhook_url": getattr(user, "webhook_url", None),
        "webhook_secret": getattr(user, "webhook_secret", None),
        "webhook_secret_prefix": secret_prefix
    }


@router.post("/apply", response_model=DeveloperStatusResponse)
def apply_developer(payload: DeveloperApplyRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if user.developer_status not in {"none", ""}:
        raise HTTPException(status_code=400, detail=f"Developer application status is already: {user.developer_status}")
    
    pub, sec_plain, sec_hash = generate_key_pair()
    user.developer_status = "approved"
    user.is_developer = True
    if user.role == UserRole.CUSTOMER:
        user.role = UserRole.AGENT
    user.api_public_key = pub
    user.api_secret_key_hash = sec_hash
    db.commit()
    db.refresh(user)
    test_pub = pub.replace("mele_pub_", "mele_test_pub_")
    test_sec = sec_plain.replace("mele_live_", "mele_test_")
    return {
        "is_developer": user.is_developer,
        "developer_status": user.developer_status,
        "api_public_key": user.api_public_key,
        "test_api_public_key": test_pub,
        "has_keys": True,
        "api_secret_key": sec_plain,
        "test_api_secret_key": test_sec
    }


@router.post("/keys/generate", response_model=ApiKeyResponse)
def generate_keys(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if user.developer_status != "approved" or not user.is_developer:
        raise HTTPException(status_code=403, detail="Developer access has not been approved.")

    pub, sec_plain, sec_hash = generate_key_pair()
    user.api_public_key = pub
    user.api_secret_key_hash = sec_hash
    db.commit()
    test_pub = pub.replace("mele_pub_", "mele_test_pub_")
    test_sec = sec_plain.replace("mele_live_", "mele_test_")
    return {
        "api_public_key": pub,
        "api_secret_key": sec_plain,
        "test_api_public_key": test_pub,
        "test_api_secret_key": test_sec
    }


@router.post("/keys/revoke", response_model=DeveloperStatusResponse)
def revoke_keys(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    user.api_public_key = None
    user.api_secret_key_hash = None
    db.commit()
    db.refresh(user)
    secret_prefix = f"{user.webhook_secret[:10]}..." if getattr(user, "webhook_secret", None) else None
    return {
        "is_developer": user.is_developer,
        "developer_status": user.developer_status,
        "api_public_key": user.api_public_key,
        "has_keys": False,
        "webhook_url": getattr(user, "webhook_url", None),
        "webhook_secret_prefix": secret_prefix
    }


@router.get("/webhook/config", response_model=DeveloperStatusResponse)
def get_webhook_config(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if user.developer_status != "approved" or not user.is_developer:
        raise HTTPException(status_code=403, detail="Developer access has not been approved.")
    if not getattr(user, "webhook_secret", None):
        user.webhook_secret = f"whsec_{secrets.token_hex(24)}"
        db.commit()
        db.refresh(user)
    secret_prefix = f"{user.webhook_secret[:10]}..." if getattr(user, "webhook_secret", None) else None
    test_pub = user.api_public_key.replace("mele_pub_", "mele_test_pub_") if user.api_public_key else None
    return {
        "is_developer": user.is_developer,
        "developer_status": user.developer_status,
        "api_public_key": user.api_public_key,
        "test_api_public_key": test_pub,
        "has_keys": user.api_secret_key_hash is not None,
        "webhook_url": getattr(user, "webhook_url", None),
        "webhook_secret": getattr(user, "webhook_secret", None),
        "webhook_secret_prefix": secret_prefix,
    }


@router.post("/webhook/config", response_model=DeveloperStatusResponse)
def configure_webhook(payload: WebhookConfigRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if user.developer_status != "approved" or not user.is_developer:
        raise HTTPException(status_code=403, detail="Developer access has not been approved.")
        
    user.webhook_url = payload.webhook_url.strip()
    if not getattr(user, "webhook_secret", None):
        user.webhook_secret = f"whsec_{secrets.token_hex(24)}"
        
    db.commit()
    db.refresh(user)
    secret_prefix = f"{user.webhook_secret[:10]}..." if getattr(user, "webhook_secret", None) else None
    test_pub = user.api_public_key.replace("mele_pub_", "mele_test_pub_") if user.api_public_key else None
    return {
        "is_developer": user.is_developer,
        "developer_status": user.developer_status,
        "api_public_key": user.api_public_key,
        "test_api_public_key": test_pub,
        "has_keys": user.api_secret_key_hash is not None,
        "webhook_url": user.webhook_url,
        "webhook_secret": user.webhook_secret,
        "webhook_secret_prefix": secret_prefix
    }


# --- Reseller Services API (Developer authenticated) ---

# Sandbox balance state in memory
SANDBOX_BALANCES = {}

@router.get("/wallet")
@router.get("/wallet/")
@router.get("/user")
@router.get("/user/")
@router.get("/balance")
@router.get("/balance/")
def get_wallet_balance_amigo_style(user: User = Depends(get_developer_user), db: Session = Depends(get_db)):
    is_test = getattr(user, "is_test_mode", False)
    if is_test:
        bal = SANDBOX_BALANCES.get(user.id, 1000000.0)
    else:
        wallet = get_or_create_wallet(db, user.id)
        bal = float(wallet.balance)

    return {
        "status": "success",
        "success": True,
        "message": "Wallet balance retrieved successfully",
        "user": {
            "id": user.id,
            "email": user.email,
            "username": user.email,
            "full_name": user.full_name,
            "wallet_balance": bal,
        },
        "data": {
            "balance": bal,
            "display": f"₦{bal:,.2f}",
            "currency": "NGN",
            "livemode": not is_test,
            "mode": "test" if is_test else "live",
        },
    }


@router.post("/commerce/sandbox/reset-balance")
@router.post("/commerce/sandbox/reset-balance/")
def reset_sandbox_balance(user: User = Depends(get_developer_user)):
    is_test = getattr(user, "is_test_mode", False)
    if not is_test:
        raise HTTPException(
            status_code=403,
            detail="Live tokens are not allowed to reset sandbox balances."
        )
    SANDBOX_BALANCES[user.id] = 1000000.0
    return {
        "success": True,
        "data": {
            "test_balance": 1000000.0,
            "display": "₦1,000,000.00",
            "livemode": False
        }
    }


@router.get("/data/status", response_model=DeveloperDataStatusResponse)
@router.get("/data/status/", response_model=DeveloperDataStatusResponse)
@router.get("/airtime/status", response_model=DeveloperDataStatusResponse)
@router.get("/airtime/status/", response_model=DeveloperDataStatusResponse)
@router.get("/transaction/status", response_model=DeveloperDataStatusResponse)
@router.get("/transaction/status/", response_model=DeveloperDataStatusResponse)
def get_data_purchase_status(ref: str, user: User = Depends(get_developer_user), db: Session = Depends(get_db)):
    from app.core.exceptions import DeveloperAPIException
    ref = ref.strip()
    if not ref:
        raise DeveloperAPIException("Missing required 'ref' query parameter.", 400)
        
    internal_ref = _build_developer_client_ref(user.id, ref)
        
    # Scope: only see own client transactions
    tx = db.query(Transaction).filter(Transaction.user_id == user.id, Transaction.reference == internal_ref).first()
    if not tx:
        # Fallback to check ServiceTransaction (e.g. for airtime)
        tx_service = db.query(ServiceTransaction).filter(ServiceTransaction.user_id == user.id, ServiceTransaction.reference == internal_ref).first()
        if not tx_service:
            raise DeveloperAPIException("No purchase with that reference is owned by your client.", 404)
        
        status_str = "failed"
        if tx_service.status == TransactionStatus.SUCCESS.value:
            status_str = "delivered"
        elif tx_service.status == TransactionStatus.PENDING.value:
            status_str = "pending"
            
        safe_net = resolve_public_network(tx_service, db=db)
        return {
            "status": True,
            "message": "Transaction found",
            "data": {
                "reference": ref,
                "status": status_str,
                "network": safe_net,
                "mobile_number": tx_service.customer,
                "plan": None,
                "amount_charged": float(tx_service.amount),
                "message": f"Airtime topup of ₦{tx_service.amount} delivered to {tx_service.customer} successfully.",
                "purchased_at": tx_service.created_at.isoformat() if tx_service.created_at else None,
                "queried_at": datetime.now(timezone.utc).isoformat() + "Z",
                "livemode": not getattr(user, "is_test_mode", False),
                "mode": "test" if getattr(user, "is_test_mode", False) else "live"
            }
        }
        
    status_str = "failed"
    if tx.status == TransactionStatus.SUCCESS:
        status_str = "delivered"
    elif tx.status == TransactionStatus.PENDING:
        status_str = "pending"

    public_plan = resolve_public_plan_code(db, tx.data_plan_code, network=tx.network)
    safe_net = resolve_public_network(tx, db=db)
        
    return {
        "status": True,
        "message": "Transaction found",
        "data": {
            "reference": ref,
            "status": status_str,
            "network": safe_net,
            "mobile_number": tx.recipient_phone,
            "plan": public_plan,
            "amount_charged": float(tx.amount),
            "message": (
                f"Data plan delivered to {tx.recipient_phone} successfully."
                if status_str == "delivered"
                else f"Data order for {tx.recipient_phone} is currently {status_str}."
            ),
            "purchased_at": tx.created_at.isoformat() if tx.created_at else None,
            "queried_at": datetime.now(timezone.utc).isoformat() + "Z",
            "livemode": not getattr(user, "is_test_mode", False),
            "mode": "test" if getattr(user, "is_test_mode", False) else "live"
        }
    }


@router.get("/support/transaction/status", response_model=SupportTransactionStatusResponse)
@router.get("/support/transaction/status/", response_model=SupportTransactionStatusResponse)
def get_support_transaction_status(
    ref: Optional[str] = None,
    _: None = Depends(verify_support_lookup_key),
    db: Session = Depends(get_db),
):
    from app.core.exceptions import DeveloperAPIException

    clean_ref = (ref or "").strip()
    if not clean_ref:
        raise DeveloperAPIException("Missing required 'ref' query parameter.", 400)

    # 1. Search primary Transaction table (data, wallet/portal orders) by reference or external_reference
    tx = (
        db.query(Transaction)
        .filter((Transaction.reference == clean_ref) | (Transaction.external_reference == clean_ref))
        .first()
    )
    if tx:
        status_map = {
            TransactionStatus.SUCCESS: "delivered",
            TransactionStatus.PENDING: "pending",
            TransactionStatus.REFUNDED: "refunded",
            TransactionStatus.FAILED: "failed",
        }
        status_str = status_map.get(tx.status, "failed")

        plan_label = None
        if tx.data_plan_code:
            plan_obj = db.query(DataPlan).filter(DataPlan.plan_code == tx.data_plan_code).first()
            if plan_obj and plan_obj.plan_name:
                plan_label = redact_vendor_text(plan_obj.plan_name)
            else:
                plan_label = resolve_public_plan_code(db, tx.data_plan_code, network=tx.network)

        recipient = tx.recipient_phone or "recipient"
        if status_str == "delivered":
            summary = f"Data plan ({plan_label or 'data'}) delivered to {recipient} successfully."
        elif status_str == "pending":
            summary = f"Data purchase ({plan_label or 'data'}) for {recipient} is currently pending."
        elif status_str == "refunded":
            summary = f"Data purchase ({plan_label or 'data'}) for {recipient} failed and was refunded."
        else:
            safe_reason = sanitize_public_error(tx.failure_reason, fallback="") if tx.failure_reason else ""
            reason = f" Reason: {safe_reason}" if safe_reason else ""
            summary = f"Data purchase ({plan_label or 'data'}) for {recipient} failed.{reason}"

        safe_net = resolve_public_network(tx, db=db)
        return {
            "status": True,
            "message": "Transaction found",
            "data": {
                "reference": tx.reference,
                "status": status_str,
                "network": safe_net.lower() if safe_net != "UNKNOWN" else tx.network,
                "mobile_number": tx.recipient_phone,
                "plan": plan_label,
                "amount_charged": float(tx.amount),
                "message": summary,
            },
        }

    # 2. Search ServiceTransaction table (airtime, cable, electricity, exam) by reference or external_reference
    tx_service = (
        db.query(ServiceTransaction)
        .filter(
            (ServiceTransaction.reference == clean_ref)
            | (ServiceTransaction.external_reference == clean_ref)
        )
        .first()
    )
    if tx_service:
        raw_status = (tx_service.status or "").strip().lower()
        if raw_status == TransactionStatus.SUCCESS.value:
            status_str = "delivered"
        elif raw_status == TransactionStatus.PENDING.value:
            status_str = "pending"
        elif raw_status == TransactionStatus.REFUNDED.value:
            status_str = "refunded"
        else:
            status_str = "failed"

        meta = tx_service.meta if isinstance(tx_service.meta, dict) else {}
        plan_label = redact_vendor_text(meta.get("plan_name") or tx_service.product_code or tx_service.tx_type)
        service_label = (tx_service.tx_type or "service").capitalize()
        customer = tx_service.customer or "customer"

        if status_str == "delivered":
            summary = f"{service_label} purchase of ₦{tx_service.amount} delivered to {customer} successfully."
        elif status_str == "pending":
            summary = f"{service_label} purchase of ₦{tx_service.amount} for {customer} is currently pending."
        elif status_str == "refunded":
            summary = f"{service_label} purchase of ₦{tx_service.amount} for {customer} failed and was refunded."
        else:
            safe_reason = sanitize_public_error(tx_service.failure_reason, fallback="") if tx_service.failure_reason else ""
            reason = f" Reason: {safe_reason}" if safe_reason else ""
            summary = f"{service_label} purchase of ₦{tx_service.amount} for {customer} failed.{reason}"

        safe_net = resolve_public_network(tx_service, db=db)
        return {
            "status": True,
            "message": "Transaction found",
            "data": {
                "reference": tx_service.reference,
                "status": status_str,
                "network": safe_net.lower() if safe_net != "UNKNOWN" else tx_service.provider,
                "mobile_number": tx_service.customer,
                "plan": plan_label,
                "amount_charged": float(tx_service.amount),
                "message": summary,
            },
        }

    raise DeveloperAPIException("Transaction not found", 404)


@router.get("/support/customer-lookup")
@router.get("/support/customer-lookup/")
def support_customer_lookup(
    identifier: Optional[str] = None,
    _: None = Depends(verify_support_lookup_key),
    db: Session = Depends(get_db),
):
    from app.core.exceptions import DeveloperAPIException

    raw = (identifier or "").strip()
    if not raw:
        raise DeveloperAPIException("Missing required 'identifier' query parameter (phone or email).", 400)

    user = None
    if "@" in raw:
        user = db.query(User).filter(func.lower(User.email) == raw.lower()).first()
    else:
        digits = "".join(ch for ch in raw if ch.isdigit())
        candidates = {raw}
        if digits:
            candidates.add(digits)
            if digits.startswith("234") and len(digits) == 13:
                candidates.add("0" + digits[3:])
                candidates.add("+" + digits)
            elif digits.startswith("0") and len(digits) == 11:
                candidates.add("234" + digits[1:])
                candidates.add("+234" + digits[1:])
        user = db.query(User).filter(User.phone_number.in_(list(candidates))).first()

    if not user:
        raise DeveloperAPIException("Customer not found", 404)

    now_utc = datetime.now(timezone.utc)
    locked_until = getattr(user, "pin_locked_until", None)
    if locked_until and locked_until.tzinfo is None:
        locked_until = locked_until.replace(tzinfo=timezone.utc)
    pin_locked = bool(locked_until and locked_until > now_utc)

    recent_items = []
    txs = (
        db.query(Transaction)
        .filter(Transaction.user_id == user.id)
        .order_by(Transaction.created_at.desc())
        .limit(5)
        .all()
    )
    for tx in txs:
        recent_items.append({
            "reference": tx.reference,
            "tx_type": tx.tx_type.value if hasattr(tx.tx_type, "value") else str(tx.tx_type),
            "status": tx.status.value if hasattr(tx.status, "value") else str(tx.status),
            "network": tx.network,
            "recipient": tx.recipient_phone,
            "amount": float(tx.amount),
            "created_at": tx.created_at.isoformat() if tx.created_at else None,
        })

    stxs = (
        db.query(ServiceTransaction)
        .filter(ServiceTransaction.user_id == user.id)
        .order_by(ServiceTransaction.created_at.desc())
        .limit(5)
        .all()
    )
    for stx in stxs:
        recent_items.append({
            "reference": stx.reference,
            "tx_type": stx.tx_type,
            "status": stx.status,
            "network": stx.provider,
            "recipient": stx.customer,
            "amount": float(stx.amount),
            "created_at": stx.created_at.isoformat() if stx.created_at else None,
        })

    recent_items.sort(key=lambda item: item.get("created_at") or "", reverse=True)

    return {
        "status": True,
        "message": "Customer found",
        "data": {
            "user": {
                "full_name": user.full_name,
                "email": user.email,
                "phone_number": user.phone_number,
                "has_pin": bool(getattr(user, "pin_hash", None)),
                "pin_locked": pin_locked,
                "is_developer": bool(getattr(user, "is_developer", False)),
                "developer_status": getattr(user, "developer_status", "none"),
            },
            "recent_transactions": recent_items[:5],
        },
    }


@router.get("/wallet/balance", response_model=DeveloperWalletBalanceResponse)
def get_balance(user: User = Depends(get_developer_user), db: Session = Depends(get_db)):
    is_test = getattr(user, "is_test_mode", False)
    if is_test:
        bal = Decimal(str(SANDBOX_BALANCES.get(user.id, 1000000.0)))
    else:
        wallet = get_or_create_wallet(db, user.id)
        bal = wallet.balance
    return {
        "status": True,
        "message": "Wallet balance retrieved successfully",
        "data": {"balance": bal, "currency": "NGN"}
    }


@router.get("/data/plans", response_model=DeveloperDataPlansResponse)
@router.get("/data_plans", response_model=DeveloperDataPlansResponse)
@router.get("/data_plans/", response_model=DeveloperDataPlansResponse)
@router.get("/plans", response_model=DeveloperDataPlansResponse)
@router.get("/plans/", response_model=DeveloperDataPlansResponse)
def list_data_plans(user: User = Depends(get_developer_user), db: Session = Depends(get_db)):
    plans = db.query(DataPlan).filter(DataPlan.is_active == True).all()
    result = []
    for plan in plans:
        price = get_price_for_user(db, plan, user, is_developer=True)
        result.append({
            "plan_id": plan.id,
            "plan_code": branded_plan_code(int(plan.id), plan.network),
            "network": plan.network.upper(),
            "plan_name": redact_vendor_text(plan.plan_name) or "Data Bundle",
            "data_size": plan.data_size,
            "validity": plan.validity,
            "price": float(price)
        })
    return {
        "status": True,
        "message": "Data plans retrieved successfully",
        "data": {"plans": result}
    }


@router.post("/data/purchase", response_model=DeveloperPurchaseResponse)
@router.post("/data", response_model=DeveloperPurchaseResponse)
@router.post("/data/", response_model=DeveloperPurchaseResponse)
@limiter.limit("30/minute")
def developer_buy_data(request: Request, payload: DeveloperDataPurchaseRequest, user: User = Depends(get_developer_user), db: Session = Depends(get_db)):
    from app.core.exceptions import DeveloperAPIException

    # 1. Idempotency Check
    client_ref = _build_developer_client_ref(user.id, payload.reference)
    existing = db.query(Transaction).filter(Transaction.user_id == user.id, Transaction.reference == client_ref).first()
    if existing:
        return {
            "status": existing.status == TransactionStatus.SUCCESS,
            "message": "Duplicate request detected. Transaction already processed.",
            "data": {
                "status": existing.status.value,
                "reference": payload.reference.strip(),
                "amount": float(existing.amount),
                "network": payload.network.upper(),
                "phone_number": payload.phone_number
            }
        }

    # 2. Plan lookup (Support branded MD-<NET>-<ID>, numerical ID, or legacy plan_code/suffix)
    network_key = payload.network.strip().lower()
    plan = None
    branded_id = parse_branded_plan_code(str(payload.plan_id or payload.plan_code or ""))
    if branded_id is not None:
        plan = db.query(DataPlan).filter(
            DataPlan.id == branded_id,
            func.lower(DataPlan.network) == network_key,
            DataPlan.is_active == True
        ).first()
    if not plan:
        try:
            plan_id_int = int(payload.plan_id)
            plan = db.query(DataPlan).filter(
                DataPlan.id == plan_id_int,
                func.lower(DataPlan.network) == network_key,
                DataPlan.is_active == True
            ).first()
        except (ValueError, TypeError):
            pass

    plan_code_val = str(payload.plan_id).strip()
    if not plan and plan_code_val:
        plan = db.query(DataPlan).filter(
            DataPlan.plan_code == plan_code_val,
            func.lower(DataPlan.network) == network_key,
            DataPlan.is_active == True
        ).first()

    if not plan and plan_code_val:
        clean_suffix = plan_code_val.split(":")[-1] if ":" in plan_code_val else plan_code_val
        plan = db.query(DataPlan).filter(
            (
                (DataPlan.provider_plan_id == clean_suffix)
                | (DataPlan.plan_code == f"{network_key}:{clean_suffix}")
                | (DataPlan.plan_code.like(f"%:{clean_suffix}"))
            ),
            func.lower(DataPlan.network) == network_key,
            DataPlan.is_active == True
        ).first()

    if not plan:
        raise DeveloperAPIException("Active data plan not found. Please provide a valid plan ID or system code.", 404)

    price = get_price_for_user(db, plan, user, is_developer=True)
    is_test = getattr(user, "is_test_mode", False)

    if is_test:
        current_sandbox_bal = SANDBOX_BALANCES.get(user.id, 1000000.0)
        if current_sandbox_bal < float(price):
            raise DeveloperAPIException("Insufficient sandbox balance.", 400)
        SANDBOX_BALANCES[user.id] = current_sandbox_bal - float(price)

        phone_clean = payload.phone_number.strip()
        simulated_failed = phone_clean.endswith("0000")

        tx = Transaction(
            user_id=user.id,
            amount=price,
            tx_type=TransactionType.DATA,
            status=TransactionStatus.FAILED if simulated_failed else TransactionStatus.SUCCESS,
            reference=client_ref,
            network=plan.network,
            recipient_phone=phone_clean,
            data_plan_code=plan.plan_code,
            provider="sandbox",
            provider_plan_id="sandbox_test",
            failure_reason="Carrier network timeout (Simulated)" if simulated_failed else None,
        )
        db.add(tx)
        db.commit()

        final_status = "failed" if simulated_failed else "delivered"
        return {
            "status": not simulated_failed,
            "message": "Carrier network timeout (Simulated)" if simulated_failed else "Transaction successful",
            "data": {
                "status": final_status,
                "reference": payload.reference.strip(),
                "amount": float(price),
                "network": payload.network.upper(),
                "phone_number": phone_clean
            }
        }

    wallet = get_or_create_wallet(db, user.id)
    if wallet.is_locked:
        raise DeveloperAPIException("Wallet is locked.", 423)
    if wallet.balance < price:
        raise DeveloperAPIException("Insufficient wallet balance.", 400)

    # 3. Debit Wallet
    try:
        debit_wallet(db, wallet, price, client_ref, f"API Data: {plan.plan_name} ({payload.phone_number})")
    except Exception as e:
        logger.error(f"Developer wallet debit failed: {e}")
        raise DeveloperAPIException("Wallet debit failed.", 400)

    # 4. Save transaction
    tx = Transaction(
        user_id=user.id,
        amount=price,
        cost_price=plan.base_price,
        tx_type=TransactionType.DATA,
        status=TransactionStatus.PENDING,
        reference=client_ref,
        network=plan.network,
        recipient_phone=payload.phone_number.strip(),
        data_plan_code=plan.plan_code,
        provider=plan.provider,
        provider_plan_id=plan.provider_plan_id
    )
    try:
        db.add(tx)
        db.commit()
    except Exception as tx_err:
        db.rollback()
        logger.error(f"Failed to save pending developer transaction {client_ref}: {tx_err}")
        try:
            credit_wallet(db, wallet, price, f"{client_ref}_err_refund", "Refund: failed to initialize developer order")
        except Exception:
            db.rollback()
        raise DeveloperAPIException("Failed to initialize purchase transaction.", 500)

    # -----------------------------
    # Release DB connection
    # -----------------------------
    tx_id = tx.id
    user_id = user.id
    plan_name = plan.plan_name
    plan_provider = plan.provider
    plan_provider_plan_id = plan.provider_plan_id or plan.plan_code
    plan_fallback_provider = getattr(plan, "fallback_provider", None)
    plan_fallback_provider_plan_id = getattr(plan, "fallback_provider_plan_id", None)
    plan_dispatch_count = getattr(plan, "dispatch_count", 1) or 1
    plan_dispatch_plan_id = getattr(plan, "dispatch_plan_id", None)
    phone = payload.phone_number.strip()
    db.close()

    # 5. Route to Provider
    def _execute_provider(target_provider, target_plan_id, target_ref):
        p_res = {"status": "pending", "error": "Provider routing failed"}
        p_name = str(target_provider or "").strip().lower()
        try:
            if p_name in ("smeplug", "sim"):
                sme = SMEPlugProvider()
                sme_network_map = {"mtn": 1, "airtel": 2, "9mobile": 3, "glo": 4}
                net_id = sme_network_map.get(network_key, 2)
                p_res = sme.purchase_network_data(net_id, phone, target_plan_id, target_ref)
            elif p_name == "simplug":
                simplug = SIMPlugProvider()
                simplug_network_map = {"mtn": 1, "glo": 2, "9mobile": 3, "airtel": 4}
                net_id = simplug_network_map.get(network_key, 1)
                p_res = simplug.purchase_network_data(net_id, phone, target_plan_id, target_ref)
            elif p_name == "mzdata":
                mzdata = MZDataProvider()
                mzdata_network_map = {"mtn": 1, "airtel": 2, "glo": 3, "9mobile": 4}
                net_id = mzdata_network_map.get(network_key, 1)
                p_res = mzdata.purchase_network_data(net_id, phone, target_plan_id, target_ref)
            elif p_name == "amigo" or (not p_name and network_key in {"mtn", "glo", "airtel", "9mobile"}):
                amigo = AmigoClient()
                amigo_payload = {
                    "network": resolve_network_id(network_key),
                    "mobile_number": phone,
                    "plan": normalize_plan_code(target_plan_id),
                    "Ported_number": True
                }
                res = amigo.purchase_data(amigo_payload, idempotency_key=target_ref)
                if res.get("success") or str(res.get("status")).lower() in {"delivered", "success", "successful"}:
                    p_res = {"status": "success", "provider_reference": str(res.get("reference") or "")}
                elif str(res.get("status")).lower() in {"pending", "processing"}:
                    p_res = {"status": "pending", "provider_reference": str(res.get("reference") or "")}
                else:
                    p_res = {"status": "failed", "error": res.get("message") or "Amigo reported failure"}
            elif p_name == "clubkonnect" or (not p_name and network_key == "9mobile"):
                bills = get_bills_provider()
                res = bills.purchase_data(network_key, phone, target_plan_id, amount=float(price), request_id=target_ref)
                if res.ok:
                    p_res = {"status": "success", "provider_reference": res.external_reference}
                elif res.is_pending:
                    p_res = {"status": "pending", "provider_reference": res.external_reference}
                else:
                    p_res = {"status": "failed", "error": res.message}
            elif p_name in ("telecom_abode", "telecomabode"):
                from app.providers.telecom_abode_provider import TelecomAbodeProvider
                telecom = TelecomAbodeProvider()
                clean_plan_id = str(target_plan_id or "").strip()
                if ":" in clean_plan_id:
                    clean_plan_id = clean_plan_id.split(":")[-1]
                elif clean_plan_id.startswith(f"{p_name}.") and clean_plan_id.count(".") >= 2:
                    clean_plan_id = clean_plan_id.split(".")[-1]
                p_res = telecom.purchase_data(
                    network=network_key,
                    phone=phone,
                    plan_id=clean_plan_id,
                    request_id=target_ref
                )
            elif p_name == "autosync":
                from app.providers.autosync_provider import AutosyncProvider
                autosync = AutosyncProvider()
                p_res = autosync.purchase_network_data(
                    network=network_key,
                    phone=phone,
                    plan_id=target_plan_id,
                    client_request_id=target_ref,
                    data_type=getattr(plan, "data_type", "Gifting")
                )
            elif p_name == "boltnet":
                from app.providers.boltnet_provider import BoltnetProvider
                boltnet = BoltnetProvider()
                boltnet_network_map = {"mtn": 1, "airtel": 2, "glo": 3, "9mobile": 4}
                net_id = boltnet_network_map.get(network_key, 1)
                p_res = boltnet.purchase_network_data(net_id, phone, str(target_plan_id), target_ref)
            elif p_name == "switch":
                from app.providers.switch_provider import SwitchProvider
                sw = SwitchProvider(db=db)
                p_res = sw.purchase_network_data(
                    network=network_key,
                    phone=phone,
                    plan_id=str(target_plan_id),
                    client_request_id=target_ref,
                )
            elif p_name and p_name not in ("amigo", "clubkonnect", "smeplug", "simplug", "sim", "autosync", "mzdata", "boltnet", "telecom_abode", "telecomabode", "switch"):
                from app.core.database import SessionLocal
                import requests
                _db = SessionLocal()
                try:
                    prov = _db.query(IntegrationProvider).filter(IntegrationProvider.identifier == p_name).first()
                    if prov and prov.api_key:
                        raw_b = str(prov.base_url or "").strip().rstrip("/")
                        if raw_b.endswith("/developer"):
                            raw_b = raw_b[:-10].rstrip("/")
                        if not raw_b.endswith("/api/v1"):
                            b_url = f"{raw_b}/api/v1"
                        else:
                            b_url = raw_b

                        buy_url = f"{b_url}/developer/data/purchase"
                        hdrs = {
                            "Authorization": f"Bearer {prov.api_key}",
                            "X-API-Key": prov.api_key,
                            "Content-Type": "application/json",
                            "Accept": "application/json",
                        }
                        c_plan_id = str(target_plan_id).strip()
                        if ":" in c_plan_id:
                            c_plan_id = c_plan_id.split(":")[-1]
                        body = {
                            "network": network_key,
                            "phone_number": phone,
                            "plan_id": int(c_plan_id) if c_plan_id.isdigit() else c_plan_id,
                            "reference": target_ref,
                        }
                        resp = requests.post(buy_url, json=body, headers=hdrs, timeout=20)
                        if resp.status_code in (200, 201):
                            p_data = resp.json()
                            if p_data.get("status"):
                                p_res = {"status": "success", "provider_reference": str(p_data.get("reference") or target_ref)}
                            else:
                                p_res = {"status": "failed", "error": p_data.get("message") or "Provider reported failure"}
                        else:
                            p_res = {"status": "failed", "error": f"HTTP {resp.status_code}: {resp.text[:100]}"}
                    else:
                        p_res = {"status": "failed", "error": f"Provider '{p_name}' not configured or inactive"}
                except Exception as dyn_err:
                    p_res = {"status": "failed", "error": str(dyn_err)}
                finally:
                    _db.close()
            else:
                p_res = {"status": "failed", "error": f"No active provider route configured for '{p_name or 'unknown'}'"}
        except Exception as exc:
            logger.error("Developer purchase provider call exception: %s", exc)
            p_res = {"status": "pending", "error": str(exc)}
        record_provider_outcome(p_name, p_res)
        return p_res

    provider_res = {"status": "pending", "error": "Provider routing failed"}
    partial_refund_amount = Decimal("0")
    start_time = time.time()

    active_provider, active_plan_id, bypassed_primary = select_provider_with_circuit_breaker(
        plan_provider, plan_provider_plan_id, plan_fallback_provider, plan_fallback_provider_plan_id
    )
    transaction_provider = active_provider
    if bypassed_primary:
        from app.core.database import SessionLocal
        _db_cb = SessionLocal()
        try:
            _tx_cb = _db_cb.query(Transaction).get(tx_id)
            if _tx_cb:
                _tx_cb.provider = active_provider
                _db_cb.commit()
        except Exception as _cb_err:
            logger.warning("Failed to record developer circuit-breaker provider in DB: %s", _cb_err)
        finally:
            _db_cb.close()

    is_multi_dispatch = bool(plan_dispatch_count > 1)
    if not is_multi_dispatch:
        provider_res = _execute_provider(active_provider, active_plan_id, client_ref)
        if not bypassed_primary and provider_res.get("status") == "failed" and plan_fallback_provider:
            logger.warning(f"Developer primary provider {plan_provider} failed; falling back to {plan_fallback_provider}")
            from app.core.database import SessionLocal
            _db_fb = SessionLocal()
            try:
                _tx_fb = _db_fb.query(Transaction).get(tx_id)
                if _tx_fb:
                    _tx_fb.provider = plan_fallback_provider
                    _db_fb.commit()
            except Exception as _fb_err:
                logger.warning("Failed to record developer fallback provider in DB: %s", _fb_err)
            finally:
                _db_fb.close()

            provider_res = _execute_provider(plan_fallback_provider, plan_fallback_provider_plan_id or plan_provider_plan_id, client_ref)
            transaction_provider = plan_fallback_provider
    else:
        logger.info(
            "Executing Developer Multi-Dispatch (%d parts) for %s (ref=%s) to %s",
            plan_dispatch_count, plan_name, client_ref, phone
        )
        sub_plan_id = active_plan_id if bypassed_primary else (plan_dispatch_plan_id or plan_provider_plan_id)
        dispatch_results = []
        for idx in range(plan_dispatch_count):
            if idx > 0:
                time.sleep(1.5)
            part_ref = f"{client_ref}_p{idx+1}"
            sub_res = _execute_provider(active_provider, sub_plan_id, part_ref)
            if not bypassed_primary and sub_res.get("status") == "failed" and plan_fallback_provider:
                fallback_sub_id = plan_fallback_provider_plan_id or sub_plan_id
                from app.core.database import SessionLocal
                _db_fb = SessionLocal()
                try:
                    _tx_fb = _db_fb.query(Transaction).get(tx_id)
                    if _tx_fb:
                        _tx_fb.provider = plan_fallback_provider
                        _db_fb.commit()
                except Exception as _fb_err:
                    logger.warning("Failed to record developer fallback provider in DB: %s", _fb_err)
                finally:
                    _db_fb.close()
                sub_res = _execute_provider(plan_fallback_provider, fallback_sub_id, part_ref)
            dispatch_results.append(sub_res)

        success_parts = [r for r in dispatch_results if r.get("status") == "success"]
        pending_parts = [r for r in dispatch_results if r.get("status") == "pending"]
        failed_parts = [r for r in dispatch_results if r.get("status") == "failed"]
        all_ext_refs = [str(r.get("provider_reference")) for r in dispatch_results if r.get("provider_reference")]
        combined_ext_ref = ", ".join(all_ext_refs) if all_ext_refs else None

        if len(success_parts) == plan_dispatch_count:
            provider_res = {"status": "success", "provider_reference": combined_ext_ref}
        elif len(failed_parts) == plan_dispatch_count:
            first_err = failed_parts[0].get("error") if failed_parts else "All dispatch parts failed"
            provider_res = {"status": "failed", "error": first_err}
        elif len(pending_parts) > 0 and len(failed_parts) == 0:
            provider_res = {"status": "pending", "provider_reference": combined_ext_ref}
        else:
            failed_ratio = Decimal(str(len(failed_parts))) / Decimal(str(plan_dispatch_count))
            partial_refund_amount = (price * failed_ratio).quantize(Decimal("0.01"))
            provider_res = {
                "status": "partial_success",
                "provider_reference": combined_ext_ref,
                "partial_info": f"{len(success_parts)}/{plan_dispatch_count} delivered",
            }

    duration_ms = (time.time() - start_time) * 1000

    # RE-ACQUIRE DB CONNECTION
    from app.core.database import SessionLocal
    db2 = SessionLocal()
    try:
        tx = db2.query(Transaction).get(tx_id)
        user = db2.query(User).get(user_id)
        wallet = get_or_create_wallet(db2, user_id)

        # 6. Update Transaction Status
        final_status = provider_res.get("status", "pending")
        if final_status == "success":
            if tx.status == TransactionStatus.REFUNDED:
                logger.warning(
                    "SECURITY REVERSAL: Developer transaction %s was prematurely refunded during fallback, but delivered successfully. Re-debiting wallet ₦%s",
                    client_ref, price
                )
                try:
                    debit_wallet(
                        db2,
                        wallet,
                        price,
                        f"{client_ref}_reversal",
                        f"Reversal of premature refund: {plan_name} delivered successfully via {transaction_provider}"
                    )
                except Exception as debit_err:
                    logger.critical("Failed to re-debit developer wallet: %s", debit_err)
            tx.status = TransactionStatus.SUCCESS
            tx.failure_reason = None
        elif final_status == "partial_success":
            tx.status = TransactionStatus.SUCCESS
            tx.failure_reason = f"Partial delivery: {provider_res.get('partial_info')}"
            if partial_refund_amount > 0 and tx.status != TransactionStatus.REFUNDED:
                credit_wallet(db2, wallet, partial_refund_amount, f"{client_ref}_refund", f"Partial Refund ({provider_res.get('partial_info')}): {plan_name}")
        elif final_status == "failed":
            if tx.status != TransactionStatus.REFUNDED:
                credit_wallet(db2, wallet, price, client_ref, f"Refund: {plan_name} API purchase failed")
            tx.status = TransactionStatus.REFUNDED
            tx.failure_reason = str(provider_res.get("error"))[:255]
        else:
            tx.status = TransactionStatus.PENDING

        tx.provider = transaction_provider
        tx.external_reference = provider_res.get("provider_reference")
        db2.commit()

        # 7. Write Log
        api_log = ApiLog(
            user_id=user.id,
            service=tx.provider or "data_api",
            endpoint="/developer/data/purchase",
            status_code=200,
            duration_ms=Decimal(str(round(duration_ms, 2))),
            reference=client_ref,
            success=1 if final_status == "success" else 0
        )
        db2.add(api_log)
        db2.commit()
    finally:
        db2.close()

    is_success = final_status in ("success", "pending")
    return {
        "status": is_success,
        "message": (
            "Transaction processing."
            if final_status == "pending"
            else sanitize_public_error(provider_res.get("error"), fallback="Data purchase failed and your wallet has been refunded.")
            if final_status == "failed"
            else "Transaction successful"
        ),
        "data": {
            "status": final_status,
            "reference": payload.reference.strip(),
            "amount": float(price),
            "network": payload.network.upper(),
            "phone_number": payload.phone_number
        }
    }


@router.post("/airtime/purchase", response_model=DeveloperPurchaseResponse)
@router.post("/airtime", response_model=DeveloperPurchaseResponse)
@router.post("/airtime/", response_model=DeveloperPurchaseResponse)
@router.post("/topup", response_model=DeveloperPurchaseResponse)
@router.post("/topup/", response_model=DeveloperPurchaseResponse)
@limiter.limit("30/minute")
def developer_buy_airtime(request: Request, payload: DeveloperAirtimePurchaseRequest, user: User = Depends(get_developer_user), db: Session = Depends(get_db)):
    from app.core.exceptions import DeveloperAPIException
    client_ref = _build_developer_client_ref(user.id, payload.reference)
    existing = db.query(ServiceTransaction).filter(ServiceTransaction.user_id == user.id, ServiceTransaction.reference == client_ref).first()
    if existing:
        return {
            "status": existing.status == TransactionStatus.SUCCESS.value,
            "message": "Duplicate request detected. Transaction already processed.",
            "data": {
                "status": existing.status,
                "reference": payload.reference.strip(),
                "amount": float(existing.amount),
                "network": payload.network.upper(),
                "phone_number": payload.phone_number
            }
        }

    base_amount = payload.amount
    # Resolve discount
    from app.api.v1.endpoints.services import get_service_charge_for_user
    charge_amount, margin = get_service_charge_for_user(
        db,
        tx_type=TransactionType.AIRTIME.value,
        provider=payload.network.strip().lower(),
        base_amount=base_amount,
        user_role=user.role,
    )
    if charge_amount <= 0:
        raise DeveloperAPIException("Invalid final purchase amount.", 400)

    is_test = getattr(user, "is_test_mode", False)
    if is_test:
        current_sandbox_bal = SANDBOX_BALANCES.get(user.id, 1000000.0)
        if current_sandbox_bal < float(charge_amount):
            raise DeveloperAPIException("Insufficient sandbox balance.", 400)
        SANDBOX_BALANCES[user.id] = current_sandbox_bal - float(charge_amount)

        phone_clean = payload.phone_number.strip()
        simulated_failed = phone_clean.endswith("0000")

        tx = ServiceTransaction(
            user_id=user.id,
            reference=client_ref,
            tx_type=TransactionType.AIRTIME.value,
            amount=charge_amount,
            status=TransactionStatus.FAILED.value if simulated_failed else TransactionStatus.SUCCESS.value,
            provider=f"sandbox:{payload.network.strip().lower()}",
            external_reference=f"SANDBOX_{client_ref}",
            customer=phone_clean,
            failure_reason="Carrier network timeout (Simulated)" if simulated_failed else None,
            meta={
                "network": payload.network.strip().lower(),
                "phone_number": phone_clean,
                "base_amount": str(base_amount),
                "margin_applied": str(margin),
                "charge_amount": str(charge_amount),
                "simulated": True,
            },
        )
        db.add(tx)
        db.commit()

        final_status = "failed" if simulated_failed else "delivered"
        return {
            "status": not simulated_failed,
            "message": "Carrier network timeout (Simulated)" if simulated_failed else "Transaction successful",
            "data": {
                "status": final_status,
                "reference": payload.reference.strip(),
                "amount": float(charge_amount),
                "network": payload.network.upper(),
                "phone_number": phone_clean
            }
        }

    wallet = get_or_create_wallet(db, user.id)
    if wallet.is_locked:
        raise DeveloperAPIException("Wallet is locked.", 423)
    if wallet.balance < charge_amount:
        raise DeveloperAPIException("Insufficient wallet balance.", 400)

    # 1. Debit Wallet
    try:
        debit_wallet(db, wallet, charge_amount, client_ref, f"API Airtime: ₦{base_amount} ({payload.phone_number})")
    except Exception as e:
        logger.error(f"Developer airtime debit failed: {e}")
        raise DeveloperAPIException("Wallet debit failed.", 400)

    # 2. Save Transaction
    tx = ServiceTransaction(
        user_id=user.id,
        reference=client_ref,
        tx_type=TransactionType.AIRTIME.value,
        amount=charge_amount,
        status=TransactionStatus.PENDING.value,
        provider=payload.network.strip().lower(),
        customer=payload.phone_number.strip(),
        meta={
            "network": payload.network.strip().lower(),
            "phone_number": payload.phone_number.strip(),
            "base_amount": str(base_amount),
            "margin_applied": str(margin),
            "charge_amount": str(charge_amount),
        },
    )
    try:
        db.add(tx)
        db.commit()
    except Exception as tx_err:
        db.rollback()
        logger.error(f"Failed to save pending developer transaction {client_ref}: {tx_err}")
        try:
            credit_wallet(db, wallet, price, f"{client_ref}_err_refund", "Refund: failed to initialize developer order")
        except Exception:
            db.rollback()
        raise DeveloperAPIException("Failed to initialize purchase transaction.", 500)

    # -----------------------------
    # Release DB connection
    # -----------------------------
    tx_id = tx.id
    user_id = user.id
    db.close()

    # 3. Route to Provider
    start_time = time.time()
    provider_res = {"status": "pending", "error": "Provider confirmation pending"}
    provider_used = "unknown"
    provider_meta = None
    try:
        provider = get_bills_provider("airtime")
        provider_used = getattr(provider, "name", None) or type(provider).__name__
        result = provider.purchase_airtime(payload.network.strip().lower(), payload.phone_number.strip(), float(base_amount))
        provider_meta = getattr(result, "meta", None)
        
        if result.success:
            provider_res = {"status": "success", "provider_reference": result.external_reference}
        else:
            provider_res = {"status": "failed", "error": result.message or "Provider rejected airtime"}
    except Exception as exc:
        logger.error("Developer airtime provider exception: %s", exc)
        provider_res = {"status": "pending", "error": str(exc)}

    duration_ms = (time.time() - start_time) * 1000

    # RE-ACQUIRE DB CONNECTION
    from app.core.database import SessionLocal
    db2 = SessionLocal()
    try:
        tx = db2.query(ServiceTransaction).get(tx_id)
        user = db2.query(User).get(user_id)
        wallet = get_or_create_wallet(db2, user_id)

        # 4. Handle Result
        final_status = provider_res.get("status", "pending")
        tx.status = TransactionStatus.SUCCESS.value if final_status == "success" else (TransactionStatus.FAILED.value if final_status == "failed" else TransactionStatus.PENDING.value)
        tx.external_reference = provider_res.get("provider_reference")
        try:
            existing_raw = json.loads(tx.provider_raw_response) if tx.provider_raw_response else {}
            if not isinstance(existing_raw, dict):
                existing_raw = {"raw": existing_raw}
            existing_raw["provider_used"] = provider_used
            if provider_meta is not None:
                existing_raw["provider_meta"] = provider_meta
            tx.provider_raw_response = json.dumps(existing_raw, default=str)
        except Exception:
            pass

        if final_status == "failed":
            tx.failure_reason = f"[{provider_used}] {provider_res.get('error')}"[:255]
            credit_wallet(db2, wallet, charge_amount, client_ref, "API Refund: Airtime purchase failed")
            tx.status = TransactionStatus.REFUNDED.value
        db2.commit()

        # 5. Write Log
        api_log = ApiLog(
            user_id=user.id,
            service="airtime_api",
            endpoint="/developer/airtime/purchase",
            status_code=200,
            duration_ms=Decimal(str(round(duration_ms, 2))),
            reference=client_ref,
            success=1 if final_status == "success" else 0
        )
        db2.add(api_log)
        db2.commit()
    finally:
        db2.close()

    is_success = final_status in ("success", "pending")
    return {
        "status": is_success,
        "message": (
            "Transaction processing."
            if final_status == "pending"
            else sanitize_public_error(provider_res.get("error"), fallback="Airtime purchase failed and your wallet has been refunded.")
            if final_status == "failed"
            else "Transaction successful"
        ),
        "data": {
            "status": final_status,
            "reference": payload.reference.strip(),
            "amount": float(charge_amount),
            "network": payload.network.upper(),
            "phone_number": payload.phone_number
        }
    }
