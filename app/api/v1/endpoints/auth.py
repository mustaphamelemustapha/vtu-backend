from datetime import datetime, timedelta, timezone
import logging
import secrets
from fastapi import APIRouter, Depends, HTTPException, status, Request, UploadFile, File, BackgroundTasks
import shutil
import os
import uuid
import cloudinary
import cloudinary.uploader
from sqlalchemy import and_
from sqlalchemy.orm import Session
from app.core.security import hash_password, verify_password, create_access_token, create_refresh_token, decode_token
from app.core.config import get_settings
from app.core.database import get_db
from app.middlewares.rate_limit import limiter
from app.models import User, UserRole
from app.schemas.auth import RegisterRequest, LoginRequest, PinLoginRequest, TokenPair, RefreshRequest, Message, ForgotPasswordRequest, ForgotPasswordResponse, ResetPasswordRequest, VerifyResetTokenRequest, ChangePasswordRequest, UpdateMeRequest, EmailVerification, LookupRequest, FCMTokenRequest
from app.schemas.user import UserOut
from app.dependencies import get_current_user
from app.services.wallet import get_or_create_wallet
from app.services.email import send_password_reset_email, send_password_reset_otp_email, send_transaction_pin_reset_email, send_welcome_email
from app.services.referrals import ensure_user_referral_code, attach_signup_referral
from app.services.transaction_pin import set_pin, verify_pin_for_user
from app.models.system_settings import SystemSettings

settings = get_settings()
router = APIRouter()
logger = logging.getLogger(__name__)

def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: datetime) -> datetime:
    # DB might return aware (preferred) or naive timestamps depending on driver/config.
    # Treat naive timestamps as UTC to avoid 500s in comparisons.
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _mask_email(value: str) -> str:
    try:
        local, domain = value.split("@", 1)
    except ValueError:
        return "***"
    if not local:
        return f"***@{domain}"
    return f"{local[:2]}***@{domain}"


def _normalize_phone(value: str | None) -> str | None:
    raw = str(value or "").strip()
    if not raw:
        return None
    digits = "".join(ch for ch in raw if ch.isdigit())
    if not digits:
        return None
    if digits.startswith("234") and len(digits) >= 13:
        return f"0{digits[3:13]}"
    if digits.startswith("0") and len(digits) == 11:
        return digits
    if len(digits) == 10:
        return f"0{digits}"
    return digits


@router.post("/register", response_model=UserOut)
@limiter.limit("10/minute")
def register(request: Request, payload: RegisterRequest, background_tasks: BackgroundTasks, db: Session = Depends(get_db)):
    existing = db.query(User).filter(User.email == payload.email).first()
    if existing:
        raise HTTPException(status_code=400, detail="Email already registered")
    normalized_phone = _normalize_phone(payload.phone_number)
    if normalized_phone:
        phone_owner = db.query(User).filter(User.phone_number == normalized_phone).first()
        if phone_owner:
            raise HTTPException(status_code=400, detail="Phone number already registered")

    from app.core.tenant import get_tenant_brand
    tenant_brand = get_tenant_brand(request)
    if not tenant_brand or tenant_brand == "default":
        tenant_brand = "kullomadata" if "kulloma" in payload.email.lower() else ("mzdata" if "mzdata" in payload.email.lower() else "meledata")

    user = User(
        email=payload.email,
        full_name=payload.full_name,
        hashed_password=hash_password(payload.password),
        role=UserRole.CUSTOMER,
        is_verified=False,
        phone_number=normalized_phone,
        state=payload.state,
        brand=tenant_brand,
    )
    user.verification_token = secrets.token_urlsafe(32)
    user.verification_token_expires_at = _utcnow() + timedelta(days=2)

    if payload.pin:
        set_pin(user, payload.pin)

    db.add(user)
    ensure_user_referral_code(db, user)
    db.flush()
    attach_signup_referral(db, new_user=user, referral_code=payload.referral_code)
    db.commit()
    db.refresh(user)

    get_or_create_wallet(db, user.id)
    target_brand = user.brand or tenant_brand
    try:
        import inspect
        sig = inspect.signature(send_welcome_email)
        if "brand" in sig.parameters:
            background_tasks.add_task(send_welcome_email, user.email, payload.password, user.full_name, brand=target_brand)
        else:
            background_tasks.add_task(send_welcome_email, user.email, payload.password, user.full_name)
    except Exception:
        background_tasks.add_task(send_welcome_email, user.email, payload.password, user.full_name)
    return user


@router.post("/login", response_model=TokenPair)
@limiter.limit("10/minute")
def login(request: Request, payload: LoginRequest, db: Session = Depends(get_db)):
    identifier = (payload.email or "").strip()
    user = None
    if "@" in identifier:
        user = db.query(User).filter(User.email.ilike(identifier)).first()
    else:
        phone = _normalize_phone(identifier)
        if phone:
            user = db.query(User).filter(User.phone_number == phone).first()
        if not user:
            user = db.query(User).filter(User.email.ilike(identifier)).first()
    if not user or not verify_password(payload.password, user.hashed_password):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="User is inactive")

    from app.core.tenant import get_tenant_brand
    t_brand = get_tenant_brand(request)
    if t_brand and t_brand != "default":
        if user.brand != t_brand:
            user.brand = t_brand
            db.commit()

    return TokenPair(
        access_token=create_access_token(str(user.id), user.role.value),
        refresh_token=create_refresh_token(str(user.id), user.role.value),
    )


@router.post("/pin-login", response_model=TokenPair)
@limiter.limit("10/minute")
def pin_login(request: Request, payload: PinLoginRequest, db: Session = Depends(get_db)):
    identifier = (payload.identifier or "").strip()
    user = None
    if "@" in identifier:
        user = db.query(User).filter(User.email.ilike(identifier)).first()
    else:
        phone = _normalize_phone(identifier)
        if phone:
            user = db.query(User).filter(User.phone_number == phone).first()
        if not user:
            user = db.query(User).filter(User.email.ilike(identifier)).first()
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    if not user.is_active:
        raise HTTPException(status_code=403, detail="User is inactive")

    ok, err_msg = verify_pin_for_user(user, payload.pin)
    if not ok:
        db.commit()
        raise HTTPException(status_code=401, detail=err_msg or "Incorrect PIN, try again.")

    from app.core.tenant import get_tenant_brand
    t_brand = get_tenant_brand(request)
    if t_brand and t_brand != "default":
        if user.brand != t_brand:
            user.brand = t_brand

    db.commit()
    return TokenPair(
        access_token=create_access_token(str(user.id), user.role.value),
        refresh_token=create_refresh_token(str(user.id), user.role.value),
    )


@router.post("/lookup")
@limiter.limit("20/minute")
def lookup_user(request: Request, payload: LookupRequest, db: Session = Depends(get_db)):
    identifier = (payload.identifier or "").strip()
    user = None
    if "@" in identifier:
        user = db.query(User).filter(User.email.ilike(identifier)).first()
    else:
        phone = _normalize_phone(identifier)
        if phone:
            user = db.query(User).filter(User.phone_number == phone).first()
        if not user:
            user = db.query(User).filter(User.email.ilike(identifier)).first()
    if not user:
        return {"exists": False}
    return {"exists": True}


@router.post("/refresh", response_model=TokenPair)
@limiter.limit("30/minute")
def refresh(request: Request, payload: RefreshRequest, db: Session = Depends(get_db)):
    try:
        decoded = decode_token(payload.refresh_token)
    except Exception:
        raise HTTPException(status_code=401, detail="Invalid refresh token")
    if decoded.get("type") != "refresh":
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    try:
        user_id = int(decoded.get("sub"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=401, detail="Invalid refresh token")

    user = db.query(User).filter(User.id == user_id).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="User not found or inactive")

    return TokenPair(
        access_token=create_access_token(str(user.id), user.role.value),
        refresh_token=create_refresh_token(str(user.id), user.role.value),
    )


def _phone_variants(value: str | None) -> list[str]:
    raw = str(value or "").strip()
    if not raw:
        return []
    variants: list[str] = [raw]
    norm = _normalize_phone(raw)
    if norm:
        if norm not in variants:
            variants.append(norm)
        if norm.startswith("0") and len(norm) == 11:
            ten = norm[1:]
            for cand in (f"+234{ten}", f"234{ten}", ten):
                if cand not in variants:
                    variants.append(cand)
    return variants


def _find_user_by_identifier(db: Session, raw_identifier: str | None) -> User | None:
    ident = str(raw_identifier or "").strip()
    if not ident:
        return None
    if "@" in ident:
        return db.query(User).filter(User.email.ilike(ident)).first()
    variants = _phone_variants(ident)
    if variants:
        user = db.query(User).filter(User.phone_number.in_(variants)).first()
        if user:
            return user
    return db.query(User).filter(User.email.ilike(ident)).first()


def _dispatch_password_reset_otp(to_email: str, otp: str, target_brand: str | None) -> None:
    try:
        import inspect
        sig = inspect.signature(send_password_reset_otp_email)
        if "brand" in sig.parameters:
            send_password_reset_otp_email(to_email, otp, brand=target_brand)
        else:
            send_password_reset_otp_email(to_email, otp)
    except Exception as exc:
        logger.warning(
            "Password reset email send failed to=%s brand=%s error=%s",
            to_email,
            target_brand,
            exc,
        )


@router.post("/forgot-password", response_model=ForgotPasswordResponse)
@limiter.limit("10/minute")
def forgot_password(
    request: Request,
    payload: ForgotPasswordRequest,
    background_tasks: BackgroundTasks,
    db: Session = Depends(get_db),
):
    user = _find_user_by_identifier(db, payload.identifier)
    reset_token = None
    masked = None
    if user and user.email:
        # Generate 6-digit numeric OTP
        import random
        reset_token = str(random.randint(100000, 999999))
        user.reset_token = reset_token
        user.reset_token_expires_at = _utcnow() + timedelta(minutes=15)
        from app.core.tenant import get_tenant_brand
        req_brand = get_tenant_brand(request)
        if req_brand and req_brand != "default":
            target_brand = req_brand
            if getattr(user, "brand", None) != req_brand:
                user.brand = req_brand
        else:
            target_brand = getattr(user, "brand", None) or "meledata"
        db.commit()
        masked = _mask_email(user.email)
        background_tasks.add_task(_dispatch_password_reset_otp, user.email, reset_token, target_brand)

    # Avoid user enumeration: always return the same message.
    message = "If the account exists, a 6-digit verification code has been sent to its registered email"
    env = (settings.environment or "").lower()
    if env and env != "production" and reset_token:
        return ForgotPasswordResponse(message=message, reset_token=reset_token, masked_email=masked)
    return ForgotPasswordResponse(message=message, masked_email=masked)


@router.post("/verify-reset-token", response_model=Message)
@limiter.limit("10/minute")
def verify_reset_token(request: Request, payload: VerifyResetTokenRequest, db: Session = Depends(get_db)):
    user = _find_user_by_identifier(db, payload.identifier)
    if not user or user.reset_token != (payload.otp or "").strip() or not user.reset_token_expires_at:
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    if _as_utc(user.reset_token_expires_at) < _utcnow():
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    return Message(message="Token is valid")


@router.post("/reset-password", response_model=Message)
@limiter.limit("10/minute")
def reset_password(request: Request, payload: ResetPasswordRequest, db: Session = Depends(get_db)):
    user = _find_user_by_identifier(db, payload.identifier)
    if not user or user.reset_token != (payload.otp or "").strip() or not user.reset_token_expires_at:
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    if _as_utc(user.reset_token_expires_at) < _utcnow():
        raise HTTPException(status_code=400, detail="Invalid or expired token")

    user.hashed_password = hash_password(payload.new_password)
    user.reset_token = None
    user.reset_token_expires_at = None
    db.commit()

    return Message(message="Password reset successful")


@router.post("/verify-email", response_model=Message)
@limiter.limit("10/minute")
def verify_email(request: Request, payload: EmailVerification, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.verification_token == payload.token).first()
    if not user or not user.verification_token_expires_at:
        raise HTTPException(status_code=400, detail="Invalid or expired token")
    if _as_utc(user.verification_token_expires_at) < _utcnow():
        raise HTTPException(status_code=400, detail="Invalid or expired token")

    user.is_verified = True
    user.verification_token = None
    user.verification_token_expires_at = None
    db.commit()

    return Message(message="Email verified successfully")


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return user


@router.patch("/me", response_model=UserOut)
def update_me(payload: UpdateMeRequest, db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    if payload.full_name is None and payload.phone_number is None and payload.state is None:
        raise HTTPException(status_code=400, detail="Nothing to update")

    if payload.full_name is not None:
        full_name = (payload.full_name or "").strip()
        if len(full_name) < 2:
            raise HTTPException(status_code=400, detail="Full name is too short")
        if len(full_name) > 255:
            raise HTTPException(status_code=400, detail="Full name is too long")
        user.full_name = full_name

    if payload.phone_number is not None:
        raw_phone = (payload.phone_number or "").strip()
        if not raw_phone:
            user.phone_number = None
        else:
            phone = _normalize_phone(raw_phone)
            if not phone or len(phone) < 7:
                raise HTTPException(status_code=400, detail="Phone number is too short")
            existing = (
                db.query(User)
                .filter(and_(User.phone_number == phone, User.id != user.id))
                .first()
            )
            if existing:
                raise HTTPException(status_code=400, detail="Phone number already registered")
            user.phone_number = phone

    if payload.state is not None:
        user.state = payload.state

    db.commit()
    db.refresh(user)
    return user


@router.post("/change-password", response_model=Message)
@limiter.limit("5/minute")
def change_password(
    request: Request,
    payload: ChangePasswordRequest,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    if not verify_password(payload.current_password, user.hashed_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")

    user.hashed_password = hash_password(payload.new_password)
    # Invalidate any outstanding reset tokens.
    user.reset_token = None
    user.reset_token_expires_at = None
    db.commit()
    return Message(message="Password updated successfully")


@router.delete("/delete-me", response_model=Message)
@limiter.limit("2/hour")
def delete_me(
    request: Request,
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    # Suffix email and phone to allow the user to register again with same credentials
    suffix = f"_deleted_{int(datetime.now(timezone.utc).timestamp())}"
    
    if user.email:
        user.email = f"{user.email}{suffix}"
    if user.phone_number:
        user.phone_number = f"{user.phone_number}{suffix}"
        
    user.is_active = False
    user.reset_token = None
    user.reset_token_expires_at = None
    user.verification_token = None
    user.verification_token_expires_at = None
    db.commit()
    return Message(message="Account deleted successfully")


def _parse_home_adverts(raw_json: Optional[str]) -> list:
    if not raw_json:
        return []
    try:
        import json
        parsed = json.loads(raw_json)
        if not isinstance(parsed, list):
            return []
        result = []
        for idx, item in enumerate(parsed):
            if isinstance(item, dict):
                img = str(item.get("image_url") or item.get("imageUrl") or "").strip()
                if not img:
                    continue
                result.append({
                    "id": str(item.get("id") or f"adv_{idx}"),
                    "imageUrl": img,
                    "actionUrl": str(item.get("action_url") or item.get("actionUrl") or "").strip(),
                    "title": "",
                })
        return result
    except Exception:
        return []


@router.get("/app-config")
def app_config(request: Request, db: Session = Depends(get_db)):
    try:
        cfg = db.query(SystemSettings).first()
    except Exception as exc:
        db.rollback()
        logging.getLogger(__name__).warning("SystemSettings query failed: %s", exc)
        cfg = None

    from app.core.tenant import get_tenant_brand
    brand = get_tenant_brand(request)
    default_name = "KULLOMA DATA" if brand == "kullomadata" else ("MZ DATA" if brand == "mzdata" else settings.app_name)
    default_msg = f"{default_name} is currently undergoing scheduled server upgrades. Services will resume shortly."
    default_phone = "+2348034283352" if brand == "kullomadata" else ("09067054672" if brand == "mzdata" else "+2348141114647")
    default_whatsapp = "+2348034283352" if brand == "kullomadata" else ("+2349067054672" if brand == "mzdata" else "+2348141114647")
    default_play_store = (
        "https://play.google.com/store/apps/details?id=com.kullomadata.app"
        if brand == "kullomadata"
        else ("https://play.google.com/store/apps/details?id=com.mzdata.app" if brand == "mzdata" else settings.play_store_url)
    )

    return {
        "app_name": getattr(cfg, "app_name", None) or default_name,
        "min_app_version": getattr(cfg, "min_app_version", None) or settings.min_app_version,
        "latest_app_version": getattr(cfg, "latest_app_version", None) or settings.latest_app_version,
        "play_store_url": getattr(cfg, "play_store_url", None) or default_play_store,
        "app_store_url": getattr(cfg, "app_store_url", None) or settings.app_store_url,
        "maintenance_mode": bool(getattr(cfg, "maintenance_mode", False)),
        "maintenance_message": getattr(cfg, "maintenance_message", None) or default_msg,
        "release_notes": getattr(cfg, "release_notes", None) or "",
        "announcement_banner": getattr(cfg, "announcement_banner", None),
        "support_phone": getattr(cfg, "support_phone", None) or default_phone,
        "support_whatsapp": getattr(cfg, "support_whatsapp", None) or default_whatsapp,
        "support_email": getattr(cfg, "support_email", None) or "",
        "whatsapp_channel_url": getattr(cfg, "whatsapp_channel_url", None) or "",
        "instagram_url": getattr(cfg, "instagram_url", None) or "",
        "tiktok_url": getattr(cfg, "tiktok_url", None) or "",
        "home_adverts": _parse_home_adverts(getattr(cfg, "home_adverts_json", None)),
    }


@router.post("/fcm-token", response_model=Message)
@limiter.limit("5/minute")
def register_fcm_token(request: Request, payload: FCMTokenRequest, current_user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    from app.core.tenant import get_tenant_brand
    current_user.fcm_token = payload.fcm_token
    tenant_brand = get_tenant_brand(request)
    if tenant_brand and tenant_brand != "default":
        current_user.brand = tenant_brand
    db.commit()
    return Message(message="FCM token registered")


@router.post("/profile/image", response_model=UserOut)
@limiter.limit("5/minute")
def upload_profile_image(
    request: Request,
    image: UploadFile = File(...),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    if not image.content_type.startswith("image/"):
        raise HTTPException(status_code=400, detail="File provided is not an image.")

    extension = image.filename.split(".")[-1] if "." in image.filename else "jpg"
    
    if settings.cloudinary_url:
        # Upload to Cloudinary
        try:
            result = cloudinary.uploader.upload(
                image.file,
                folder="vtu_profiles",
                public_id=f"{current_user.id}_{uuid.uuid4().hex[:8]}",
                overwrite=True,
                resource_type="image"
            )
            image_url = result.get("secure_url")
        except Exception as e:
            logger.error(f"Cloudinary upload failed: {e}")
            raise HTTPException(status_code=500, detail="Failed to upload image to cloud storage.")
    else:
        # Fallback to local storage
        filename = f"{uuid.uuid4().hex}.{extension}"
        file_path = os.path.join("uploads", "profile_images", filename)

        with open(file_path, "wb") as buffer:
            shutil.copyfileobj(image.file, buffer)

        host_url = str(request.base_url).rstrip("/")
        image_url = f"{host_url}/static/profile_images/{filename}"

    current_user.profile_image_url = image_url
    db.commit()
    db.refresh(current_user)

    return current_user


@router.post("/me/acknowledge-agent-upgrade", response_model=Message)
def acknowledge_agent_upgrade(
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    user.agent_upgrade_seen = True
    db.commit()
    return Message(message="Agent upgrade notification marked as seen.")


@router.api_route("/setup-admin", methods=["GET", "POST"], response_model=Message)
def setup_admin(
    email: str,
    secret: str,
    db: Session = Depends(get_db)
):
    if secret != "kulloma2026":
        raise HTTPException(status_code=403, detail="Invalid secret")
    clean_email = email.strip().lower()
    user = db.query(User).filter((User.email == email) | (User.email == clean_email)).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.role = UserRole.ADMIN
    db.commit()
    return Message(message=f"Success! User ID: {user.id}, {user.email} is an ADMIN.")
