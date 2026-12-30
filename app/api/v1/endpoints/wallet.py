import secrets
import re
import logging
import hashlib
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from app.core.database import get_db
from app.core.config import get_settings
from app.core.security import verify_pin
from app.dependencies import get_current_user, require_admin
from app.models import User, Transaction, TransactionType, TransactionStatus
from sqlalchemy import or_
import uuid
from app.models.wallet_ledger import LedgerType
from app.services.transaction_pin import verify_pin_for_user
from app.schemas.wallet import (
    WalletOut,
    FundWalletRequest,
    LedgerOut,
    BankTransferAccountsResponse,
    CreateBankTransferAccountsRequest,
    BankAccountOut,
    TransferVerifyRequest,
    TransferVerifyResponse,
    TransferRequest,
    BankOut,
    BankResolveRequest,
    BankResolveResponse,
    BankWithdrawalRequest,
    BankWithdrawalResponse,
    LinkKycRequest,
    LinkKycResponse,
)
from app.services.wallet import get_or_create_wallet, credit_wallet, verify_transfer_recipient, execute_wallet_transfer
from app.services.referrals import record_referral_first_deposit_reward
from app.services.paystack import (
    create_paystack_checkout,
    verify_paystack_signature,
    verify_paystack_transaction,
    get_or_create_dedicated_account,
    get_paystack_customer,
    PaystackError,
    list_nigerian_banks,
    resolve_bank_account,
    create_transfer_recipient,
    initiate_transfer,
    verify_paystack_transfer,
)
from app.services.monnify import (
    init_monnify_transaction,
    verify_monnify_signature,
    reserve_monnify_account,
    get_reserved_account_details,
    update_monnify_kyc_info,
)
from app.services.billstack import (
    generate_billstack_virtual_account,
    upgrade_billstack_kyc,
)
try:
    from app.services.aspfiy import AspfiyService
except ImportError:
    try:
        from app.services.aspify import AspfiyService
    except ImportError:
        AspfiyService = None
from app.middlewares.rate_limit import limiter
from app.models import WalletLedger
from app.models.virtual_account import VirtualAccount, VirtualAccountProvider, VirtualAccountStatus
from app.models.integration import PaymentGateway

try:
    from app.core.tenant import is_meledata_tenant, get_tenant_brand
except ImportError:
    def is_meledata_tenant(request=None) -> bool:
        return False
    def get_tenant_brand(request=None) -> str:
        return "default"

def is_gateway_active(db: Session, identifier: str, fallback_setting: bool) -> bool:
    aliases = [identifier, identifier.lower(), identifier.upper(), identifier.capitalize()]
    if identifier.lower() in ("asfiy", "aspfiy", "aspify"):
        aliases = ["aspfiy", "asfiy", "aspify", "ASPFIY", "ASFIY", "ASPIFY", "Aspfiy", "Asfiy", "Aspify"]
    gw = db.query(PaymentGateway).filter(PaymentGateway.identifier.in_(aliases)).first()
    if gw:
        has_key = bool((gw.secret_key or gw.public_key or "").strip())
        if identifier.lower() in ("paystack", "monnify"):
            return bool(gw.is_active and (has_key or fallback_setting))
        return bool(gw.is_active or fallback_setting)
    return bool(fallback_setting)

router = APIRouter()
settings = get_settings()
logger = logging.getLogger(__name__)

def format_bank_display_name(raw_name: str) -> str:
    if not raw_name:
        return "Bank"
    name = str(raw_name).strip()
    lower = name.lower()
    if "9psb" in lower or "9 payment" in lower:
        return "9 Payment Service Bank (9PSB)"
    if "safehaven" in lower or "safe haven" in lower:
        return "Safehaven Microfinance Bank"
    if "moniepoint" in lower or "monnify" in lower:
        return "Moniepoint Microfinance Bank"
    if "palmpay" in lower:
        return "PalmPay"
    if "titan" in lower or "paystack" in lower:
        return "Titan Trust Bank"
    if "paga" in lower or "aspfiy" in lower or "aspify" in lower:
        return "Paga"
    if "wema" in lower:
        return "Wema Bank"
    if "sterling" in lower:
        return "Sterling Bank"
    return name

def _transfer_account_reference(user: User, request: Optional[Request] = None) -> str:
    # Stable per-user reference so we can fetch accounts later without DB storage.
    brand = get_tenant_brand(request)
    if brand == "meledata":
        return f"MELEDATA_{user.id}"
    elif brand != "default":
        return f"{brand.upper()}_{user.id}"
    return f"AXISVTU_{user.id}"


def _parse_reserved_accounts(payload: dict) -> list[dict]:
    body = payload.get("responseBody") or payload.get("data") or payload.get("response") or {}
    accounts = body.get("accounts") or []
    out = []
    for a in accounts:
        out.append(
            {
                "bank_name": a.get("bankName") or a.get("bank") or a.get("bank_name") or "Bank",
                "account_number": a.get("accountNumber") or a.get("account_number") or "",
                "account_name": a.get("accountName") or a.get("account_name"),
                "bank_code": a.get("bankCode") or a.get("bank_code") or "000",
            }
        )
    return [a for a in out if a.get("account_number")]


def _parse_paystack_dedicated_account(payload: dict) -> list[dict]:
    account = payload or {}
    bank = account.get("bank") or {}
    return [
        {
            "bank_name": bank.get("name") or bank.get("bank_name") or "Bank",
            "account_number": account.get("account_number") or "",
            "account_name": account.get("account_name"),
        }
    ]


def _safe_ref(prefix: str, value: str) -> str:
    raw = f"{prefix}_{value or ''}"
    cleaned = re.sub(r"[^A-Za-z0-9_]", "_", raw)
    return cleaned[:64] if len(cleaned) <= 64 else cleaned[:64]


def _maybe_reward_first_deposit(db: Session, *, user: User, reference: str, amount: Decimal, status: TransactionStatus, request: Request | None = None) -> None:
    try:
        record_referral_first_deposit_reward(
            db,
            user=user,
            transaction_reference=reference,
            deposit_amount=amount,
            transaction_status=status.value if hasattr(status, "value") else str(status),
            request=request,
        )
    except Exception as exc:
        db.rollback()
        logger.warning("Referral first deposit reward failed for %s: %s", reference, exc)


def _normalize_phone(value: str | None) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    return digits or None


def _canonical_phone(value: str | None) -> str | None:
    digits = _normalize_phone(value)
    if not digits:
        return None
    if digits.startswith("234") and len(digits) >= 13:
        return f"0{digits[3:13]}"
    if digits.startswith("0") and len(digits) == 11:
        return digits
    if len(digits) == 10:
        return f"0{digits}"
    return digits


def _phone_variants(value: str | None) -> set[str]:
    digits = _normalize_phone(value)
    if not digits:
        return set()
    out = {digits}
    if digits.startswith("234") and len(digits) >= 13:
        out.add(f"0{digits[3:13]}")
        out.add(digits[3:13])
    if digits.startswith("0") and len(digits) == 11:
        out.add(f"234{digits[1:]}")
        out.add(digits[1:])
    if len(digits) == 10:
        out.add(f"0{digits}")
        out.add(f"234{digits}")
    return {item for item in out if item}


def _find_user_by_phone(db: Session, phone: str | None, exclude_user_id: int | None = None) -> User | None:
    variants = _phone_variants(phone)
    if not variants:
        return None
    users = db.query(User).filter(User.phone_number.isnot(None)).all()
    for candidate in users:
        if exclude_user_id is not None and candidate.id == exclude_user_id:
            continue
        if _phone_variants(candidate.phone_number) & variants:
            return candidate
    return None


def _extract_paystack_email(data: dict) -> str:
    customer = data.get("customer") or {}
    metadata = data.get("metadata") or {}
    email = (
        customer.get("email")
        or metadata.get("customer_email")
        or metadata.get("email")
        or ""
    )
    email = str(email).strip().lower()
    if email:
        return email

    customer_code = (
        customer.get("customer_code")
        or customer.get("code")
        or customer.get("id")
        or ""
    )
    if customer_code:
        try:
            customer_data = (get_paystack_customer(str(customer_code)).get("data") or {})
            email = str(customer_data.get("email") or "").strip().lower()
            if email:
                return email
        except Exception as exc:
            logger.warning("Paystack customer lookup failed for %s: %s", customer_code, exc)
    return ""


def _resolve_paystack_transfer_user(db: Session, data: dict) -> User | None:
    # 1. Check VirtualAccount table by receiver account number (most precise for dedicated virtual accounts)
    account_num = None
    if isinstance(data.get("dedicated_account"), dict):
        account_num = data.get("dedicated_account", {}).get("account_number")
    if not account_num and isinstance(data.get("authorization"), dict):
        account_num = data.get("authorization", {}).get("receiver_bank_account_number")
    if not account_num:
        account_num = data.get("receiver_account_number") or data.get("account_number")
    if account_num:
        clean_acc = str(account_num).strip()
        v_acc = db.query(VirtualAccount).filter(
            VirtualAccount.account_number == clean_acc,
            VirtualAccount.provider == VirtualAccountProvider.PAYSTACK,
        ).first()
        if v_acc and v_acc.user_id:
            user = db.query(User).filter(User.id == v_acc.user_id).first()
            if user:
                return user

    # 2. Check by customer email
    email = _extract_paystack_email(data)
    if email:
        user = db.query(User).filter(User.email == email).first()
        if user:
            return user

    # 3. Check by customer phone number
    customer = data.get("customer") or {}
    metadata = data.get("metadata") or {}
    authorization = data.get("authorization") or {}
    phone = (
        customer.get("phone")
        or metadata.get("phone_number")
        or metadata.get("phone")
        or authorization.get("sender_phone")
        or ""
    )
    user = _find_user_by_phone(db, str(phone))
    if user:
        return user
    return None


def _to_paystack_phone(value: str | None) -> str | None:
    digits = _normalize_phone(value)
    if not digits:
        return None
    if digits.startswith("234") and len(digits) >= 13:
        return digits[:13]
    if digits.startswith("0") and len(digits) == 11:
        return f"234{digits[1:]}"
    if len(digits) == 10:
        return f"234{digits}"
    return digits


@router.get("/me", response_model=WalletOut)
def get_wallet(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    wallet = get_or_create_wallet(db, user.id)
    return wallet


@router.get("/ledger", response_model=list[LedgerOut])
def get_ledger(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    wallet = get_or_create_wallet(db, user.id)
    entries = db.query(WalletLedger).filter(WalletLedger.wallet_id == wallet.id).order_by(WalletLedger.id.desc()).limit(50).all()
    return entries


@router.get("/bank-transfer-accounts", response_model=BankTransferAccountsResponse)
def get_bank_transfer_accounts(request: Request = None, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    all_accounts = []
    requires_kyc = False
    requires_phone = False
    messages = []
    account_reference = _transfer_account_reference(user, request)

    # 1. Fetch/Create Paystack Dedicated Account if Enabled
    if is_gateway_active(db, "paystack", bool(settings.paystack_dedicated_enabled and settings.paystack_secret_key)):
        try:
            db_paystack = db.query(VirtualAccount).filter(
                VirtualAccount.user_id == user.id,
                VirtualAccount.provider.in_([VirtualAccountProvider.PAYSTACK, "paystack", "PAYSTACK"])
            ).all()
            active_paystack = [acc for acc in db_paystack if acc.status in (VirtualAccountStatus.ACTIVE, "active", "ACTIVE") and acc.account_number]
            if active_paystack:
                for db_acc in active_paystack:
                    all_accounts.append({
                        "bank_name": db_acc.bank_name,
                        "account_number": db_acc.account_number,
                        "account_name": db_acc.account_name,
                    })
            else:
                phone = _to_paystack_phone(user.phone_number)
                try:
                    first = (user.full_name or "").strip().split(" ")[0] or "Mele"
                    last = " ".join((user.full_name or "").strip().split(" ")[1:]) or first
                    dedicated = get_or_create_dedicated_account(
                        email=user.email,
                        first_name=first,
                        last_name=last,
                        phone=phone,
                    )
                    paystack_accs = _parse_paystack_dedicated_account(dedicated)
                    if paystack_accs:
                        for acc in paystack_accs:
                            bank_slug = acc["bank_name"].lower().replace(" ", "_")
                            cust_ref = f"{account_reference}_paystack_{bank_slug}"
                            existing_va = db.query(VirtualAccount).filter(
                                (VirtualAccount.customer_reference == cust_ref) |
                                (VirtualAccount.account_number == acc["account_number"]) |
                                (
                                    (VirtualAccount.user_id == user.id)
                                    & (VirtualAccount.provider.in_([VirtualAccountProvider.PAYSTACK, "paystack", "PAYSTACK"]))
                                )
                            ).first()
                            if existing_va:
                                existing_va.user_id = user.id
                                existing_va.provider = VirtualAccountProvider.PAYSTACK
                                existing_va.account_number = acc["account_number"]
                                existing_va.account_name = acc["account_name"]
                                existing_va.bank_name = acc["bank_name"]
                                existing_va.bank_code = "000"
                                existing_va.status = VirtualAccountStatus.ACTIVE
                            else:
                                db_acc = VirtualAccount(
                                    user_id=user.id,
                                    provider=VirtualAccountProvider.PAYSTACK,
                                    account_number=acc["account_number"],
                                    account_name=acc["account_name"],
                                    bank_name=acc["bank_name"],
                                    bank_code="000",
                                    customer_reference=cust_ref,
                                    reservation_reference=f"paystack_{user.id}_{bank_slug}_{secrets.token_hex(4)}",
                                    status=VirtualAccountStatus.ACTIVE,
                                )
                                db.add(db_acc)
                        db.commit()
                        all_accounts.extend(paystack_accs)
                except PaystackError as exc:
                    detail = str(exc)
                    lower_detail = detail.lower()
                    if (not phone) and ("phone" in lower_detail or "mobile" in lower_detail):
                        requires_phone = True
                    else:
                        requires_kyc = True
                    messages.append(f"Paystack: {detail}")
                    
                    # Cache failure to prevent retry loop
                    try:
                        db.add(VirtualAccount(
                            user_id=user.id,
                            provider=VirtualAccountProvider.PAYSTACK,
                            account_number="",
                            account_name="Failed",
                            bank_name="Paystack",
                            bank_code="000",
                            customer_reference=f"failed_{secrets.token_hex(4)}",
                            reservation_reference=f"failed_{secrets.token_hex(4)}",
                            status=VirtualAccountStatus.INACTIVE,
                        ))
                        db.commit()
                    except Exception:
                        db.rollback()
                except Exception as exc:
                    db.rollback()
                    logger.warning("Auto-generate Paystack account failed: %s", exc)
                    requires_kyc = True
                    messages.append(f"Paystack: {exc}")
        except Exception as paystack_err:
            db.rollback()
            logger.warning("Paystack virtual account check error: %s", paystack_err)

    # 2. Fetch/Create Monnify Reserved Account
    if is_gateway_active(db, "monnify", bool(settings.monnify_secret_key)):
        db_monnify = db.query(VirtualAccount).filter(
            VirtualAccount.user_id == user.id,
            VirtualAccount.provider.in_([VirtualAccountProvider.MONNIFY, "monnify", "MONNIFY"])
        ).all()

        if not db_monnify:
            # Since Monnify now strictly requires BVN or NIN, auto-generating here 
            # without KYC will always fail and exhaust database connections.
            # We skip the API call and just flag requires_kyc = True. The frontend 
            # will prompt the user and hit the POST endpoint with the raw BVN/NIN.
            requires_kyc = True
            messages.append("Please provide your BVN or NIN to generate your Monnify account.")
        else:
            for db_acc in db_monnify:
                all_accounts.append({
                    "bank_name": db_acc.bank_name,
                    "account_number": db_acc.account_number,
                    "account_name": db_acc.account_name,
                })

    # 3. Fetch/Create Billstack Reserved Accounts (9PSB & SAFEHAVEN)
    if is_gateway_active(db, "billstack", bool(getattr(settings, "billstack_enabled", False) or getattr(settings, "billstack_api_key", ""))):
        db_billstack = db.query(VirtualAccount).filter(
            VirtualAccount.user_id == user.id,
            VirtualAccount.provider.in_([VirtualAccountProvider.BILLSTACK, "billstack", "BILLSTACK"]),
            VirtualAccount.status.in_([VirtualAccountStatus.ACTIVE, "active", "ACTIVE"])
        ).all()

        existing_bank_codes = set()
        for acc in db_billstack:
            if acc.account_number:
                b_id = (acc.bank_code or "").upper()
                b_nm = (acc.bank_name or "").upper()
                if "9PSB" in b_id or "9PSB" in b_nm:
                    existing_bank_codes.add("9PSB")
                if "SAFEHAVEN" in b_id or "SAFEHAVEN" in b_nm or "SAFE HAVEN" in b_nm:
                    existing_bank_codes.add("SAFEHAVEN")
                if "PALMPAY" in b_id or "PALMPAY" in b_nm:
                    existing_bank_codes.add("PALMPAY")

        first = (user.full_name or "").strip().split(" ")[0] or "Mele"
        last = " ".join((user.full_name or "").strip().split(" ")[1:]) or first
        default_bvn = str(getattr(settings, "billstack_default_bvn", "") or "").strip()
        default_nin = str(getattr(settings, "billstack_default_nin", "") or "").strip()
        target_banks = ["9PSB", "SAFEHAVEN"]
        if default_bvn or default_nin:
            target_banks.append("PALMPAY")

        for target_bank in target_banks:
            if target_bank in existing_bank_codes:
                continue
            if target_bank == "PALMPAY" and (default_bvn or default_nin):
                try:
                    upgrade_billstack_kyc(email=user.email, bvn=(default_bvn or default_nin), nin=(default_nin or None))
                except Exception as kyc_exc:
                    logger.warning("Billstack auto-PALMPAY KYC upgrade note: %s", kyc_exc)
            try:
                bank_slug = target_bank.lower()
                id_type = ("bvn" if default_bvn else "nin") if target_bank == "PALMPAY" else None
                id_number = (default_bvn or default_nin) if target_bank == "PALMPAY" else None
                resp = generate_billstack_virtual_account(
                    email=user.email,
                    reference=f"{account_reference}_billstack_{bank_slug}_{secrets.token_hex(4)}",
                    phone=user.phone_number or "",
                    first_name=first,
                    last_name=last,
                    bank=target_bank,
                    id_type=id_type,
                    id_number=id_number,
                )
                if resp.get("status") is True:
                    data = resp.get("data", {})
                    accounts = data.get("account") or []
                    reservation_ref = data.get("reference") or secrets.token_hex(8)
                    for acc in accounts:
                        acc_num = str(acc.get("account_number") or "").strip()
                        if not acc_num:
                            continue
                        acc_bank_name = acc.get("bank_name") or target_bank
                        acc_bank_code = str(acc.get("bank_id") or target_bank).strip()
                        acc_bank_slug = acc_bank_name.lower().replace(" ", "_")
                        acc_name = acc.get("account_name") or f"{user.full_name or 'User'}"

                        existing_va = db.query(VirtualAccount).filter(
                            (VirtualAccount.account_number == acc_num) |
                            (
                                (VirtualAccount.user_id == user.id)
                                & (VirtualAccount.provider.in_([VirtualAccountProvider.BILLSTACK, "billstack", "BILLSTACK"]))
                                & (VirtualAccount.bank_code == acc_bank_code)
                            )
                        ).first()

                        if existing_va:
                            existing_va.user_id = user.id
                            existing_va.account_name = acc_name
                            existing_va.bank_name = acc_bank_name
                            existing_va.bank_code = acc_bank_code
                            existing_va.status = VirtualAccountStatus.ACTIVE
                        else:
                            unique_tok = secrets.token_hex(4)
                            unique_cust_ref = f"{account_reference}_billstack_{acc_bank_slug}_{unique_tok}"
                            unique_res_ref = f"{reservation_ref}_{acc_bank_slug}_{unique_tok}"
                            db_acc = VirtualAccount(
                                user_id=user.id,
                                provider=VirtualAccountProvider.BILLSTACK,
                                account_number=acc_num,
                                account_name=acc_name,
                                bank_name=acc_bank_name,
                                bank_code=acc_bank_code,
                                customer_reference=unique_cust_ref,
                                reservation_reference=unique_res_ref,
                                status=VirtualAccountStatus.ACTIVE,
                            )
                            db.add(db_acc)
                    db.commit()
                else:
                    logger.warning("Billstack %s account generation failed for user %s: %s", target_bank, user.id, resp)
            except Exception as exc:
                db.rollback()
                logger.warning("Auto-generate Billstack %s account failed for user %s: %s", target_bank, user.id, exc)
                messages.append(f"Billstack {target_bank}: {exc}")

        fresh_billstack = db.query(VirtualAccount).filter(
            VirtualAccount.user_id == user.id,
            VirtualAccount.provider.in_([VirtualAccountProvider.BILLSTACK, "billstack", "BILLSTACK"]),
            VirtualAccount.status.in_([VirtualAccountStatus.ACTIVE, "active", "ACTIVE"])
        ).all()

        for db_acc in fresh_billstack:
            if db_acc.account_number and not any(a["account_number"] == db_acc.account_number for a in all_accounts):
                all_accounts.append({
                    "bank_name": db_acc.bank_name,
                    "account_number": db_acc.account_number,
                    "account_name": db_acc.account_name,
                })

    # 4. Fetch/Create Aspfiy Reserved Account (Completely skipped for MELE DATA)
    is_mele = is_meledata_tenant(request)
    try:
        if not is_mele and is_gateway_active(db, "asfiy", getattr(settings, "aspfiy_enabled", False)):
            db_aspfiy = db.query(VirtualAccount).filter(
                VirtualAccount.user_id == user.id,
                VirtualAccount.provider == VirtualAccountProvider.ASPFIY,
            ).all()

            active_aspfiy = [
                acc for acc in db_aspfiy
                if acc.status == VirtualAccountStatus.ACTIVE and acc.account_number
            ]

            if active_aspfiy:
                for db_acc in active_aspfiy:
                    all_accounts.append({
                        "bank_name": db_acc.bank_name,
                        "account_number": db_acc.account_number,
                        "account_name": db_acc.account_name,
                    })
            elif db_aspfiy:
                # We already have an account record (pending or inactive/failed).
                # Do NOT hammer Aspfiy on GET requests to prevent runaway account generation loops!
                logger.info("Aspfiy account already recorded for user %s (status=%s); skipping auto-generation on GET.", user.id, db_aspfiy[0].status)
            else:
                try:
                    first = (user.full_name or "").strip().split(" ")[0] or "User"
                    last = " ".join((user.full_name or "").strip().split(" ")[1:]) or first
                    reference = f"{account_reference}_aspfiy_paga"
                
                    resp = AspfiyService.create_reserved_account(
                        email=user.email,
                        first_name=first,
                        last_name=last,
                        phone=user.phone_number or "08000000000",
                        reference=reference
                    )
                
                    acc_info = AspfiyService.parse_reserved_account_response(resp)
                    if acc_info:
                        db_acc = VirtualAccount(
                            user_id=user.id,
                            provider=VirtualAccountProvider.ASPFIY,
                            account_number=acc_info["account_number"],
                            account_name=acc_info["account_name"],
                            bank_name=acc_info["bank_name"],
                            bank_code="000",
                            customer_reference=reference,
                            reservation_reference=reference,
                            status=VirtualAccountStatus.ACTIVE,
                        )
                        db.add(db_acc)
                        db.commit()
                        all_accounts.append(acc_info)
                    else:
                        logger.warning("Aspfiy returned unparseable or empty account for user %s: %s", user.id, resp)
                        # Cache failure to prevent retry loop on subsequent GET requests
                        db.add(VirtualAccount(
                            user_id=user.id,
                            provider=VirtualAccountProvider.ASPFIY,
                            account_number="",
                            account_name="Failed",
                            bank_name="Paga",
                            bank_code="000",
                            customer_reference=reference,
                            reservation_reference=reference,
                            status=VirtualAccountStatus.INACTIVE,
                        ))
                        db.commit()
                        messages.append("Failed to reserve Aspfiy account: Invalid response format.")
                except Exception as exc:
                    db.rollback()
                    logger.warning("Auto-generate Aspfiy account failed: %s", exc)
                    messages.append(f"Aspfiy: {exc}")
                    # Cache failure to prevent retry loop on subsequent GET requests
                    try:
                        db.add(VirtualAccount(
                            user_id=user.id,
                            provider=VirtualAccountProvider.ASPFIY,
                            account_number="",
                            account_name="Failed",
                            bank_name="Paga",
                            bank_code="000",
                            customer_reference=f"{account_reference}_aspfiy_paga",
                            reservation_reference=f"{account_reference}_aspfiy_paga",
                            status=VirtualAccountStatus.INACTIVE,
                        ))
                        db.commit()
                    except Exception:
                        db.rollback()
    except Exception as outer_aspfiy_err:
        db.rollback()
        logger.warning("Aspfiy account lookup skipped due to error: %s", outer_aspfiy_err)

    # For MELE DATA, purge/hide any historical or active Aspfiy/Paga accounts from returned accounts
    if is_mele:
        all_accounts = [
            acc for acc in all_accounts
            if "paga" not in str(acc.get("bank_name", "")).lower()
            and "aspfiy" not in str(acc.get("bank_name", "")).lower()
        ]

    # Sort accounts: 1. PalmPay, 2. Moniepoint, 3. Safehaven, 4. Paystack, 5. 9PSB
    def sort_key(acc):
        bank_name = str(acc.get("bank_name", "")).lower()
        if "palmpay" in bank_name:
            return 1
        if "moniepoint" in bank_name or "monnify" in bank_name:
            return 2
        if "safehaven" in bank_name or "safe haven" in bank_name:
            return 3
        if "paystack" in bank_name or "titan" in bank_name:
            return 4
        if "9psb" in bank_name or "9 payment" in bank_name:
            return 5
        return 6
    all_accounts.sort(key=sort_key)

    # Format bank display names so all clients and older APKs display full official names
    for acc in all_accounts:
        acc["bank_name"] = format_bank_display_name(acc.get("bank_name", ""))

    return {
        "provider": "combined",
        "account_reference": account_reference,
        "accounts": all_accounts,
        "requires_kyc": requires_kyc,
        "requires_phone": requires_phone if not all_accounts else False,
        "message": " | ".join(messages) if messages else None,
    }


@router.post("/bank-transfer-accounts", response_model=BankTransferAccountsResponse)
@limiter.limit("5/minute")
def create_bank_transfer_accounts(request: Request, payload: CreateBankTransferAccountsRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    all_accounts = []
    requires_kyc = False
    requires_phone = False
    messages = []
    account_reference = _transfer_account_reference(user, request)

    # 1. Create/Update Paystack Dedicated Account if Enabled
    if is_gateway_active(db, "paystack", bool(settings.paystack_dedicated_enabled and settings.paystack_secret_key)):
        phone_input = _normalize_phone(payload.phone_number)
        if payload.phone_number is not None and (not phone_input or len(phone_input) < 10):
            raise HTTPException(status_code=400, detail="Enter a valid phone number")

        phone = phone_input or _normalize_phone(user.phone_number)
        paystack_phone = _to_paystack_phone(phone)
        if phone and not paystack_phone:
            raise HTTPException(status_code=400, detail="Enter a valid Nigerian phone number")

        canonical_phone = _canonical_phone(phone)
        if canonical_phone and canonical_phone != (user.phone_number or "").strip():
            existing = _find_user_by_phone(db, canonical_phone, exclude_user_id=user.id)
            if existing:
                raise HTTPException(status_code=400, detail="Phone number already registered")
            user.phone_number = canonical_phone
            db.commit()
            db.refresh(user)

        first = (user.full_name or "").strip().split(" ")[0] or "Mele"
        last = " ".join((user.full_name or "").strip().split(" ")[1:]) or first
        try:
            # Flush existing Paystack virtual accounts for this user in DB
            db.query(VirtualAccount).filter(
                VirtualAccount.user_id == user.id,
                VirtualAccount.provider == VirtualAccountProvider.PAYSTACK
            ).delete()
            db.commit()

            dedicated = get_or_create_dedicated_account(
                email=user.email,
                first_name=first,
                last_name=last,
                phone=paystack_phone,
            )
            paystack_accs = _parse_paystack_dedicated_account(dedicated)
            if paystack_accs:
                for acc in paystack_accs:
                    bank_slug = acc["bank_name"].lower().replace(" ", "_")
                    db_acc = VirtualAccount(
                        user_id=user.id,
                        provider=VirtualAccountProvider.PAYSTACK,
                        account_number=acc["account_number"],
                        account_name=acc["account_name"],
                        bank_name=acc["bank_name"],
                        bank_code="000",
                        customer_reference=f"{account_reference}_paystack_{bank_slug}",
                        reservation_reference=f"paystack_{user.id}_{bank_slug}_{secrets.token_hex(4)}",
                        status=VirtualAccountStatus.ACTIVE,
                    )
                    db.add(db_acc)
                db.commit()
                all_accounts.extend(paystack_accs)
        except PaystackError as exc:
            detail = str(exc)
            lower_detail = detail.lower()
            if (not phone) and ("phone" in lower_detail or "mobile" in lower_detail):
                requires_phone = True
            else:
                requires_kyc = True
            messages.append(f"Paystack: {detail}")
        except Exception as exc:
            db.rollback()
            logger.warning("Recreate Paystack account failed: %s", exc)
            requires_kyc = True
            messages.append(f"Paystack: {exc}")

    # 2. Clear Database Monnify Cache & Re-generate (Hard Refresh)
    import hashlib
    import re
    bvn = re.sub(r"\D", "", (payload.bvn or "").strip())
    nin = re.sub(r"\D", "", (payload.nin or "").strip())

    bvn_hash_val = None
    nin_hash_val = None

    if bvn:
        bvn_hash_val = hashlib.sha256(bvn.encode()).hexdigest()
        dup_bvn = db.query(User).filter(User.bvn_hash == bvn_hash_val, User.id != user.id).first()
        if dup_bvn:
            raise HTTPException(
                status_code=400,
                detail="This BVN is already linked to another account on our platform. Please use a unique BVN."
            )

    if nin:
        nin_hash_val = hashlib.sha256(nin.encode()).hexdigest()
        dup_nin = db.query(User).filter(User.nin_hash == nin_hash_val, User.id != user.id).first()
        if dup_nin:
            raise HTTPException(
                status_code=400,
                detail="This NIN is already linked to another account on our platform. Please use a unique NIN."
            )

    # Immediately persist the validated BVN / NIN hash to the user record
    if bvn_hash_val or nin_hash_val:
        db_user = db.query(User).filter(User.id == user.id).first()
        if db_user:
            if bvn_hash_val:
                db_user.bvn_hash = bvn_hash_val
                user.bvn_hash = bvn_hash_val
            if nin_hash_val:
                db_user.nin_hash = nin_hash_val
                user.nin_hash = nin_hash_val
            db.commit()
            db.refresh(db_user)

    # 2. Clear Database Monnify Cache & Re-generate (Hard Refresh) only if Monnify is active
    if is_gateway_active(db, "monnify", bool(settings.monnify_secret_key)):
        db.query(VirtualAccount).filter(
            VirtualAccount.user_id == user.id,
            VirtualAccount.provider == VirtualAccountProvider.MONNIFY
        ).delete()
        db.commit()

        try:
            try:
                resp = reserve_monnify_account(
                    account_reference=account_reference,
                    account_name=f"MMTECHGLOBE/{user.full_name}",
                    customer_email=user.email,
                    customer_name=user.full_name,
                    bvn=bvn or None,
                    nin=nin or None,
                    get_all_available_banks=True,
                )
            except ValueError as exc:
                if "already exists" in str(exc).lower() or "duplicate" in str(exc).lower() or "exists" in str(exc).lower():
                    # Account already exists, try to update KYC and fetch it
                    if bvn or nin:
                        update_monnify_kyc_info(
                            account_reference=account_reference,
                            bvn=bvn or None,
                            nin=nin or None,
                        )
                    resp = get_reserved_account_details(account_reference=account_reference)
                else:
                    raise
            accounts_data = _parse_reserved_accounts(resp)
            if accounts_data:
                # Uniqueness check: Prevent duplicate KYC mapping across users
                for acc in accounts_data:
                    dup = db.query(VirtualAccount).filter(
                        VirtualAccount.account_number == acc["account_number"],
                        VirtualAccount.user_id != user.id
                    ).first()
                    if dup:
                        raise HTTPException(
                            status_code=400,
                            detail="This KYC document (BVN/NIN) is already linked to another account on our platform. Please use a unique BVN/NIN."
                        )

                body = resp.get("responseBody") or resp.get("data") or resp.get("response") or {}
                reservation_ref = body.get("reservationReference") or secrets.token_hex(8)
                for acc in accounts_data:
                    bank_slug = acc["bank_name"].lower().replace(" ", "_")
                    db_acc = VirtualAccount(
                        user_id=user.id,
                        provider=VirtualAccountProvider.MONNIFY,
                        account_number=acc["account_number"],
                        account_name=acc["account_name"],
                        bank_name=acc["bank_name"],
                        bank_code=acc.get("bank_code", "000"),
                        customer_reference=f"{account_reference}_monnify_{bank_slug}",
                        reservation_reference=f"{reservation_ref}_{bank_slug}",
                        status=VirtualAccountStatus.ACTIVE,
                    )
                    db.add(db_acc)
                if bvn_hash_val or nin_hash_val:
                    db_user = db.query(User).filter(User.id == user.id).first()
                    if db_user:
                        if bvn_hash_val:
                            db_user.bvn_hash = bvn_hash_val
                        if nin_hash_val:
                            db_user.nin_hash = nin_hash_val
                db.commit()
                all_accounts.extend(accounts_data)
            else:
                requires_kyc = True
                messages.append("Failed to reserve Monnify account.")
        except HTTPException:
            raise
        except Exception as exc:
            db.rollback()
            requires_kyc = True
            messages.append(f"Monnify: {exc}")

    # 3. Recreate / Update Billstack Reserved Accounts (9PSB, SAFEHAVEN & PALMPAY)
    if is_gateway_active(db, "billstack", bool(getattr(settings, "billstack_enabled", False) or getattr(settings, "billstack_api_key", ""))):
        db_billstack = db.query(VirtualAccount).filter(
            VirtualAccount.user_id == user.id,
            VirtualAccount.provider.in_([VirtualAccountProvider.BILLSTACK, "billstack", "BILLSTACK"]),
            VirtualAccount.status.in_([VirtualAccountStatus.ACTIVE, "active", "ACTIVE"])
        ).all()

        existing_bank_codes = set()
        for acc in db_billstack:
            if acc.account_number:
                b_id = (acc.bank_code or "").upper()
                b_nm = (acc.bank_name or "").upper()
                if "9PSB" in b_id or "9PSB" in b_nm:
                    existing_bank_codes.add("9PSB")
                if "SAFEHAVEN" in b_id or "SAFEHAVEN" in b_nm or "SAFE HAVEN" in b_nm:
                    existing_bank_codes.add("SAFEHAVEN")
                if "PALMPAY" in b_id or "PALMPAY" in b_nm:
                    existing_bank_codes.add("PALMPAY")

        first = (user.full_name or "").strip().split(" ")[0] or "Mele"
        last = " ".join((user.full_name or "").strip().split(" ")[1:]) or first
        eff_bvn = bvn or str(getattr(settings, "billstack_default_bvn", "") or "").strip()
        eff_nin = nin or str(getattr(settings, "billstack_default_nin", "") or "").strip()
        target_banks = ["9PSB", "SAFEHAVEN"]
        if eff_bvn or eff_nin:
            target_banks.append("PALMPAY")

        for target_bank in target_banks:
            if target_bank in existing_bank_codes:
                continue
            # Bind KYC on Billstack right before generating PALMPAY (after 9PSB/SAFEHAVEN exist for this email)
            if target_bank == "PALMPAY" and (eff_bvn or eff_nin):
                try:
                    upgrade_billstack_kyc(email=user.email, bvn=(eff_bvn or eff_nin), nin=(eff_nin or None))
                except Exception as kyc_exc:
                    logger.warning("Billstack pre-PALMPAY KYC upgrade note: %s", kyc_exc)
            try:
                bank_slug = target_bank.lower()
                id_type = ("bvn" if eff_bvn else "nin") if target_bank == "PALMPAY" else None
                id_number = (eff_bvn or eff_nin) if target_bank == "PALMPAY" else None
                resp = generate_billstack_virtual_account(
                    email=user.email,
                    reference=f"{account_reference}_billstack_{bank_slug}_{secrets.token_hex(4)}",
                    phone=user.phone_number or "",
                    first_name=first,
                    last_name=last,
                    bank=target_bank,
                    id_type=id_type,
                    id_number=id_number,
                )
                if resp.get("status") is True:
                    data = resp.get("data", {})
                    accounts = data.get("account") or []
                    reservation_ref = data.get("reference") or secrets.token_hex(8)
                    for acc in accounts:
                        acc_num = str(acc.get("account_number") or "").strip()
                        if not acc_num:
                            continue
                        acc_bank_name = acc.get("bank_name") or target_bank
                        acc_bank_code = str(acc.get("bank_id") or target_bank).strip()
                        acc_bank_slug = acc_bank_name.lower().replace(" ", "_")
                        acc_name = acc.get("account_name") or f"{user.full_name or 'User'}"

                        existing_va = db.query(VirtualAccount).filter(
                            (VirtualAccount.account_number == acc_num) |
                            (
                                (VirtualAccount.user_id == user.id)
                                & (VirtualAccount.provider.in_([VirtualAccountProvider.BILLSTACK, "billstack", "BILLSTACK"]))
                                & (VirtualAccount.bank_code == acc_bank_code)
                            )
                        ).first()

                        if existing_va:
                            existing_va.user_id = user.id
                            existing_va.account_name = acc_name
                            existing_va.bank_name = acc_bank_name
                            existing_va.bank_code = acc_bank_code
                            existing_va.status = VirtualAccountStatus.ACTIVE
                        else:
                            unique_tok = secrets.token_hex(4)
                            unique_cust_ref = f"{account_reference}_billstack_{acc_bank_slug}_{unique_tok}"
                            unique_res_ref = f"{reservation_ref}_{acc_bank_slug}_{unique_tok}"
                            db_acc = VirtualAccount(
                                user_id=user.id,
                                provider=VirtualAccountProvider.BILLSTACK,
                                account_number=acc_num,
                                account_name=acc_name,
                                bank_name=acc_bank_name,
                                bank_code=acc_bank_code,
                                customer_reference=unique_cust_ref,
                                reservation_reference=unique_res_ref,
                                status=VirtualAccountStatus.ACTIVE,
                            )
                            db.add(db_acc)
                    db.commit()
                else:
                    err_msg = resp.get("message") or "Unknown error"
                    logger.warning("Billstack %s account generation failed: %s", target_bank, resp)
                    messages.append(f"Billstack {target_bank}: {err_msg}")
                    if target_bank == "PALMPAY":
                        err_lower = err_msg.lower()
                        if any(w in err_lower for w in ["already", "exist", "duplicate", "registered", "linked"]):
                            raise HTTPException(
                                status_code=400,
                                detail=f"This {id_type.upper()} is already registered or linked to an existing PalmPay account."
                            )
            except HTTPException:
                raise
            except Exception as exc:
                db.rollback()
                logger.warning("Recreate Billstack %s account failed: %s", target_bank, exc)
                messages.append(f"Billstack {target_bank}: {exc}")
                if target_bank == "PALMPAY":
                    exc_str = str(exc).lower()
                    if any(w in exc_str for w in ["already", "exist", "duplicate", "registered", "linked"]):
                        raise HTTPException(
                            status_code=400,
                            detail=f"This {('NIN' if nin else 'BVN')} is already registered or linked to an existing PalmPay account."
                        )

        fresh_billstack = db.query(VirtualAccount).filter(
            VirtualAccount.user_id == user.id,
            VirtualAccount.provider.in_([VirtualAccountProvider.BILLSTACK, "billstack", "BILLSTACK"]),
            VirtualAccount.status.in_([VirtualAccountStatus.ACTIVE, "active", "ACTIVE"])
        ).all()

        for db_acc in fresh_billstack:
            if db_acc.account_number and not any(a["account_number"] == db_acc.account_number for a in all_accounts):
                all_accounts.append({
                    "bank_name": db_acc.bank_name,
                    "account_number": db_acc.account_number,
                    "account_name": db_acc.account_name,
                })

        # Upgrade KYC if BVN is provided
        if bvn:
            try:
                upgrade_billstack_kyc(email=user.email, bvn=bvn)
            except Exception as kyc_exc:
                logger.warning("Billstack KYC upgrade failed: %s", kyc_exc)
                messages.append(f"Billstack KYC: {kyc_exc}")

    if not all_accounts and messages:
        raise HTTPException(status_code=502, detail=" | ".join(messages))

    # 4. Fetch/Create Aspfiy Reserved Account (Completely skipped for MELE DATA)
    is_mele = is_meledata_tenant(request)
    if not is_mele and is_gateway_active(db, "asfiy", getattr(settings, "aspfiy_enabled", False)):
        db_aspfiy = db.query(VirtualAccount).filter(
            VirtualAccount.user_id == user.id,
            VirtualAccount.provider.in_([VirtualAccountProvider.ASPFIY, "aspfiy", "ASPFIY", "aspify", "ASPIFY"]),
        ).all()

        active_aspfiy = [
            acc for acc in db_aspfiy
            if acc.status == VirtualAccountStatus.ACTIVE and acc.account_number
        ]

        if active_aspfiy:
            for db_acc in active_aspfiy:
                all_accounts.append({
                    "bank_name": db_acc.bank_name,
                    "account_number": db_acc.account_number,
                    "account_name": db_acc.account_name,
                })
        else:
            # User explicitly requested account generation/retry via POST: clear previous inactive records
            for old_acc in db_aspfiy:
                if old_acc.status == VirtualAccountStatus.INACTIVE:
                    db.delete(old_acc)
            db.commit()

            try:
                first = (user.full_name or "").strip().split(" ")[0] or "User"
                last = " ".join((user.full_name or "").strip().split(" ")[1:]) or first
                reference = f"{account_reference}_aspfiy_paga"

                resp = AspfiyService.create_reserved_account(
                    email=user.email,
                    first_name=first,
                    last_name=last,
                    phone=user.phone_number or "08000000000",
                    reference=reference
                )

                acc_info = AspfiyService.parse_reserved_account_response(resp)
                if acc_info:
                    db_acc = VirtualAccount(
                        user_id=user.id,
                        provider=VirtualAccountProvider.ASPFIY,
                        account_number=acc_info["account_number"],
                        account_name=acc_info["account_name"],
                        bank_name=acc_info["bank_name"],
                        bank_code="000",
                        customer_reference=reference,
                        reservation_reference=reference,
                        status=VirtualAccountStatus.ACTIVE,
                    )
                    db.add(db_acc)
                    db.commit()
                    all_accounts.append(acc_info)
                else:
                    logger.warning("Aspfiy POST returned unparseable or empty account for %s: %s", user.id, resp)
                    db.add(VirtualAccount(
                        user_id=user.id,
                        provider=VirtualAccountProvider.ASPFIY,
                        account_number="",
                        account_name="Failed",
                        bank_name="Paga",
                        bank_code="000",
                        customer_reference=reference,
                        reservation_reference=reference,
                        status=VirtualAccountStatus.INACTIVE,
                    ))
                    db.commit()
                    messages.append("Failed to reserve Aspfiy account: Invalid response format.")
            except Exception as exc:
                db.rollback()
                logger.warning("Auto-generate Aspfiy account failed: %s", exc)
                messages.append(f"Aspfiy: {exc}")
                try:
                    db.add(VirtualAccount(
                        user_id=user.id,
                        provider=VirtualAccountProvider.ASPFIY,
                        account_number="",
                        account_name="Failed",
                        bank_name="Paga",
                        bank_code="000",
                        customer_reference=f"{account_reference}_aspfiy_paga",
                        reservation_reference=f"{account_reference}_aspfiy_paga",
                        status=VirtualAccountStatus.INACTIVE,
                    ))
                    db.commit()
                except Exception:
                    db.rollback()

    # For MELE DATA, purge/hide any historical or active Aspfiy/Paga accounts from returned accounts
    if is_mele:
        all_accounts = [
            acc for acc in all_accounts
            if "paga" not in str(acc.get("bank_name", "")).lower()
            and "aspfiy" not in str(acc.get("bank_name", "")).lower()
        ]

    # Sort accounts: 1. PalmPay, 2. Moniepoint, 3. Safehaven, 4. Paystack, 5. 9PSB
    def sort_key(acc):
        bank_name = str(acc.get("bank_name", "")).lower()
        if "palmpay" in bank_name:
            return 1
        if "moniepoint" in bank_name or "monnify" in bank_name:
            return 2
        if "safehaven" in bank_name or "safe haven" in bank_name:
            return 3
        if "paystack" in bank_name or "titan" in bank_name:
            return 4
        if "9psb" in bank_name or "9 payment" in bank_name:
            return 5
        return 6
    all_accounts.sort(key=sort_key)

    # If user explicitly requested KYC account generation with BVN or NIN:
    if bvn or nin:
        has_kyc_account = any(
            "palmpay" in str(a.get("bank_name", "")).lower() or "moniepoint" in str(a.get("bank_name", "")).lower()
            for a in all_accounts
        )
        if not has_kyc_account:
            kyc_errs = [m for m in messages if any(k in m for k in ["Monnify", "PALMPAY", "Billstack", "KYC"])]
            err_text = " | ".join(kyc_errs) if kyc_errs else "Failed to verify KYC or create account."
            err_lower = err_text.lower()
            doc_name = "NIN" if nin else "BVN"
            if any(w in err_lower for w in ["already", "exist", "duplicate", "registered", "linked"]):
                raise HTTPException(
                    status_code=400,
                    detail=f"This {doc_name} is already registered or linked to an existing account. Please enter a different {doc_name}."
                )
            if "licensenumber verification failed" in err_lower:
                if nin and not bvn:
                    raise HTTPException(
                        status_code=400,
                        detail="PalmPay KYC verification failed for NIN: Billstack's PalmPay channel requires a valid 11-digit BVN (not NIN) matching your profile name. Please select BVN and enter your 11-digit BVN."
                    )
                raise HTTPException(
                    status_code=400,
                    detail="PalmPay BVN verification failed (Billstack: LicenseNumber verification failed). Please ensure your 11-digit BVN is valid and matches your profile name, or verify that PalmPay KYC/LicenseNumber is active on your Billstack merchant account."
                )
            raise HTTPException(
                status_code=400,
                detail=f"Unable to generate PalmPay/KYC account with this {doc_name}: {err_text}"
            )

    # Format bank display names so all clients and older APKs display full official names
    for acc in all_accounts:
        acc["bank_name"] = format_bank_display_name(acc.get("bank_name", ""))

    return {
        "provider": "combined",
        "account_reference": account_reference,
        "accounts": all_accounts,
        "requires_kyc": requires_kyc,
        "requires_phone": requires_phone if not all_accounts else False,
        "message": " | ".join(messages) if messages else None,
    }


@router.delete("/bank-transfer-accounts")
def delete_bank_transfer_accounts(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    db.query(VirtualAccount).filter(
        VirtualAccount.user_id == user.id,
        VirtualAccount.provider.in_([VirtualAccountProvider.MONNIFY, VirtualAccountProvider.BILLSTACK, "monnify", "MONNIFY", "billstack", "BILLSTACK"])
    ).delete(synchronize_session=False)
    db.commit()
    return {"status": "success", "message": "Virtual accounts cache successfully deleted."}


@router.get("/temp-reset")
def temp_reset_virtual_accounts(email: str, db: Session = Depends(get_db), admin: User = Depends(require_admin)):
    user = db.query(User).filter(User.email == email.strip().lower()).first()
    if not user:
        return {"status": "error", "message": "User not found"}
    deleted = db.query(VirtualAccount).filter(
        VirtualAccount.user_id == user.id,
        VirtualAccount.provider.in_([VirtualAccountProvider.MONNIFY, VirtualAccountProvider.BILLSTACK, "monnify", "MONNIFY", "billstack", "BILLSTACK"])
    ).delete(synchronize_session=False)
    db.commit()
    return {"status": "success", "message": f"Successfully deleted {deleted} cached accounts for {email}."}



@router.post("/monnify/reserved-account", response_model=BankTransferAccountsResponse)
@limiter.limit("5/minute")
def create_monnify_reserved_account(request: Request, payload: CreateBankTransferAccountsRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return create_bank_transfer_accounts(request, payload, user, db)


@router.post("/fund")
@limiter.limit("5/minute")
def fund_wallet(request: Request, payload: FundWalletRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.amount < 100:
        raise HTTPException(status_code=400, detail="Minimum amount is 100")

    reference = f"FUND_{secrets.token_hex(8)}"
    transaction = Transaction(
        user_id=user.id,
        reference=reference,
        amount=payload.amount,
        status=TransactionStatus.PENDING,
        tx_type=TransactionType.WALLET_FUND,
    )
    db.add(transaction)
    db.commit()

    callback_url = payload.callback_url or request.headers.get("origin") or str(request.base_url)
    channels = [
        ("bank" if c.lower() == "opay" else c)
        for c in (payload.channels or [])
        if c and c.strip()
    ] or None
    try:
        paystack_response = create_paystack_checkout(
            email=user.email,
            amount_kobo=int(payload.amount * 100),
            reference=reference,
            callback_url=callback_url,
            channels=channels,
        )
        return paystack_response
    except Exception as exc:
        transaction.status = TransactionStatus.FAILED
        db.commit()
        raise HTTPException(status_code=502, detail=f"Payment initialization failed: {exc}")


@router.post("/monnify/init")
@limiter.limit("5/minute")
def monnify_init(request: Request, payload: FundWalletRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.amount < 100:
        raise HTTPException(status_code=400, detail="Minimum amount is 100")

    reference = f"FUND_{secrets.token_hex(8)}"
    transaction = Transaction(
        user_id=user.id,
        reference=reference,
        amount=payload.amount,
        status=TransactionStatus.PENDING,
        tx_type=TransactionType.WALLET_FUND,
    )
    db.add(transaction)
    db.commit()

    callback_url = payload.callback_url or request.headers.get("origin") or str(request.base_url)
    try:
        resp = init_monnify_transaction(
            email=user.email,
            name=user.full_name,
            amount=float(payload.amount),
            reference=reference,
            callback_url=callback_url,
        )
        return resp
    except Exception as exc:
        transaction.status = TransactionStatus.FAILED
        db.commit()
        raise HTTPException(status_code=502, detail=f"Payment initialization failed: {exc}")







@router.get("/paystack/verify")
def paystack_verify(reference: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    transaction = (
        db.query(Transaction)
        .filter(Transaction.reference == reference, Transaction.user_id == user.id)
        .with_for_update()
        .first()
    )
    if not transaction:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if transaction.status == TransactionStatus.SUCCESS:
        _maybe_reward_first_deposit(
            db,
            user=user,
            reference=reference,
            amount=Decimal(transaction.amount),
            status=TransactionStatus.SUCCESS,
        )
        return {"status": "success"}

    try:
        response = verify_paystack_transaction(reference)
        data = response.get("data", {})
        ps_status = str(data.get("status") or "").strip().lower()
        if ps_status == "success":
            wallet = get_or_create_wallet(db, transaction.user_id)
            credit_wallet(db, wallet, Decimal(transaction.amount), reference, "Wallet funding via Paystack")
            transaction.status = TransactionStatus.SUCCESS
            transaction.external_reference = data.get("id")
            db.commit()
            _maybe_reward_first_deposit(
                db,
                user=user,
                reference=reference,
                amount=Decimal(transaction.amount),
                status=TransactionStatus.SUCCESS,
            )
            return {"status": "success"}
        if ps_status in ("failed", "abandoned", "reversed"):
            transaction.status = TransactionStatus.FAILED
            transaction.failure_reason = f"Checkout {ps_status}"
            db.commit()
            return {"status": "failed"}
    except Exception:
        pass
    from datetime import datetime, timedelta, timezone
    if transaction.created_at:
        created = transaction.created_at if transaction.created_at.tzinfo else transaction.created_at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - created > timedelta(minutes=30):
            transaction.status = TransactionStatus.FAILED
            transaction.failure_reason = "Checkout expired / not completed"
            db.commit()
            return {"status": "failed"}
    return {"status": "pending"}


@router.post("/fund/cancel")
def cancel_wallet_fund(reference: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Verify with Paystack before marking a cancelled checkout as failed (never fail a paid deposit)."""
    tx = (
        db.query(Transaction)
        .filter(
            Transaction.reference == reference.strip(),
            Transaction.user_id == user.id,
            Transaction.tx_type == TransactionType.WALLET_FUND,
        )
        .with_for_update()
        .first()
    )
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found")
    if tx.status == TransactionStatus.PENDING:
        from app.services.paystack import PaystackError
        try:
            resp = verify_paystack_transaction(tx.reference)
            data = resp.get("data") or {}
            ps_status = str(data.get("status") or "").strip().lower()
            if ps_status == "success":
                wallet = get_or_create_wallet(db, tx.user_id, commit=False)
                credit_wallet(db, wallet, Decimal(tx.amount), tx.reference, "Wallet funding via Paystack", commit=False)
                tx.status = TransactionStatus.SUCCESS
                ext_id = str(data.get("id") or "").strip()
                if ext_id:
                    tx.external_reference = ext_id
                db.commit()
                _maybe_reward_first_deposit(
                    db,
                    user=user,
                    reference=tx.reference,
                    amount=Decimal(tx.amount),
                    status=TransactionStatus.SUCCESS,
                )
                return {"status": "success"}
        except PaystackError:
            pass
        except Exception:
            # Network/timeout error reaching Paystack: keep PENDING so reconciler verifies safely
            db.rollback()
            return {"status": "pending"}

        tx.status = TransactionStatus.FAILED
        tx.failure_reason = "Cancelled by user before completion"
        db.commit()
    return {"status": tx.status.value if hasattr(tx.status, "value") else str(tx.status)}

# --- Backward Compatibility for Webhooks ---
# Webhooks were moved to webhooks.py, but providers may still have the old /wallet/... URLs configured.
from app.api.v1.endpoints.webhooks import paystack_webhook, monnify_webhook, billstack_webhook, smeplug_webhook
try:
    from app.api.v1.endpoints.webhooks import aspfiy_webhook
except ImportError:
    try:
        from app.api.v1.endpoints.webhooks import aspify_webhook as aspfiy_webhook
    except ImportError:
        aspfiy_webhook = None

router.post("/paystack/webhook", include_in_schema=False)(paystack_webhook)
router.post("/monnify/webhook", include_in_schema=False)(monnify_webhook)
router.post("/billstack/webhook", include_in_schema=False)(billstack_webhook)
router.post("/smeplug/webhook", include_in_schema=False)(smeplug_webhook)
router.post("/smeplug", include_in_schema=False)(smeplug_webhook)
router.post("/monnify", include_in_schema=False)(monnify_webhook)
router.post("/billstack", include_in_schema=False)(billstack_webhook)
if aspfiy_webhook:
    router.post("/aspfiy", include_in_schema=False)(aspfiy_webhook)
    router.post("/aspfiy/", include_in_schema=False)(aspfiy_webhook)
    router.post("/aspify", include_in_schema=False)(aspfiy_webhook)
    router.post("/aspify/", include_in_schema=False)(aspfiy_webhook)
    router.post("/asfiy", include_in_schema=False)(aspfiy_webhook)
    router.post("/asfiy/", include_in_schema=False)(aspfiy_webhook)

@router.post("/transfer/verify", response_model=TransferVerifyResponse)
@limiter.limit("10/minute")
def verify_transfer(request: Request, payload: TransferVerifyRequest, db: Session = Depends(get_db)):
    recipient = verify_transfer_recipient(db, payload.identifier)
    if not recipient:
        raise HTTPException(status_code=404, detail="Recipient not found. Check the username, email, or phone number.")
    
    # Mask identifier for privacy
    def mask(text: str) -> str:
        if "@" in text:
            name, ext = text.split("@", 1)
            return f"{name[:2]}***@{ext}"
        if len(text) > 4:
            return f"{text[:2]}***{text[-2:]}"
        return text

    return TransferVerifyResponse(
        full_name=recipient.full_name
    )

@router.post("/transfer")
@limiter.limit("5/minute")
def execute_transfer(request: Request, payload: TransferRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than zero.")
        
    recipient = verify_transfer_recipient(db, payload.identifier)
    if not recipient:
        raise HTTPException(status_code=404, detail="Recipient not found.")
        
    if recipient.id == user.id:
        raise HTTPException(status_code=400, detail="You cannot transfer to yourself.")
        
    success = execute_wallet_transfer(db, sender=user, recipient=recipient, amount=payload.amount)
    if not success:
        raise HTTPException(status_code=400, detail="Insufficient wallet balance.")
        
    return {"status": "success", "message": f"Successfully transferred NGN{payload.amount:,.2f} to {recipient.full_name}"}


@router.post("/link-kyc", response_model=LinkKycResponse)
@limiter.limit("5/minute")
def link_kyc(
    request: Request,
    payload: LinkKycRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    import hashlib
    import re
    bvn = re.sub(r"\D", "", (payload.bvn or "").strip())
    nin = re.sub(r"\D", "", (payload.nin or "").strip())

    if not bvn and not nin:
        raise HTTPException(status_code=400, detail="Please provide an 11-digit BVN or NIN.")

    db_user = db.query(User).filter(User.id == user.id).first()
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found.")

    if bvn:
        if len(bvn) != 11:
            raise HTTPException(status_code=400, detail="BVN must be exactly 11 digits.")
        bvn_hash_val = hashlib.sha256(bvn.encode()).hexdigest()
        dup_bvn = db.query(User).filter(User.bvn_hash == bvn_hash_val, User.id != user.id).first()
        if dup_bvn:
            raise HTTPException(
                status_code=400,
                detail="This BVN is already linked to another account on our platform."
            )
        db_user.bvn_hash = bvn_hash_val
        user.bvn_hash = bvn_hash_val

    if nin:
        if len(nin) != 11:
            raise HTTPException(status_code=400, detail="NIN must be exactly 11 digits.")
        nin_hash_val = hashlib.sha256(nin.encode()).hexdigest()
        dup_nin = db.query(User).filter(User.nin_hash == nin_hash_val, User.id != user.id).first()
        if dup_nin:
            raise HTTPException(
                status_code=400,
                detail="This NIN is already linked to another account on our platform."
            )
        db_user.nin_hash = nin_hash_val
        user.nin_hash = nin_hash_val

    db.commit()
    db.refresh(db_user)

    return LinkKycResponse(
        status=True,
        message="Identity verified and linked successfully.",
        kyc_verified=True,
        has_bvn=bool(db_user.bvn_hash),
        has_nin=bool(db_user.nin_hash),
    )


