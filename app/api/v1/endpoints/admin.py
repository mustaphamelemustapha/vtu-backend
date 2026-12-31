from datetime import date, datetime, time, timezone, timedelta
from typing import Optional, Any, Dict
from decimal import Decimal
import json
import secrets
import time
import logging
from pydantic import BaseModel

from fastapi import APIRouter, Depends, HTTPException, Query, Body
from sqlalchemy.orm import Session
from sqlalchemy import func, or_, select, union_all, String, cast, inspect, case, desc, and_
from app.core.database import get_db
from app.core.config import get_settings
from app.core.security import hash_password
from app.dependencies import require_admin
from app.services.monitoring import check_provider_balances, check_provider_balances_detailed
from app.models import User, UserRole, Wallet, WalletLedger, Transaction, ServiceTransaction, TransactionStatus, TransactionType, PricingRule, PricingRole, MarginType, ApiLog, DataPlan, TransactionDispute, DisputeStatus, AdminAuditLog, ServiceToggle, Referral, UserPricingOverride
from app.schemas.admin import (
    FundUserWalletRequest,
    PricingRuleUpdate,
    PricingRulesResponse,
    AdminTransactionsResponse,
    AdminUsersResponse,
    AdminReportOut,
    AdminReportsResponse,
    AdminReportActionRequest,
    AdjustWalletRequest,
    ServiceToggleUpdate,
    ServiceToggleOut,
    DataPlanUpdate,
    AdminDataPlanOut,
    AdminAuditLogsResponse,
    AdminReferralsResponse,
    ReconcileTransactionRequest,
    ReconcileTransactionsBulkRequest,
    AdminAgentsResponse,
    AdminAmbassadorsResponse,
    PayCommissionRequest,
    UpdateReferralCodeRequest,
    UpgradeApiUserResponse,
    UserPricingOverrideCreate,
    UserPricingOverrideOut,
    DeveloperListItem,
    DevelopersSummary,
    AdminDevelopersResponse,
    DeveloperKeyResetResponse,
    DeveloperWebhookUpdate,
    DeveloperRegisterRequest,
)
from app.services.wallet import get_or_create_wallet, credit_wallet, debit_wallet
from app.services.pricing import build_service_pricing_key, parse_pricing_key
from app.api.v1.endpoints.data import _invalidate_plans_cache

router = APIRouter()
settings = get_settings()

# Simple TTL cache for analytics
_ANALYTICS_CACHE: Dict[str, Any] = {}
ANALYTICS_CACHE_TTL = 60  # seconds

_GENERIC_CACHE: Dict[str, Any] = {}

def cache_endpoint(ttl_seconds: int = 15):
    def decorator(func):
        from functools import wraps
        @wraps(func)
        def wrapper(*args, **kwargs):
            key_parts = [func.__name__]
            for k, v in sorted(kwargs.items()):
                if k not in ('db', 'admin', 'background_tasks', 'request'):
                    key_parts.append(f"{k}={v}")
            cache_key = "::".join(key_parts)
            
            cached = _GENERIC_CACHE.get(cache_key)
            if cached and (time.time() - cached['time']) < ttl_seconds:
                return cached['data']
                
            result = func(*args, **kwargs)
            _GENERIC_CACHE[cache_key] = {
                'time': time.time(),
                'data': result
            }
            return result
        return wrapper
    return decorator

_SENSITIVE_META_KEYS = {
    "api_key",
    "apikey",
    "token",
    "authorization",
    "x-api-key",
    "secret",
    "password",
}


def _sanitize_meta(value):
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            key_text = str(key or "")
            if key_text.strip().lower() in _SENSITIVE_META_KEYS:
                out[key] = "***redacted***"
            else:
                out[key] = _sanitize_meta(item)
        return out
    if isinstance(value, list):
        return [_sanitize_meta(item) for item in value]
    return value


def _extract_provider_payload(meta: dict | None):
    payload = meta or {}
    if not isinstance(payload, dict):
        return None
    for key in ("provider_response", "raw_provider_response", "provider_raw", "response", "result"):
        if key in payload and payload.get(key) is not None:
            return payload.get(key)
    for provider_key in ("amigo", "clubkonnect", "vtpass"):
        provider_obj = payload.get(provider_key)
        if isinstance(provider_obj, dict):
            for key in ("raw_response", "response", "result"):
                if key in provider_obj and provider_obj.get(key) is not None:
                    return provider_obj.get(key)
            if provider_obj:
                return provider_obj
    return payload if payload else None

def _coerce_status(value: Optional[str]) -> Optional[TransactionStatus]:
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    for member in TransactionStatus:
        if raw.lower() == member.value.lower() or raw.upper() == member.name:
            return member
    raise HTTPException(status_code=400, detail="Invalid status")


def _coerce_type(value: Optional[str]) -> Optional[TransactionType]:
    if value is None:
        return None
    raw = value.strip()
    if not raw:
        return None
    for member in TransactionType:
        if raw.lower() == member.value.lower() or raw.upper() == member.name:
            return member
    raise HTTPException(status_code=400, detail="Invalid tx_type")


def _as_utc_start(d: date) -> datetime:
    return datetime.combine(d, time.min).replace(tzinfo=timezone.utc)


def _as_utc_end(d: date) -> datetime:
    return datetime.combine(d, time.max).replace(tzinfo=timezone.utc)


def _normalize_status_value(value) -> str:
    if value is None:
        return ""
    if hasattr(value, "value"):
        return str(value.value).lower()
    raw = str(value).strip()
    if not raw:
        return ""
    for member in TransactionStatus:
        if raw.lower() == member.value.lower() or raw.upper() == member.name:
            return member.value
    return raw.lower()


def _normalize_type_value(value) -> str:
    if value is None:
        return ""
    if hasattr(value, "value"):
        return str(value.value).lower()
    raw = str(value).strip()
    if not raw:
        return ""
    for member in TransactionType:
        if raw.lower() == member.value.lower() or raw.upper() == member.name:
            return member.value
    return raw.lower()


def _safe_reason(message: Optional[str], limit: int = 240) -> str:
    text = str(message or "").strip()
    if not text:
        return "Admin marked transaction as failed and refunded."
    return text[:limit]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _ensure_utc(value: Optional[datetime]) -> Optional[datetime]:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _compute_analytics(admin, db: Session):
    # Check cache first
    cached = _ANALYTICS_CACHE.get("admin_analytics")
    if cached and (time.time() - cached['time']) < ANALYTICS_CACHE_TTL:
        # Don't serve cached zero-data if it was an empty fallback
        if cached['data'].get("total_users", 0) > 0 or cached['data'].get("total_revenue", 0) > 0:
            return cached['data']

    now_utc = _utcnow()
    day_start_utc = now_utc.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start_utc = day_start_utc - timedelta(days=day_start_utc.weekday())
    month_start_utc = day_start_utc.replace(day=1)

    # Initialize calendar month buckets for the last 6 months
    current_m = month_start_utc
    months_starts = []
    for _ in range(6):
        months_starts.insert(0, current_m)
        prev_m_end = current_m - timedelta(days=1)
        current_m = prev_m_end.replace(day=1)

    trend_buckets = []
    for m_start in months_starts:
        label = m_start.strftime("%b %y")
        trend_buckets.append({
            "start": m_start,
            "label": label,
            "revenue": 0.0,
            "cost_estimate": 0.0,
            "profit_estimate": 0.0,
            "tx_count": 0
        })

    total_revenue = 0
    total_cost_estimate = 0
    data_revenue = 0
    data_cost_estimate = 0

    is_success_tx = or_(
        Transaction.status == TransactionStatus.SUCCESS,
        cast(Transaction.status, String).in_(["SUCCESS", "success", "delivered", "successful"])
    )
    is_not_wallet_tx = func.lower(cast(Transaction.tx_type, String)).notin_(["wallet_fund", "wallet_transfer"])
    is_data_tx = or_(
        Transaction.tx_type == TransactionType.DATA,
        cast(Transaction.tx_type, String).in_(["DATA", "data"])
    )

    is_not_sandbox_tx = and_(
        func.lower(func.coalesce(Transaction.provider, "")) != "sandbox",
        func.lower(func.coalesce(Transaction.provider_plan_id, "")) != "sandbox_test",
    )
    is_not_sandbox_st = and_(
        ~func.lower(func.coalesce(ServiceTransaction.provider, "")).startswith("sandbox"),
        ~func.lower(func.coalesce(ServiceTransaction.external_reference, "")).startswith("sandbox"),
    )

    try:
        total_revenue = db.query(func.sum(Transaction.amount)).filter(
            is_success_tx,
            is_not_wallet_tx,
            is_not_sandbox_tx,
        ).scalar() or 0
    except Exception as exc:
        logger.warning(f"Error computing total_revenue: {exc}")
        db.rollback()

    try:
        total_cost_estimate = (
            db.query(func.sum(func.coalesce(func.nullif(DataPlan.base_price, 0), Transaction.amount * 0.90)))
            .select_from(Transaction)
            .outerjoin(
                DataPlan,
                or_(
                    Transaction.data_plan_code == DataPlan.plan_code,
                    func.lower(Transaction.data_plan_code) == func.lower(DataPlan.plan_code),
                )
            )
            .filter(
                is_success_tx,
                is_not_wallet_tx,
                is_not_sandbox_tx,
            )
            .scalar()
            or 0
        )
    except Exception as exc:
        logger.warning(f"Error computing total_cost_estimate: {exc}")
        db.rollback()

    try:
        data_revenue = (
            db.query(func.sum(Transaction.amount))
            .filter(
                is_success_tx,
                is_data_tx,
                is_not_sandbox_tx,
            )
            .scalar()
            or 0
        )
    except Exception as exc:
        logger.warning(f"Error computing data_revenue: {exc}")
        db.rollback()

    try:
        data_cost_estimate = (
            db.query(
                func.sum(
                    func.coalesce(
                        func.nullif(Transaction.cost_price, 0),
                        func.nullif(DataPlan.base_price, 0),
                        Transaction.amount * 0.90,
                    )
                )
            )
            .select_from(Transaction)
            .outerjoin(
                DataPlan,
                or_(
                    Transaction.data_plan_code == DataPlan.plan_code,
                    func.lower(Transaction.data_plan_code) == func.lower(DataPlan.plan_code),
                )
            )
            .filter(
                is_success_tx,
                is_data_tx,
                is_not_sandbox_tx,
            )
            .scalar()
            or 0
        )
    except Exception as exc:
        logger.warning(f"Error computing data_cost_estimate: {exc}")
        db.rollback()

    gross_profit_estimate = float(total_revenue or 0) - float(total_cost_estimate or 0)
    gross_margin_pct = (float(gross_profit_estimate) / float(total_revenue) * 100.0) if float(total_revenue) else 0.0

    total_users = 0
    active_users = 0
    try:
        total_users = db.query(func.count(User.id)).scalar() or 0
        active_users = db.query(func.count(User.id)).filter(User.is_active == True).scalar() or 0
    except Exception as exc:
        logger.warning(f"Error computing total_users: {exc}")
        db.rollback()

    today_successful_tx = 0
    today_failed_tx = 0
    today_pending_tx = 0
    try:
        today_successful_tx = db.query(func.count(Transaction.id)).filter(
            is_success_tx,
            Transaction.created_at >= day_start_utc,
            is_not_wallet_tx,
            is_not_sandbox_tx,
        ).scalar() or 0
        today_failed_tx = db.query(func.count(Transaction.id)).filter(
            or_(
                Transaction.status.in_([TransactionStatus.FAILED, TransactionStatus.REFUNDED]),
                cast(Transaction.status, String).in_(["FAILED", "failed", "REFUNDED", "refunded"])
            ),
            Transaction.created_at >= day_start_utc,
            is_not_wallet_tx,
            is_not_sandbox_tx,
        ).scalar() or 0
        today_pending_tx = db.query(func.count(Transaction.id)).filter(
            or_(
                Transaction.status == TransactionStatus.PENDING,
                cast(Transaction.status, String).in_(["PENDING", "pending", "processing"])
            ),
            Transaction.created_at >= day_start_utc,
            is_not_wallet_tx,
            is_not_sandbox_tx,
        ).scalar() or 0
    except Exception as exc:
        logger.warning(f"Error computing today tx counts: {exc}")
        db.rollback()

    try:
        if inspect(db.bind).has_table("service_transactions"):
            today_successful_st = db.query(func.count(ServiceTransaction.id)).filter(
                ServiceTransaction.status == TransactionStatus.SUCCESS.value,
                ServiceTransaction.created_at >= day_start_utc,
                is_not_sandbox_st,
            ).scalar() or 0
            today_failed_st = db.query(func.count(ServiceTransaction.id)).filter(
                ServiceTransaction.status.in_([TransactionStatus.FAILED.value, TransactionStatus.REFUNDED.value]),
                ServiceTransaction.created_at >= day_start_utc,
                is_not_sandbox_st,
            ).scalar() or 0
            today_pending_st = db.query(func.count(ServiceTransaction.id)).filter(
                ServiceTransaction.status == TransactionStatus.PENDING.value,
                ServiceTransaction.created_at >= day_start_utc,
                is_not_sandbox_st,
            ).scalar() or 0
            
            today_successful_tx += today_successful_st
            today_failed_tx += today_failed_st
            today_pending_tx += today_pending_st
    except Exception as st_exc:
        logger.warning(f"Error computing service_transactions today counts: {st_exc}")
        db.rollback()

    daily_tx = today_successful_tx + today_failed_tx + today_pending_tx

    try:
        api_success = db.query(func.count(ApiLog.id)).filter(ApiLog.success == 1).scalar() or 0
        api_failed = db.query(func.count(ApiLog.id)).filter(ApiLog.success == 0).scalar() or 0
    except Exception as api_exc:
        logger.warning(f"Error querying ApiLog counts: {api_exc}")
        db.rollback()
        api_success = 0
        api_failed = 0
    service_revenue = 0
    service_cost_estimate = 0
    service_profit_estimate = 0
    reports_open = 0
    reports_resolved = 0
    promo_users_used = 0
    promo_remaining = 0
    promo_limit = max(int(settings.promo_mtn_1gb_limit or 0), 0)
    promo_active = False
    period_starts = {}
    period_profit_estimates = {
        "daily": {"revenue": 0.0, "cost_estimate": 0.0, "profit_estimate": 0.0, "tx_count": 0},
        "weekly": {"revenue": 0.0, "cost_estimate": 0.0, "profit_estimate": 0.0, "tx_count": 0},
        "monthly": {"revenue": 0.0, "cost_estimate": 0.0, "profit_estimate": 0.0, "tx_count": 0},
    }
    period_starts["daily"] = day_start_utc
    period_starts["weekly"] = week_start_utc
    period_starts["monthly"] = month_start_utc

    def _apply_period_totals(created_at, revenue: float, cost: float):
        created_utc = _ensure_utc(created_at)
        if not created_utc:
            return
        for key, start_at in period_starts.items():
            if created_utc >= start_at:
                target = period_profit_estimates[key]
                target["revenue"] += revenue
                target["cost_estimate"] += cost
                target["profit_estimate"] += revenue - cost
                target["tx_count"] += 1

    def _apply_trends(created_at, revenue: float, cost: float):
        created_utc = _ensure_utc(created_at)
        if not created_utc:
            return
        matched_bucket = None
        for bucket in trend_buckets:
            if created_utc >= bucket["start"]:
                matched_bucket = bucket
        if matched_bucket:
            matched_bucket["revenue"] += revenue
            matched_bucket["cost_estimate"] += cost
            matched_bucket["profit_estimate"] += revenue - cost
            matched_bucket["tx_count"] += 1

    try:
        data_period_rows = (
            db.query(
                Transaction.created_at,
                Transaction.amount,
                func.coalesce(func.nullif(Transaction.cost_price, 0), func.nullif(DataPlan.base_price, 0)),
            )
            .outerjoin(
                DataPlan,
                or_(
                    Transaction.data_plan_code == DataPlan.plan_code,
                    func.lower(Transaction.data_plan_code) == func.lower(DataPlan.plan_code),
                )
            )
            .filter(
                is_success_tx,
                Transaction.created_at >= months_starts[0],
                is_not_wallet_tx
            )
            .all()
        )

        for created_at, amount, base_price in data_period_rows:
            revenue_num = float(amount or 0)
            try:
                if base_price is not None and float(base_price) > 0 and float(base_price) <= revenue_num:
                    cost_num = float(base_price)
                else:
                    cost_num = round(revenue_num * 0.90, 2)
            except Exception:
                cost_num = round(revenue_num * 0.90, 2)
            _apply_period_totals(created_at, revenue_num, cost_num)
            _apply_trends(created_at, revenue_num, cost_num)

        if inspect(db.bind).has_table("service_transactions"):
            rows = (
                db.query(ServiceTransaction)
                .filter(
                    ServiceTransaction.status == TransactionStatus.SUCCESS.value,
                    is_not_sandbox_st,
                )
                .all()
            )
            for tx in rows:
                meta = tx.meta or {}
                if isinstance(meta, dict) and meta.get("simulated") is True:
                    continue
                amt = float(tx.amount or 0)
                base = meta.get("base_amount")
                try:
                    base_num = float(base) if base is not None else amt
                except Exception:
                    base_num = amt
                service_revenue += amt
                service_cost_estimate += base_num
            service_profit_estimate = service_revenue - service_cost_estimate
            service_period_rows = (
                db.query(ServiceTransaction.created_at, ServiceTransaction.amount, ServiceTransaction.meta)
                .filter(
                    ServiceTransaction.status == TransactionStatus.SUCCESS.value,
                    ServiceTransaction.created_at >= months_starts[0],
                    is_not_sandbox_st,
                )
                .all()
            )
            for created_at, amount, meta in service_period_rows:
                if isinstance(meta, dict) and meta.get("simulated") is True:
                    continue
                revenue_num = float(amount or 0)
                base = (meta or {}).get("base_amount") if isinstance(meta, dict) else None
                try:
                    cost_num = float(base) if base is not None else revenue_num
                except Exception:
                    cost_num = revenue_num
                _apply_period_totals(created_at, revenue_num, cost_num)
                _apply_trends(created_at, revenue_num, cost_num)
        if inspect(db.bind).has_table("transaction_disputes"):
            reports_open = (
                db.query(func.count(TransactionDispute.id))
                .filter(TransactionDispute.status == DisputeStatus.OPEN)
                .scalar()
                or 0
            )
            reports_resolved = (
                db.query(func.count(TransactionDispute.id))
                .filter(TransactionDispute.status == DisputeStatus.RESOLVED)
                .scalar()
                or 0
            )
        if bool(settings.promo_mtn_1gb_enabled) and promo_limit > 0:
            promo_network = str(settings.promo_mtn_1gb_network or "mtn").strip().lower()
            promo_suffix = str(settings.promo_mtn_1gb_plan_code or "1001").strip().lower()
            promo_users_used = int(
                db.query(func.count(func.distinct(Transaction.user_id)))
                .filter(
                    Transaction.tx_type == TransactionType.DATA,
                    Transaction.status == TransactionStatus.SUCCESS,
                    func.lower(Transaction.network) == promo_network,
                    or_(
                        func.lower(Transaction.data_plan_code) == promo_suffix,
                        func.lower(Transaction.data_plan_code).like(f"%:{promo_suffix}"),
                    ),
                )
                .scalar()
                or 0
            )
            promo_remaining = max(promo_limit - promo_users_used, 0)
            promo_active = promo_remaining > 0
    except Exception as period_exc:
        logger.warning(f"Error computing period data: {period_exc}")
        db.rollback()

    period_profit_payload = {}
    for key, values in period_profit_estimates.items():
        period_profit_payload[key] = {
            "revenue": round(float(values["revenue"]), 2),
            "cost_estimate": round(float(values["cost_estimate"]), 2),
            "profit_estimate": round(float(values["profit_estimate"]), 2),
            "tx_count": int(values["tx_count"]),
        }
        
    try:
        total_tx_count = db.query(func.count(Transaction.id)).filter(
            is_success_tx,
            is_not_wallet_tx,
            is_not_sandbox_tx,
        ).scalar() or 0
        if inspect(db.bind).has_table("service_transactions"):
            total_st_count = db.query(func.count(ServiceTransaction.id)).filter(
                ServiceTransaction.status == TransactionStatus.SUCCESS.value,
                is_not_sandbox_st,
            ).scalar() or 0
            total_tx_count += total_st_count
    except Exception as tx_cnt_exc:
        logger.warning(f"Error computing total_tx_count: {tx_cnt_exc}")
        db.rollback()
        total_tx_count = daily_tx
        
    period_profit_payload["all_time"] = {
        "revenue": round(float(total_revenue or 0) + float(service_revenue or 0), 2),
        "cost_estimate": round(float(total_cost_estimate or 0) + float(service_cost_estimate or 0), 2),
        "profit_estimate": round(float(gross_profit_estimate or 0) + float(service_profit_estimate or 0), 2),
        "tx_count": total_tx_count,
    }

    monthly_trends_payload = []
    for bucket in trend_buckets:
        monthly_trends_payload.append({
            "label": bucket["label"],
            "revenue": round(float(bucket["revenue"]), 2),
            "cost_estimate": round(float(bucket["cost_estimate"]), 2),
            "profit_estimate": round(float(bucket["profit_estimate"]), 2),
            "tx_count": int(bucket["tx_count"]),
        })

    result = {
        "total_revenue": float(total_revenue or 0.0),
        "data_revenue": float(data_revenue or 0.0),
        "data_cost_estimate": float(data_cost_estimate or 0.0),
        "total_cost_estimate": float(total_cost_estimate or 0.0),
        "gross_profit_estimate": float(gross_profit_estimate or 0.0),
        "gross_margin_pct": round(float(gross_margin_pct or 0.0), 2),
        "service_revenue": round(float(service_revenue or 0.0), 2),
        "service_cost_estimate": round(float(service_cost_estimate or 0.0), 2),
        "service_profit_estimate": round(float(service_profit_estimate or 0.0), 2),
        "total_users": int(total_users or 0),
        "active_users": int(active_users or 0),
        "daily_transactions": int(daily_tx or 0),
        "today_successful_tx": int(today_successful_tx or 0),
        "today_failed_tx": int(today_failed_tx or 0),
        "today_pending_tx": int(today_pending_tx or 0),
        "api_success": int(api_success or 0),
        "api_failed": int(api_failed or 0),
        "reports_open": int(reports_open or 0),
        "reports_resolved": int(reports_resolved or 0),
        "promo_mtn_1gb_enabled": bool(settings.promo_mtn_1gb_enabled),
        "promo_mtn_1gb_limit": int(promo_limit or 0),
        "promo_mtn_1gb_users_used": int(promo_users_used or 0),
        "promo_mtn_1gb_remaining": int(promo_remaining or 0),
        "promo_mtn_1gb_active": bool(promo_active),
        "profit_period_estimates": period_profit_payload,
        "monthly_trends": monthly_trends_payload,
    }
    
    # Store in cache
    _ANALYTICS_CACHE["admin_analytics"] = {
        'time': time.time(),
        'data': result
    }
    
    return result

@router.get("/analytics")
def analytics(admin=Depends(require_admin), db: Session = Depends(get_db)):
    try:
        return _compute_analytics(admin, db)
    except Exception as exc:
        logger.error(f"Error computing admin analytics: {exc}", exc_info=True)
        # Safe fallback so admin overview dashboard never breaks with HTTP 500
        return {
            "total_revenue": 0.0,
            "data_revenue": 0.0,
            "data_cost_estimate": 0.0,
            "total_cost_estimate": 0.0,
            "gross_profit_estimate": 0.0,
            "gross_margin_pct": 0.0,
            "service_revenue": 0.0,
            "service_cost_estimate": 0.0,
            "service_profit_estimate": 0.0,
            "total_users": 0,
            "active_users": 0,
            "daily_transactions": 0,
            "today_successful_tx": 0,
            "today_failed_tx": 0,
            "today_pending_tx": 0,
            "api_success": 0,
            "api_failed": 0,
            "reports_open": 0,
            "reports_resolved": 0,
            "promo_mtn_1gb_enabled": False,
            "promo_mtn_1gb_limit": 0,
            "promo_mtn_1gb_users_used": 0,
            "promo_mtn_1gb_remaining": 0,
            "promo_mtn_1gb_active": False,
            "profit_period_estimates": {},
            "monthly_trends": [],
            "error_detail": str(exc),
        }

@router.get("/db-status")
def db_status(admin=Depends(require_admin), db: Session = Depends(get_db)):
    from sqlalchemy import text, inspect
    status_info = {}
    try:
        status_info["dialect"] = db.bind.dialect.name
        try:
            status_info["user_count"] = db.query(func.count(User.id)).scalar()
        except Exception as e:
            db.rollback()
            status_info["user_count_error"] = str(e)
            
        try:
            status_info["transaction_count"] = db.query(func.count(Transaction.id)).scalar()
        except Exception as e:
            db.rollback()
            status_info["transaction_count_error"] = str(e)
            
        try:
            inspector = inspect(db.bind)
            user_cols = [c["name"] for c in inspector.get_columns("users")]
            status_info["users_has_brand"] = "brand" in user_cols
            status_info["users_columns"] = user_cols
        except Exception as e:
            status_info["inspector_error"] = str(e)
            
        try:
            u_sample = db.execute(text("SELECT id, email, role, brand FROM users ORDER BY id DESC LIMIT 3")).fetchall()
            status_info["users_sample"] = [dict(row._mapping) for row in u_sample]
        except Exception as e:
            db.rollback()
            status_info["sample_error"] = str(e)

        try:
            tx_sample = db.execute(text("SELECT id, user_id, amount, status, tx_type, created_at FROM transactions ORDER BY id DESC LIMIT 3")).fetchall()
            status_info["tx_sample"] = [dict(row._mapping) for row in tx_sample]
        except Exception as e:
            db.rollback()
            status_info["tx_sample_error"] = str(e)

        try:
            tx_group = db.execute(text("SELECT status::text, tx_type::text, count(*), coalesce(sum(amount), 0) FROM transactions GROUP BY 1, 2")).fetchall()
            status_info["tx_breakdown"] = [
                {"status": str(row[0]), "tx_type": str(row[1]), "count": int(row[2]), "sum": float(row[3])}
                for row in tx_group
            ]
        except Exception as e:
            db.rollback()
            status_info["tx_breakdown_error"] = str(e)

        status_info["ok"] = True
    except Exception as fatal:
        status_info["fatal_error"] = str(fatal)
        status_info["ok"] = False
    return status_info

def _query_all_transactions(
    admin,
    db: Session,
    q: Optional[str] = None,
    status: Optional[str] = None,
    tx_type: Optional[str] = None,
    network: Optional[str] = None,
    from_date: Optional[date] = None,
    to_date: Optional[date] = None,
    page: int = 1,
    page_size: int = 50,
):
    status_enum = _coerce_status(status)
    type_enum = _coerce_type(tx_type)

    # Test stubs (and some lightweight DB wrappers) don't implement Session.execute.
    # Fall back to the ORM query used previously so unit tests keep working.
    if not hasattr(db, "execute"):
        query = (
            db.query(Transaction, User.email.label("user_email"))
            .join(User, Transaction.user_id == User.id)
            .filter(
                func.lower(func.coalesce(Transaction.provider, "")) != "sandbox",
                func.lower(func.coalesce(Transaction.provider_plan_id, "")) != "sandbox_test",
            )
        )
        if q:
            needle = f"%{q.strip()}%"
            query = query.filter(
                or_(
                    Transaction.reference.ilike(needle),
                    Transaction.external_reference.ilike(needle),
                    Transaction.data_plan_code.ilike(needle),
                    User.email.ilike(needle),
                )
            )
        if status_enum is not None:
            if status_enum == TransactionStatus.FAILED:
                query = query.filter(Transaction.status.in_([TransactionStatus.FAILED, TransactionStatus.REFUNDED]))
            else:
                query = query.filter(Transaction.status == status_enum)
        if type_enum is not None:
            query = query.filter(Transaction.tx_type == type_enum)
        if network:
            query = query.filter(Transaction.network == network.strip().lower())
        if from_date:
            query = query.filter(Transaction.created_at >= _as_utc_start(from_date))
        if to_date:
            query = query.filter(Transaction.created_at <= _as_utc_end(to_date))

        total = query.count()
        rows = (
            query.order_by(Transaction.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        items = []
        for tx, user_email in rows:
            items.append(
                {
                    "id": tx.id,
                    "created_at": tx.created_at,
                    "user_id": tx.user_id,
                    "user_email": user_email,
                    "reference": tx.reference,
                    "tx_type": _normalize_type_value(tx.tx_type),
                    "amount": tx.amount,
                    "status": _normalize_status_value(tx.status),
                    "network": tx.network,
                    "data_plan_code": tx.data_plan_code,
                    "external_reference": tx.external_reference,
                    "failure_reason": tx.failure_reason,
                }
            )
        return {"items": items, "total": total, "page": page, "page_size": page_size}

    base_sel = (
        select(
            Transaction.id.label("id"),
            Transaction.created_at.label("created_at"),
            Transaction.user_id.label("user_id"),
            Transaction.reference.label("reference"),
            func.lower(cast(Transaction.tx_type, String)).label("tx_type"),
            Transaction.amount.label("amount"),
            func.lower(cast(Transaction.status, String)).label("status"),
            Transaction.network.label("network"),
            Transaction.data_plan_code.label("data_plan_code"),
            Transaction.external_reference.label("external_reference"),
            Transaction.failure_reason.label("failure_reason"),
        )
        .select_from(Transaction)
        .filter(
            func.lower(func.coalesce(Transaction.provider, "")) != "sandbox",
            func.lower(func.coalesce(Transaction.provider_plan_id, "")) != "sandbox_test",
        )
    )
    has_services = False
    try:
        has_services = inspect(db.bind).has_table("service_transactions")
    except Exception:
        has_services = False

    if has_services:
        extra_sel = (
            select(
                ServiceTransaction.id.label("id"),
                ServiceTransaction.created_at.label("created_at"),
                ServiceTransaction.user_id.label("user_id"),
                ServiceTransaction.reference.label("reference"),
                func.lower(ServiceTransaction.tx_type).label("tx_type"),
                ServiceTransaction.amount.label("amount"),
                func.lower(ServiceTransaction.status).label("status"),
                ServiceTransaction.provider.label("network"),
                ServiceTransaction.product_code.label("data_plan_code"),
                ServiceTransaction.external_reference.label("external_reference"),
                ServiceTransaction.failure_reason.label("failure_reason"),
            )
            .select_from(ServiceTransaction)
            .filter(
                ~func.lower(func.coalesce(ServiceTransaction.provider, "")).startswith("sandbox"),
                ~func.lower(func.coalesce(ServiceTransaction.external_reference, "")).startswith("sandbox"),
            )
        )
        combined = union_all(base_sel, extra_sel).subquery("all_tx")
    else:
        combined = base_sel.subquery("all_tx")

    where = []
    if q:
        needle = f"%{q.strip()}%"
        where.append(
            or_(
                combined.c.reference.ilike(needle),
                combined.c.external_reference.ilike(needle),
                combined.c.data_plan_code.ilike(needle),
                User.email.ilike(needle),
            )
        )
    if status_enum is not None:
        if status_enum == TransactionStatus.FAILED:
            where.append(func.lower(combined.c.status).in_(["failed", "refunded"]))
        else:
            where.append(func.lower(combined.c.status) == status_enum.value.lower())
    if type_enum is not None:
        where.append(func.lower(combined.c.tx_type) == type_enum.value.lower())
    if network:
        where.append(combined.c.network == network.strip().lower())
    if from_date:
        where.append(combined.c.created_at >= _as_utc_start(from_date))
    if to_date:
        where.append(combined.c.created_at <= _as_utc_end(to_date))

    columns = [
        combined.c.id.label("id"),
        combined.c.created_at.label("created_at"),
        combined.c.user_id.label("user_id"),
        User.email.label("user_email"),
        combined.c.reference.label("reference"),
        combined.c.tx_type.label("tx_type"),
        combined.c.amount.label("amount"),
        combined.c.status.label("status"),
        combined.c.network.label("network"),
        combined.c.data_plan_code.label("data_plan_code"),
        combined.c.external_reference.label("external_reference"),
        combined.c.failure_reason.label("failure_reason"),
    ]

    if q:
        total = db.execute(
            select(func.count())
            .select_from(combined)
            .outerjoin(User, combined.c.user_id == User.id)
            .where(*where)
        ).scalar() or 0
        
        query_sel = (
            select(*columns)
            .select_from(combined)
            .outerjoin(User, combined.c.user_id == User.id)
            .where(*where)
            .order_by(combined.c.created_at.desc(), combined.c.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = db.execute(query_sel).mappings().all()
    else:
        total = db.execute(
            select(func.count())
            .select_from(combined)
            .where(*where)
        ).scalar() or 0
        
        paginated_subquery = (
            select(combined)
            .where(*where)
            .order_by(combined.c.created_at.desc(), combined.c.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .subquery("paginated_tx")
        )
        
        query_sel = (
            select(
                paginated_subquery.c.id.label("id"),
                paginated_subquery.c.created_at.label("created_at"),
                paginated_subquery.c.user_id.label("user_id"),
                User.email.label("user_email"),
                paginated_subquery.c.reference.label("reference"),
                paginated_subquery.c.tx_type.label("tx_type"),
                paginated_subquery.c.amount.label("amount"),
                paginated_subquery.c.status.label("status"),
                paginated_subquery.c.network.label("network"),
                paginated_subquery.c.data_plan_code.label("data_plan_code"),
                paginated_subquery.c.external_reference.label("external_reference"),
                paginated_subquery.c.failure_reason.label("failure_reason"),
            )
            .select_from(paginated_subquery)
            .outerjoin(User, paginated_subquery.c.user_id == User.id)
            .order_by(paginated_subquery.c.created_at.desc(), paginated_subquery.c.id.desc())
        )
        rows = db.execute(query_sel).mappings().all()

    items = []
    for r in rows:
        row = dict(r)
        row["status"] = _normalize_status_value(row.get("status"))
        row["tx_type"] = _normalize_type_value(row.get("tx_type"))
        items.append(row)

    return {"items": items, "total": int(total), "page": page, "page_size": page_size}


@router.get("/transactions", response_model=AdminTransactionsResponse)
@cache_endpoint(ttl_seconds=15)
def list_all_transactions(
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
    q: Optional[str] = None,
    status: Optional[str] = None,
    tx_type: Optional[str] = None,
    network: Optional[str] = None,
    from_date: Optional[date] = Query(default=None),
    to_date: Optional[date] = Query(default=None),
    page: int = 1,
    page_size: int = 50,
):
    if page < 1:
        raise HTTPException(status_code=400, detail="page must be >= 1")
    if page_size < 1 or page_size > 200:
        raise HTTPException(status_code=400, detail="page_size must be between 1 and 200")
    try:
        return _query_all_transactions(admin, db, q, status, tx_type, network, from_date, to_date, page, page_size)
    except Exception as exc:
        logger.error(f"Error in list_all_transactions: {exc}", exc_info=True)
        try:
            fallback_txs = (
                db.query(Transaction)
                .order_by(Transaction.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
                .all()
            )
            fallback_total = db.query(func.count(Transaction.id)).scalar() or 0
            items = []
            for tx in fallback_txs:
                items.append({
                    "id": tx.id,
                    "created_at": tx.created_at,
                    "user_id": tx.user_id,
                    "user_email": "—",
                    "reference": tx.reference,
                    "tx_type": _normalize_type_value(tx.tx_type),
                    "amount": tx.amount,
                    "status": _normalize_status_value(tx.status),
                    "network": tx.network,
                    "data_plan_code": tx.data_plan_code,
                    "external_reference": tx.external_reference,
                    "failure_reason": tx.failure_reason,
                })
            return {"items": items, "total": fallback_total, "page": page, "page_size": page_size}
        except Exception:
            return {"items": [], "total": 0, "page": page, "page_size": page_size}


@router.get("/transactions/{reference}")
def get_transaction_details(
    reference: str,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    ref = (reference or "").strip()
    if not ref:
        raise HTTPException(status_code=400, detail="reference is required")

    tx = db.query(Transaction).filter(Transaction.reference == ref).first()
    if tx:
        raw_meta_value = getattr(tx, "meta", None)
        raw_meta = raw_meta_value if isinstance(raw_meta_value, dict) else {}
        provider_payload = _extract_provider_payload(raw_meta)
        latest_api_log = (
            db.query(ApiLog)
            .filter(ApiLog.reference == tx.reference)
            .order_by(ApiLog.created_at.desc())
            .first()
        )
        provider_trace = {
            "provider": tx.provider or ("amigo" if _normalize_type_value(tx.tx_type) == "data" else "unknown"),
            "tx_status": _normalize_status_value(tx.status),
            "failure_reason": tx.failure_reason or "",
            "external_reference": tx.external_reference or "",
            "api_log_status_code": getattr(latest_api_log, "status_code", None),
            "api_log_duration_ms": (
                float(getattr(latest_api_log, "duration_ms"))
                if getattr(latest_api_log, "duration_ms", None) is not None
                else None
            ),
            "api_log_endpoint": getattr(latest_api_log, "endpoint", None),
            "api_log_service": getattr(latest_api_log, "service", None),
            "api_log_success": getattr(latest_api_log, "success", None),
            "provider_payload_present": provider_payload is not None,
            "meta_present": bool(raw_meta),
        }
        provider_payload_for_display = provider_payload if provider_payload is not None else provider_trace
        return {
            "source": "transaction",
            "id": tx.id,
            "reference": tx.reference,
            "status": _normalize_status_value(tx.status),
            "tx_type": _normalize_type_value(tx.tx_type),
            "amount": tx.amount,
            "user_id": tx.user_id,
            "network": tx.network,
            "data_plan_code": tx.data_plan_code,
            "external_reference": tx.external_reference,
            "failure_reason": tx.failure_reason,
            "created_at": tx.created_at,
            "meta": _sanitize_meta(raw_meta),
            "provider_payload": _sanitize_meta(provider_payload_for_display),
            "provider_payload_pretty": json.dumps(_sanitize_meta(provider_payload_for_display), indent=2, ensure_ascii=False),
            "provider_trace": _sanitize_meta(provider_trace),
        }

    has_services = False
    try:
        has_services = inspect(db.bind).has_table("service_transactions")
    except Exception:
        has_services = False

    if has_services:
        service_tx = db.query(ServiceTransaction).filter(ServiceTransaction.reference == ref).first()
        if service_tx:
            raw_meta = service_tx.meta if isinstance(service_tx.meta, dict) else {}
            provider_payload = _extract_provider_payload(raw_meta)
            return {
                "source": "service_transaction",
                "id": service_tx.id,
                "reference": service_tx.reference,
                "status": _normalize_status_value(service_tx.status),
                "tx_type": _normalize_type_value(service_tx.tx_type),
                "amount": service_tx.amount,
                "user_id": service_tx.user_id,
                "network": service_tx.provider,
                "data_plan_code": service_tx.product_code,
                "external_reference": service_tx.external_reference,
                "failure_reason": service_tx.failure_reason,
                "created_at": service_tx.created_at,
                "meta": _sanitize_meta(raw_meta),
                "provider_payload": _sanitize_meta(provider_payload),
                "provider_payload_pretty": json.dumps(_sanitize_meta(provider_payload), indent=2, ensure_ascii=False)
                if provider_payload is not None
                else None,
            }

    raise HTTPException(status_code=404, detail="Transaction reference not found")


@router.get("/users", response_model=AdminUsersResponse)
@cache_endpoint(ttl_seconds=15)
def list_users(
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
    q: Optional[str] = None,
    role: Optional[str] = None,
    status: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
):
    if page < 1:
        raise HTTPException(status_code=400, detail="page must be >= 1")
    if page_size < 1 or page_size > 200:
        raise HTTPException(status_code=400, detail="page_size must be between 1 and 200")

    ref_subquery = (
        db.query(func.count(Referral.id))
        .filter(Referral.referrer_id == User.id)
        .correlate(User)
        .as_scalar()
    )

    spending_subquery = (
        db.query(func.coalesce(func.sum(Transaction.amount), 0))
        .filter(
            Transaction.user_id == User.id,
            Transaction.status == TransactionStatus.SUCCESS
        )
        .correlate(User)
        .as_scalar()
    )

    wallet_subquery = (
        db.query(func.coalesce(Wallet.balance, 0))
        .filter(Wallet.user_id == User.id)
        .correlate(User)
        .as_scalar()
    )

    query = db.query(
        User.id,
        User.created_at,
        User.email,
        User.phone_number,
        User.full_name,
        User.role,
        User.is_active,
        User.is_verified,
        User.developer_status,
        User.referral_code,
        ref_subquery.label("referral_count"),
        spending_subquery.label("total_spending"),
        wallet_subquery.label("wallet_balance"),
    )

    if q:
        needle = f"%{q.strip()}%"
        query = query.filter(
            or_(
                User.email.ilike(needle),
                User.full_name.ilike(needle),
                User.phone_number.ilike(needle),
                User.referral_code.ilike(needle),
            )
        )
        
    if role and role.lower() != "all":
        try:
            query = query.filter(User.role == UserRole(role.lower()))
        except ValueError:
            pass
            
    if status and status.lower() != "all":
        if status.lower() == "active":
            query = query.filter(User.is_active == True)
        elif status.lower() == "suspended":
            query = query.filter(User.is_active == False)

    try:
        count_query = db.query(User.id)
        if q:
            count_query = count_query.filter(
                or_(
                    User.email.ilike(needle),
                    User.full_name.ilike(needle),
                    User.phone_number.ilike(needle),
                    User.referral_code.ilike(needle),
                )
            )
        if role and role.lower() != "all":
            try:
                count_query = count_query.filter(User.role == UserRole(role.lower()))
            except ValueError:
                pass
        if status and status.lower() != "all":
            if status.lower() == "active":
                count_query = count_query.filter(User.is_active == True)
            elif status.lower() == "suspended":
                count_query = count_query.filter(User.is_active == False)
        total = count_query.count()

        users = (
            query.order_by(User.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        items = []
        for u in users:
            role_val = str(u.role.value if hasattr(u.role, 'value') else u.role or "customer").lower()
            items.append(
                {
                    "id": u.id,
                    "created_at": u.created_at,
                    "email": str(u.email or ""),
                    "phone_number": str(u.phone_number or "") if u.phone_number else None,
                    "full_name": str(u.full_name or ""),
                    "role": role_val,
                    "is_active": bool(u.is_active),
                    "is_verified": bool(u.is_verified),
                    "referral_code": str(u.referral_code or "") if getattr(u, 'referral_code', None) else None,
                    "referral_count": int(u.referral_count or 0),
                    "developer_status": str(u.developer_status or "none"),
                    "total_spending": float(u.total_spending or 0.0),
                    "wallet_balance": float(u.wallet_balance or 0.0),
                }
            )
        return {"items": items, "total": total, "page": page, "page_size": page_size}
    except Exception as exc:
        logger.error(f"Error in list_users with subqueries: {exc}", exc_info=True)
        db.rollback()
        # Fallback to direct User query without subqueries
        try:
            simple_q = db.query(User)
            if q:
                needle = f"%{q.strip()}%"
                simple_q = simple_q.filter(
                    or_(
                        User.email.ilike(needle),
                        User.full_name.ilike(needle),
                        User.phone_number.ilike(needle),
                        User.referral_code.ilike(needle),
                    )
                )
            if status and status.lower() != "all":
                if status.lower() == "active":
                    simple_q = simple_q.filter(User.is_active == True)
                elif status.lower() == "suspended":
                    simple_q = simple_q.filter(User.is_active == False)
            fallback_total = simple_q.count()
            fallback_users = simple_q.order_by(User.id.desc()).offset((page - 1) * page_size).limit(page_size).all()
            items = []
            for u in fallback_users:
                role_val = str(u.role.value if hasattr(u.role, 'value') else u.role or "customer").lower()
                wb = 0.0
                try:
                    w = db.query(Wallet.balance).filter(Wallet.user_id == u.id).first()
                    wb = float(w[0]) if w else 0.0
                except Exception:
                    pass
                items.append({
                    "id": u.id,
                    "created_at": u.created_at,
                    "email": str(u.email or ""),
                    "phone_number": str(u.phone_number or "") if u.phone_number else None,
                    "full_name": str(u.full_name or ""),
                    "role": role_val,
                    "is_active": bool(u.is_active),
                    "is_verified": bool(u.is_verified),
                    "referral_code": str(u.referral_code or "") if getattr(u, 'referral_code', None) else None,
                    "referral_count": 0,
                    "developer_status": str(getattr(u, "developer_status", "none") or "none"),
                    "total_spending": 0.0,
                    "wallet_balance": wb,
                })
            return {"items": items, "total": fallback_total, "page": page, "page_size": page_size}
        except Exception as fallback_exc:
            logger.error(f"Fatal fallback error in list_users: {fallback_exc}", exc_info=True)
            db.rollback()
            return {"items": [], "total": 0, "page": page, "page_size": page_size}


@router.get("/users/{user_id}/details")
def get_user_details(
    user_id: int,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    wallet = db.query(Wallet).filter(Wallet.user_id == user_id).first()
    recent_items = []

    data_rows = (
        db.query(Transaction)
        .filter(Transaction.user_id == user_id)
        .order_by(Transaction.created_at.desc(), Transaction.id.desc())
        .all()
    )
    for tx in data_rows:
        recent_items.append(
            {
                "id": tx.id,
                "created_at": tx.created_at,
                "reference": tx.reference,
                "tx_type": _normalize_type_value(tx.tx_type),
                "status": _normalize_status_value(tx.status),
                "amount": tx.amount,
                "network": tx.network,
                "data_plan_code": tx.data_plan_code,
                "external_reference": tx.external_reference,
                "failure_reason": tx.failure_reason,
            }
        )

    has_services = False
    try:
        has_services = inspect(db.bind).has_table("service_transactions")
    except Exception:
        has_services = False

    if has_services:
        service_rows = (
            db.query(ServiceTransaction)
            .filter(ServiceTransaction.user_id == user_id)
            .order_by(ServiceTransaction.created_at.desc(), ServiceTransaction.id.desc())
            .all()
        )
        for tx in service_rows:
            recent_items.append(
                {
                    "id": tx.id,
                    "created_at": tx.created_at,
                    "reference": tx.reference,
                    "tx_type": _normalize_type_value(tx.tx_type),
                    "status": _normalize_status_value(tx.status),
                    "amount": tx.amount,
                    "network": tx.provider,
                    "data_plan_code": tx.product_code,
                    "external_reference": tx.external_reference,
                    "failure_reason": tx.failure_reason,
                }
            )

    floor_utc = datetime.min.replace(tzinfo=timezone.utc)
    recent_items.sort(
        key=lambda item: _ensure_utc(item.get("created_at")) or floor_utc,
        reverse=True,
    )

    referrals_query = (
        db.query(Referral, User)
        .join(User, Referral.referred_user_id == User.id)
        .filter(Referral.referrer_id == user_id)
        .order_by(Referral.created_at.desc())
        .all()
    )
    referral_list = []
    for ref, ref_user in referrals_query:
        referral_list.append({
            "id": ref.id,
            "referred_user_id": ref.referred_user_id,
            "referred_email": ref_user.email,
            "referred_name": ref_user.full_name,
            "referred_phone": getattr(ref_user, "phone_number", None),
            "status": ref.status.value if hasattr(ref.status, "value") else str(ref.status),
            "created_at": ref.created_at,
            "reward_amount": float(ref.reward_amount or 0),
        })

    return {
        "user": {
            "id": user.id,
            "created_at": user.created_at,
            "email": user.email,
            "phone_number": getattr(user, "phone_number", None),
            "full_name": user.full_name,
            "role": user.role.value if hasattr(user.role, "value") else str(user.role),
            "is_active": user.is_active,
            "is_verified": user.is_verified,
            "referral_code": getattr(user, "referral_code", None),
            "referred_by_id": getattr(user, "referred_by_id", None),
            "developer_status": getattr(user, "developer_status", "none"),
        },
        "wallet": {
            "balance": wallet.balance if wallet else 0,
            "is_locked": wallet.is_locked if wallet else False,
            "updated_at": wallet.updated_at if wallet else None,
        },
        "recent_transactions": recent_items,
        "referred_users": referral_list,
    }


@router.get("/wallets")
@cache_endpoint(ttl_seconds=15)
def list_wallets(
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
    q: Optional[str] = None,
    role: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
):
    if page < 1:
        raise HTTPException(status_code=400, detail="page must be >= 1")
    if page_size < 1 or page_size > 200:
        raise HTTPException(status_code=400, detail="page_size must be between 1 and 200")

    query = (
        db.query(User, Wallet)
        .outerjoin(Wallet, Wallet.user_id == User.id)
    )

    if role == "admin":
        query = query.filter(User.role == UserRole.ADMIN)
    elif role in ("customer", "user"):
        query = query.filter(User.role != UserRole.ADMIN)
    elif role == "agent":
        query = query.filter(User.role == UserRole.AGENT)

    if q:
        needle = f"%{q.strip()}%"
        query = query.filter(
            or_(
                User.email.ilike(needle),
                User.full_name.ilike(needle),
                User.phone_number.ilike(needle),
            )
        )

    total = query.count()
    rows = (
        query.order_by(User.id.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )

    from sqlalchemy import func

    # Platform-wide overall totals
    user_bal_res = (
        db.query(func.sum(Wallet.balance))
        .select_from(User)
        .outerjoin(Wallet, Wallet.user_id == User.id)
        .filter(User.role != UserRole.ADMIN)
        .scalar()
    )
    users_balance = float(user_bal_res) if user_bal_res is not None else 0.0

    admin_bal_res = (
        db.query(func.sum(Wallet.balance))
        .select_from(User)
        .outerjoin(Wallet, Wallet.user_id == User.id)
        .filter(User.role == UserRole.ADMIN)
        .scalar()
    )
    admins_balance = float(admin_bal_res) if admin_bal_res is not None else 0.0

    overall_bal_res = (
        db.query(func.sum(Wallet.balance))
        .select_from(User)
        .outerjoin(Wallet, Wallet.user_id == User.id)
        .scalar()
    )
    aggregate_balance = float(overall_bal_res) if overall_bal_res is not None else 0.0

    total_users_count = db.query(User).filter(User.role != UserRole.ADMIN).count()
    total_admins_count = db.query(User).filter(User.role == UserRole.ADMIN).count()

    items = []
    for user, wallet in rows:
        balance = float(wallet.balance) if wallet and wallet.balance is not None else 0.0
        role_str = user.role.value if hasattr(user.role, 'value') else str(user.role)
        items.append(
            {
                "user_id": user.id,
                "full_name": user.full_name,
                "email": user.email,
                "phone_number": user.phone_number,
                "role": role_str,
                "is_admin": user.role == UserRole.ADMIN,
                "is_active": user.is_active,
                "wallet_balance": round(balance, 2),
                "wallet_locked": bool(wallet.is_locked) if wallet else False,
                "wallet_updated_at": wallet.updated_at if wallet else None,
            }
        )

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "aggregate_balance": round(aggregate_balance, 2),
        "users_balance": round(users_balance, 2),
        "admins_balance": round(admins_balance, 2),
        "total_users_count": total_users_count,
        "total_admins_count": total_admins_count,
    }


@router.post("/transactions/reconcile-delivered")
def reconcile_transaction_delivered(
    payload: ReconcileTransactionRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return _reconcile_single_reference(
        db=db,
        admin_email=admin.email,
        reference=(payload.reference or "").strip(),
        note=(payload.note or "").strip() or "Admin marked delivered after customer confirmation.",
    )


@router.post("/transactions/fail-and-refund")
def fail_and_refund_pending_transaction(
    payload: ReconcileTransactionRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    return _fail_refund_single_reference(
        db=db,
        admin_email=admin.email,
        reference=(payload.reference or "").strip(),
        note=(payload.note or "").strip() or "Admin marked pending transaction as failed and refunded.",
    )


def _reconcile_single_reference(*, db: Session, admin_email: str, reference: str, note: str):
    reference = str(reference or "").strip()
    if not reference:
        raise HTTPException(status_code=400, detail="reference is required")

    tx = db.query(Transaction).filter(Transaction.reference == reference).first()
    service_tx = None
    source = "transaction"
    if not tx:
        try:
            if inspect(db.bind).has_table("service_transactions"):
                service_tx = db.query(ServiceTransaction).filter(ServiceTransaction.reference == reference).first()
        except Exception:
            service_tx = None
        if not service_tx:
            raise HTTPException(status_code=404, detail="Transaction reference not found")
        source = "service_transaction"

    wallet_action = "none"

    can_write_audit = True
    try:
        can_write_audit = bool(inspect(db.bind).has_table("admin_audit_logs"))
    except Exception:
        can_write_audit = False

    if tx:
        previous_status = _normalize_status_value(tx.status)
        tx.status = TransactionStatus.SUCCESS
        tx.failure_reason = None

        if previous_status == TransactionStatus.REFUNDED.value:
            wallet = get_or_create_wallet(db, tx.user_id)
            reversal_ref = f"REVERSAL_{reference}"
            existing_reversal = (
                db.query(WalletLedger)
                .filter(
                    WalletLedger.wallet_id == wallet.id,
                    WalletLedger.reference == reversal_ref,
                )
                .first()
            )
            if not existing_reversal:
                if Decimal(wallet.balance) < Decimal(tx.amount):
                    raise HTTPException(
                        status_code=409,
                        detail="User wallet balance is lower than refunded amount. Manual recovery required before reconciliation.",
                    )
                debit_wallet(
                    db,
                    wallet,
                    Decimal(tx.amount),
                    reversal_ref,
                    f"Refund reversal for delivered transaction {reference}",
                )
            wallet_action = "refund_reversal_debit"

        if can_write_audit:
            audit_log = AdminAuditLog(
                admin_email=admin_email,
                action="reconcile_delivered",
                target=reference,
                details={
                    "source": source,
                    "previous_status": previous_status,
                    "new_status": TransactionStatus.SUCCESS.value,
                    "wallet_action": wallet_action,
                    "note": note,
                },
            )
            db.add(audit_log)
        db.commit()
        return {
            "status": "ok",
            "reference": reference,
            "source": source,
            "previous_status": previous_status,
            "new_status": TransactionStatus.SUCCESS.value,
            "wallet_action": wallet_action,
        }

    previous_status = _normalize_status_value(service_tx.status)
    service_tx.status = TransactionStatus.SUCCESS.value
    service_tx.failure_reason = None

    if previous_status == TransactionStatus.REFUNDED.value:
        wallet = get_or_create_wallet(db, service_tx.user_id)
        reversal_ref = f"REVERSAL_{reference}"
        existing_reversal = (
            db.query(WalletLedger)
            .filter(
                WalletLedger.wallet_id == wallet.id,
                WalletLedger.reference == reversal_ref,
            )
            .first()
        )
        if not existing_reversal:
            if Decimal(wallet.balance) < Decimal(service_tx.amount):
                raise HTTPException(
                    status_code=409,
                    detail="User wallet balance is lower than refunded amount. Manual recovery required before reconciliation.",
                )
            debit_wallet(
                db,
                wallet,
                Decimal(service_tx.amount),
                reversal_ref,
                f"Refund reversal for delivered transaction {reference}",
            )
        wallet_action = "refund_reversal_debit"

    if can_write_audit:
        audit_log = AdminAuditLog(
            admin_email=admin_email,
            action="reconcile_delivered",
            target=reference,
            details={
                "source": source,
                "previous_status": previous_status,
                "new_status": TransactionStatus.SUCCESS.value,
                "wallet_action": wallet_action,
                "note": note,
            },
        )
        db.add(audit_log)
    db.commit()
    return {
        "status": "ok",
        "reference": reference,
        "source": source,
        "previous_status": previous_status,
        "new_status": TransactionStatus.SUCCESS.value,
        "wallet_action": wallet_action,
    }


def _fail_refund_single_reference(*, db: Session, admin_email: str, reference: str, note: str):
    reference = str(reference or "").strip()
    if not reference:
        raise HTTPException(status_code=400, detail="reference is required")

    tx = db.query(Transaction).filter(Transaction.reference == reference).first()
    service_tx = None
    source = "transaction"
    if not tx:
        try:
            if inspect(db.bind).has_table("service_transactions"):
                service_tx = db.query(ServiceTransaction).filter(ServiceTransaction.reference == reference).first()
        except Exception:
            service_tx = None
        if not service_tx:
            raise HTTPException(status_code=404, detail="Transaction reference not found")
        source = "service_transaction"

    can_write_audit = True
    try:
        can_write_audit = bool(inspect(db.bind).has_table("admin_audit_logs"))
    except Exception:
        can_write_audit = False

    if tx:
        previous_status = _normalize_status_value(tx.status)
        if previous_status != TransactionStatus.PENDING.value:
            raise HTTPException(status_code=409, detail="Only pending transactions can be failed and refunded.")

        tx_type_val = _normalize_status_value(tx.tx_type)
        if tx_type_val == TransactionType.WALLET_FUND.value:
            # Never credit wallet when failing an uncompleted deposit/funding transaction.
            tx.status = TransactionStatus.FAILED
            tx.failure_reason = _safe_reason(note)
            if can_write_audit:
                db.add(
                    AdminAuditLog(
                        admin_email=admin_email,
                        action="fail_pending_deposit",
                        target=reference,
                        details={
                            "source": source,
                            "previous_status": previous_status,
                            "new_status": TransactionStatus.FAILED.value,
                            "wallet_action": "none_deposit_failed",
                            "note": note,
                        },
                    )
                )
            db.commit()
            return {
                "status": "ok",
                "reference": reference,
                "source": source,
                "previous_status": previous_status,
                "new_status": TransactionStatus.FAILED.value,
                "wallet_action": "none_deposit_failed",
            }

        wallet = get_or_create_wallet(db, tx.user_id)
        refund_ref = f"ADMIN_REFUND_{reference}"
        if len(refund_ref) > 64:
            refund_ref = refund_ref[:64]
        credit_wallet(
            db,
            wallet,
            Decimal(tx.amount),
            refund_ref,
            f"Admin refund for pending transaction {reference}",
            commit=False,
        )
        tx.status = TransactionStatus.REFUNDED
        tx.failure_reason = _safe_reason(note)
        if can_write_audit:
            db.add(
                AdminAuditLog(
                    admin_email=admin_email,
                    action="fail_refund_pending",
                    target=reference,
                    details={
                        "source": source,
                        "previous_status": previous_status,
                        "new_status": TransactionStatus.REFUNDED.value,
                        "wallet_action": "manual_refund_credit",
                        "refund_reference": refund_ref,
                        "note": note,
                    },
                )
            )
        db.commit()
        return {
            "status": "ok",
            "reference": reference,
            "source": source,
            "previous_status": previous_status,
            "new_status": TransactionStatus.REFUNDED.value,
            "wallet_action": "manual_refund_credit",
        }

    previous_status = _normalize_status_value(service_tx.status)
    if previous_status != TransactionStatus.PENDING.value:
        raise HTTPException(status_code=409, detail="Only pending transactions can be failed and refunded.")
    wallet = get_or_create_wallet(db, service_tx.user_id)
    refund_ref = f"ADMIN_REFUND_{reference}"
    if len(refund_ref) > 64:
        refund_ref = refund_ref[:64]
    credit_wallet(
        db,
        wallet,
        Decimal(service_tx.amount),
        refund_ref,
        f"Admin refund for pending transaction {reference}",
        commit=False,
    )
    service_tx.status = TransactionStatus.REFUNDED.value
    service_tx.failure_reason = _safe_reason(note)
    if can_write_audit:
        db.add(
            AdminAuditLog(
                admin_email=admin_email,
                action="fail_refund_pending",
                target=reference,
                details={
                    "source": source,
                    "previous_status": previous_status,
                    "new_status": TransactionStatus.REFUNDED.value,
                    "wallet_action": "manual_refund_credit",
                    "refund_reference": refund_ref,
                    "note": note,
                },
            )
        )
    db.commit()
    return {
        "status": "ok",
        "reference": reference,
        "source": source,
        "previous_status": previous_status,
        "new_status": TransactionStatus.REFUNDED.value,
        "wallet_action": "manual_refund_credit",
    }


@router.post("/transactions/reconcile-delivered-bulk")
def reconcile_transactions_delivered_bulk(
    payload: ReconcileTransactionsBulkRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    refs: list[str] = []
    seen = set()
    for item in payload.references or []:
        ref = str(item or "").strip()
        if not ref or ref in seen:
            continue
        refs.append(ref)
        seen.add(ref)

    if not refs:
        raise HTTPException(status_code=400, detail="references must contain at least one reference")
    if len(refs) > 200:
        raise HTTPException(status_code=400, detail="maximum 200 references per request")

    note = (payload.note or "").strip() or "Bulk delivered reconciliation after customer confirmation."
    results = []
    ok = 0
    failed = 0
    for ref in refs:
        try:
            item_result = _reconcile_single_reference(
                db=db,
                admin_email=admin.email,
                reference=ref,
                note=note,
            )
            ok += 1
            results.append({"reference": ref, "ok": True, "result": item_result})
        except HTTPException as exc:
            failed += 1
            results.append({"reference": ref, "ok": False, "detail": exc.detail, "status_code": exc.status_code})
        except Exception as exc:
            failed += 1
            results.append({"reference": ref, "ok": False, "detail": str(exc), "status_code": 500})

    return {
        "status": "ok",
        "processed": len(refs),
        "succeeded": ok,
        "failed": failed,
        "results": results,
    }


@router.post("/transactions/fail-and-refund-bulk")
def fail_and_refund_pending_transactions_bulk(
    payload: ReconcileTransactionsBulkRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    refs: list[str] = []
    seen = set()
    for item in payload.references or []:
        ref = str(item or "").strip()
        if not ref or ref in seen:
            continue
        refs.append(ref)
        seen.add(ref)

    if not refs:
        raise HTTPException(status_code=400, detail="references must contain at least one reference")
    if len(refs) > 200:
        raise HTTPException(status_code=400, detail="maximum 200 references per request")

    note = (payload.note or "").strip() or "Bulk admin fail+refund after provider-confirmed failure."
    results = []
    ok = 0
    failed = 0
    for ref in refs:
        try:
            item_result = _fail_refund_single_reference(
                db=db,
                admin_email=admin.email,
                reference=ref,
                note=note,
            )
            ok += 1
            results.append({"reference": ref, "ok": True, "result": item_result})
        except HTTPException as exc:
            failed += 1
            results.append({"reference": ref, "ok": False, "detail": exc.detail, "status_code": exc.status_code})
        except Exception as exc:
            failed += 1
            results.append({"reference": ref, "ok": False, "detail": str(exc), "status_code": 500})

    return {
        "status": "ok",
        "processed": len(refs),
        "succeeded": ok,
        "failed": failed,
        "results": results,
    }


@router.get("/reports", response_model=AdminReportsResponse)
@cache_endpoint(ttl_seconds=15)
def list_reports(
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
    q: Optional[str] = None,
    status: Optional[str] = None,
    page: int = 1,
    page_size: int = 50,
):
    if page < 1:
        raise HTTPException(status_code=400, detail="page must be >= 1")
    if page_size < 1 or page_size > 200:
        raise HTTPException(status_code=400, detail="page_size must be between 1 and 200")
    try:
        if not inspect(db.bind).has_table("transaction_disputes"):
            return {"items": [], "total": 0, "page": page, "page_size": page_size}

        query = (
            db.query(TransactionDispute, User.email.label("user_email"))
            .join(User, TransactionDispute.user_id == User.id)
        )
        if q:
            needle = f"%{q.strip()}%"
            query = query.filter(
                or_(
                    TransactionDispute.transaction_reference.ilike(needle),
                    TransactionDispute.reason.ilike(needle),
                    User.email.ilike(needle),
                )
            )
        if status:
            status_raw = status.strip().lower()
            if status_raw in {DisputeStatus.OPEN.value, DisputeStatus.RESOLVED.value, DisputeStatus.REJECTED.value}:
                query = query.filter(TransactionDispute.status == DisputeStatus(status_raw))

        total = query.count()
        rows = (
            query.order_by(TransactionDispute.created_at.desc(), TransactionDispute.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        items = []
        for report, user_email in rows:
            items.append(
                {
                    "id": report.id,
                    "created_at": report.created_at,
                    "user_id": report.user_id,
                    "user_email": user_email,
                    "transaction_reference": report.transaction_reference,
                    "tx_type": report.tx_type,
                    "category": report.category,
                    "reason": report.reason,
                    "status": report.status.value if hasattr(report.status, "value") else str(report.status),
                    "admin_note": report.admin_note,
                    "resolved_at": report.resolved_at,
                }
            )

        return {"items": items, "total": total, "page": page, "page_size": page_size}
    except Exception as exc:
        logger.error(f"Error in list_reports: {exc}", exc_info=True)
        db.rollback()
        return {"items": [], "total": 0, "page": page, "page_size": page_size}


@router.patch("/reports/{report_id}", response_model=AdminReportOut)
def update_report(
    report_id: int,
    payload: AdminReportActionRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    try:
        if not inspect(db.bind).has_table("transaction_disputes"):
            raise HTTPException(status_code=503, detail="Reports table is not ready yet")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=503, detail="Reports table is not ready yet")

    report = db.query(TransactionDispute).filter(TransactionDispute.id == report_id).first()
    if not report:
        raise HTTPException(status_code=404, detail="Report not found")

    status_raw = (payload.status or "").strip().lower()
    note_raw = (payload.admin_note or "").strip()
    if not status_raw and not note_raw:
        raise HTTPException(status_code=400, detail="Nothing to update")

    if status_raw:
        allowed = {DisputeStatus.OPEN.value, DisputeStatus.RESOLVED.value, DisputeStatus.REJECTED.value}
        if status_raw not in allowed:
            raise HTTPException(status_code=400, detail="Invalid report status")
        next_status = DisputeStatus(status_raw)
        report.status = next_status
        if next_status == DisputeStatus.OPEN:
            report.resolved_at = None
            report.resolved_by = None
        else:
            report.resolved_at = _utcnow()
            report.resolved_by = admin.email

    if payload.admin_note is not None:
        report.admin_note = note_raw or None

    db.commit()
    db.refresh(report)

    user = db.query(User).filter(User.id == report.user_id).first()
    return {
        "id": report.id,
        "created_at": report.created_at,
        "user_id": report.user_id,
        "user_email": user.email if user else "",
        "transaction_reference": report.transaction_reference,
        "tx_type": report.tx_type,
        "category": report.category,
        "reason": report.reason,
        "status": report.status.value if hasattr(report.status, "value") else str(report.status),
        "admin_note": report.admin_note,
        "resolved_at": report.resolved_at,
    }


@router.post("/fund-wallet")

def fund_user_wallet(payload: FundUserWalletRequest, admin=Depends(require_admin), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == payload.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    wallet = get_or_create_wallet(db, user.id)
    
    if payload.amount < 0 and wallet.balance + payload.amount < 0:
        raise HTTPException(status_code=400, detail="Adjustment would result in negative balance")
        
    import uuid
    ref = f"ADMIN_{user.id}_{uuid.uuid4().hex[:8]}"
    credit_wallet(db, wallet, payload.amount, ref, payload.description)
    return {"status": "ok"}


@router.post("/pricing")

def update_pricing(payload: PricingRuleUpdate, admin=Depends(require_admin), db: Session = Depends(get_db)):
    raw_role = (payload.role or "").strip().lower()
    if raw_role not in {"user", "reseller"}:
        raise HTTPException(status_code=400, detail="Invalid role")
    role = PricingRole.USER if raw_role == "user" else PricingRole.RESELLER
    network = (payload.network or "").strip().lower()
    tx_type = (payload.tx_type or "").strip().lower()
    provider = (payload.provider or "").strip().lower()

    if tx_type and tx_type != "data":
        if tx_type not in {"airtime", "cable", "electricity", "exam"}:
            raise HTTPException(status_code=400, detail="Invalid tx_type")
        if not provider and network:
            provider = network
        if not provider:
            raise HTTPException(status_code=400, detail="Provider is required")
        network = build_service_pricing_key(tx_type, provider)
    else:
        if not network:
            raise HTTPException(status_code=400, detail="Network is required")

    rule = db.query(PricingRule).filter(PricingRule.network == network, PricingRule.role == role).first()
    margin_type_raw = str(getattr(payload, "margin_type", None) or "fixed").strip().lower()
    if margin_type_raw not in ("fixed", "percentage"):
        margin_type_raw = "fixed"
    if not rule:
        rule = PricingRule(network=network, role=role, margin=payload.margin, margin_type=margin_type_raw)
        db.add(rule)
    else:
        rule.margin = payload.margin
        rule.margin_type = margin_type_raw
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="pricing_rule_update",
        target=network,
        details={"role": role.value, "margin": float(payload.margin), "margin_type": margin_type_raw},
    )
    db.add(audit_log)
    db.commit()

    # Clear pricing cache
    keys_to_delete = [k for k in _GENERIC_CACHE.keys() if k.startswith("get_pricing_rules")]
    for k in keys_to_delete:
        _GENERIC_CACHE.pop(k, None)
        
    # Invalidate data plans cache if data pricing changed
    if tx_type == "data":
        _invalidate_plans_cache()

    return {"status": "ok", "network": network}


@router.get("/pricing", response_model=PricingRulesResponse)
@cache_endpoint(ttl_seconds=60)
def get_pricing_rules(admin=Depends(require_admin), db: Session = Depends(get_db)):
    rows = db.query(PricingRule).order_by(PricingRule.network.asc(), PricingRule.role.asc()).all()
    items = []
    for row in rows:
        parsed = parse_pricing_key(row.network)
        items.append(
            {
                "id": row.id,
                "network": row.network,
                "tx_type": parsed["tx_type"],
                "provider": parsed.get("provider"),
                "role": row.role.value if hasattr(row.role, "value") else str(row.role),
                "margin": row.margin,
                "margin_type": str(getattr(row, "margin_type", None) or "fixed"),
                "kind": parsed["kind"],
            }
        )
    return {"items": items}


@router.post("/users/{user_id}/suspend")

def suspend_user(user_id: int, admin=Depends(require_admin), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.is_active = False
    db.commit()
    return {"status": "suspended"}


@router.post("/users/{user_id}/activate")
def activate_user(user_id: int, admin=Depends(require_admin), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    user.is_active = True
    db.commit()
    return {"status": "active"}


@router.post("/users/{user_id}/reset-pin")
def reset_user_pin(user_id: int, admin=Depends(require_admin), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.role == UserRole.ADMIN and user.id != admin.id:
        raise HTTPException(status_code=403, detail="Cannot reset PIN for another admin account")
    user.pin_hash = None
    user.pin_set_at = None
    user.pin_failed_attempts = 0
    user.pin_locked_until = None
    user.pin_reset_token_hash = None
    user.pin_reset_token_expires_at = None
    db.add(
        AdminAuditLog(
            admin_email=admin.email,
            action="user_reset_pin",
            target=str(user_id),
            details={"email": user.email},
        )
    )
    db.commit()
    return {"status": "success", "message": f"Transaction PIN cleared for {user.email}"}


@router.post("/users/{user_id}/set-pin")
def set_user_pin(user_id: int, payload: dict = Body(...), admin=Depends(require_admin), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.role == UserRole.ADMIN and user.id != admin.id:
        raise HTTPException(status_code=403, detail="Cannot set PIN for another admin account")
    pin = "".join(ch for ch in str(payload.get("pin") or "") if ch.isdigit())
    if len(pin) != 4:
        raise HTTPException(status_code=400, detail="PIN must be exactly 4 digits")
    from app.services.transaction_pin import set_pin
    set_pin(user, pin)
    db.add(
        AdminAuditLog(
            admin_email=admin.email,
            action="user_set_pin",
            target=str(user_id),
            details={"email": user.email},
        )
    )
    db.commit()
    return {"status": "success", "message": f"Transaction PIN updated for {user.email}"}


@router.post("/users/{user_id}/reset-password")
@router.post("/users/{user_id}/set-password")
def reset_user_password(
    user_id: int,
    payload: Optional[dict] = Body(default=None),
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.role == UserRole.ADMIN and user.id != admin.id:
        raise HTTPException(status_code=403, detail="Cannot reset password for another admin account")

    body = payload or {}
    raw_password = str(body.get("new_password") or body.get("password") or "").strip()
    generated = False
    if not raw_password:
        # Generate a 12-character temporary password using unambiguous URL-safe characters
        raw_password = secrets.token_urlsafe(9)
        generated = True
    else:
        if len(raw_password) < 6:
            raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
        if len(raw_password.encode("utf-8")) > 72:
            raise HTTPException(status_code=400, detail="Password too long (max 72 bytes)")

    user.hashed_password = hash_password(raw_password)
    user.reset_token = None
    user.reset_token_expires_at = None
    db.add(
        AdminAuditLog(
            admin_email=admin.email,
            action="user_reset_password",
            target=str(user_id),
            details={"email": user.email, "generated": generated},
        )
    )
    db.commit()

    resp = {
        "status": "success",
        "message": f"Password updated for {user.email}",
    }
    if generated:
        resp["temporary_password"] = raw_password
    return resp


@router.delete("/users/{user_id:int}")
def delete_user(user_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Suffix email and phone to allow future registration with same credentials
    suffix = f"_deleted_{int(datetime.now(timezone.utc).timestamp())}"
    
    if user.email:
        user.email = f"{user.email}{suffix}"
    if user.phone_number:
        user.phone_number = f"{user.phone_number}{suffix}"

    user.is_active = False
    user.reset_token = None
    user.verification_token = None
    
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="user_delete",
        target=str(user_id),
        details={"email_before": user.email.replace(suffix, ""), "id": user_id},
    )
    db.add(audit_log)
    db.commit()
    return {"status": "ok", "message": "User deleted successfully"}


import uuid

@router.post("/wallets/adjust")
def adjust_user_wallet(
    payload: AdjustWalletRequest, admin=Depends(require_admin), db: Session = Depends(get_db)
):
    if payload.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    
    wallet = get_or_create_wallet(db, payload.user_id)
    if not wallet:
        raise HTTPException(status_code=404, detail="User wallet not found")
    
    tx_ref = f"ADMIN_ADJUST_{uuid.uuid4().hex[:8].upper()}"

    if payload.action == "credit":
        credit_wallet(db, wallet, payload.amount, tx_ref, f"Admin credit: {payload.reason}")
        tx = Transaction(
            user_id=payload.user_id,
            reference=tx_ref,
            amount=payload.amount,
            status=TransactionStatus.SUCCESS,
            tx_type=TransactionType.WALLET_FUND,
            provider="Admin",
            failure_reason="Admin Credit"
        )
        db.add(tx)
    elif payload.action == "debit":
        if wallet.balance < payload.amount:
            raise HTTPException(status_code=400, detail="Insufficient balance for debit")
        debit_wallet(db, wallet, payload.amount, tx_ref, f"Admin debit: {payload.reason}")
        tx = Transaction(
            user_id=payload.user_id,
            reference=tx_ref,
            amount=payload.amount,
            status=TransactionStatus.SUCCESS,
            tx_type=TransactionType.WALLET_FUND,
            provider="Admin",
            failure_reason="Admin Debit"
        )
        db.add(tx)
    else:
        raise HTTPException(status_code=400, detail="Invalid action")
    
    db.commit()
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action=f"wallet_adjust_{payload.action}",
        target=str(payload.user_id),
        details={"amount": float(payload.amount), "reason": payload.reason}
    )
    db.add(audit_log)
    db.commit()
    return {"status": "ok", "new_balance": float(wallet.balance or 0.0)}


@router.get("/services/toggles", response_model=list[ServiceToggleOut])
@cache_endpoint(ttl_seconds=60)
def list_service_toggles(admin=Depends(require_admin), db: Session = Depends(get_db)):
    toggles = db.query(ServiceToggle).all()
    return toggles


@router.patch("/services/toggles/{service_name}", response_model=ServiceToggleOut)
def update_service_toggle(
    service_name: str, payload: ServiceToggleUpdate, admin=Depends(require_admin), db: Session = Depends(get_db)
):
    toggle = db.query(ServiceToggle).filter(ServiceToggle.service_name == service_name).first()
    if not toggle:
        toggle = ServiceToggle(service_name=service_name, is_active=payload.is_active)
        db.add(toggle)
    else:
        toggle.is_active = payload.is_active
        
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="service_toggle_update",
        target=service_name,
        details={"is_active": payload.is_active}
    )
    db.add(audit_log)
    db.commit()
    db.refresh(toggle)
    return toggle
import re

def _parse_size_mb(size_str: str) -> float:
    if not size_str:
        return 0.0
    s = str(size_str).upper()
    match = re.search(r"([\d\.]+)\s*(MB|GB|TB)", s)
    if not match:
        return 0.0
    val = float(match.group(1))
    unit = match.group(2)
    if unit == "GB":
        return val * 1024
    if unit == "TB":
        return val * 1024 * 1024
    return val

@router.get("/data-plans")
def get_data_plans(admin=Depends(require_admin), db: Session = Depends(get_db)):
    plans = db.query(DataPlan).all()
    plans.sort(key=lambda p: (
        not p.is_active,
        p.network or "",
        _parse_size_mb(p.data_size)
    ))
    result = []
    for p in plans:
        result.append({
            "id": p.id,
            "network": p.network,
            "plan_code": p.plan_code,
            "plan_name": p.plan_name,
            "data_size": p.data_size,
            "validity": p.validity,
            "base_price": float(p.base_price),
            "display_price": float(p.display_price) if p.display_price is not None else None,
            "agent_price": float(p.agent_price) if p.agent_price is not None else None,
            "api_price": float(p.api_price) if getattr(p, "api_price", None) is not None else None,
            "is_active": p.is_active,
            "provider": p.provider,
            "provider_plan_id": p.provider_plan_id,
            "created_at": p.created_at,
            "updated_at": p.updated_at,
            "promo_active": bool(getattr(p, "promo_active", False)),
            "promo_old_price": float(p.promo_old_price) if getattr(p, "promo_old_price", None) is not None else None,
            "promo_label": getattr(p, "promo_label", None),
            "cashback_amount": float(p.cashback_amount) if getattr(p, "cashback_amount", None) is not None else None,
            "cashback_label": getattr(p, "cashback_label", None),
            "fallback_provider": getattr(p, "fallback_provider", None),
            "fallback_provider_plan_id": getattr(p, "fallback_provider_plan_id", None),
            "data_type": getattr(p, "data_type", None),
            "dispatch_count": int(getattr(p, "dispatch_count", 1) or 1),
            "dispatch_plan_id": getattr(p, "dispatch_plan_id", None),
        })
    return result


@router.patch("/data-plans/{plan_id}")
def update_data_plan(
    plan_id: int, payload: DataPlanUpdate, admin: User = Depends(require_admin), db: Session = Depends(get_db)
):
    plan = db.query(DataPlan).filter(DataPlan.id == plan_id).first()
    if not plan:
        raise HTTPException(status_code=404, detail="Data plan not found")

    changes: dict = {}

    if payload.plan_name is not None:
        plan.plan_name = payload.plan_name
        changes["plan_name"] = payload.plan_name

    if payload.data_size is not None:
        plan.data_size = payload.data_size
        changes["data_size"] = payload.data_size

    if payload.validity is not None:
        plan.validity = payload.validity
        changes["validity"] = payload.validity

    if payload.base_price is not None:
        plan.base_price = payload.base_price
        changes["base_price"] = float(payload.base_price)

    if payload.is_active is not None and payload.is_active != plan.is_active:
        plan.is_active = payload.is_active
        changes["is_active"] = payload.is_active

    if payload.clear_data_type:
        if plan.data_type is not None:
            plan.data_type = None
            changes["data_type"] = None
    elif payload.data_type is not None:
        plan.data_type = payload.data_type
        changes["data_type"] = payload.data_type

    if payload.clear_display_price:
        if plan.display_price is not None:
            plan.display_price = None
            changes["display_price"] = None
    elif payload.display_price is not None:
        if payload.display_price < 0:
            raise HTTPException(status_code=400, detail="display_price must be >= 0")
        plan.display_price = payload.display_price
        changes["display_price"] = float(payload.display_price)

    if payload.clear_agent_price:
        if plan.agent_price is not None:
            plan.agent_price = None
            changes["agent_price"] = None
    elif payload.agent_price is not None:
        if payload.agent_price < 0:
            raise HTTPException(status_code=400, detail="agent_price must be >= 0")
        plan.agent_price = payload.agent_price
        changes["agent_price"] = float(payload.agent_price)

    if payload.clear_api_price:
        if plan.api_price is not None:
            plan.api_price = None
            changes["api_price"] = None
    elif payload.api_price is not None:
        if payload.api_price < 0:
            raise HTTPException(status_code=400, detail="api_price must be >= 0")
        plan.api_price = payload.api_price
        changes["api_price"] = float(payload.api_price)

    # Promo / marketing field updates
    if payload.promo_active is not None:
        plan.promo_active = payload.promo_active
        changes["promo_active"] = payload.promo_active

    if payload.clear_promo_old_price:
        if plan.promo_old_price is not None:
            plan.promo_old_price = None
            changes["promo_old_price"] = None
    elif payload.promo_old_price is not None:
        plan.promo_old_price = payload.promo_old_price
        changes["promo_old_price"] = float(payload.promo_old_price)

    if payload.clear_promo_label:
        if plan.promo_label is not None:
            plan.promo_label = None
            changes["promo_label"] = None
    elif payload.promo_label is not None:
        plan.promo_label = payload.promo_label
        changes["promo_label"] = payload.promo_label

    if payload.clear_cashback_amount:
        if plan.cashback_amount is not None:
            plan.cashback_amount = None
            changes["cashback_amount"] = None
    elif payload.cashback_amount is not None:
        plan.cashback_amount = payload.cashback_amount
        changes["cashback_amount"] = float(payload.cashback_amount)

    if payload.clear_cashback_label:
        if plan.cashback_label is not None:
            plan.cashback_label = None
            changes["cashback_label"] = None
    elif payload.cashback_label is not None:
        plan.cashback_label = payload.cashback_label
        changes["cashback_label"] = payload.cashback_label

    if payload.provider is not None and payload.provider.strip():
        clean_provider = payload.provider.strip().lower()
        plan.provider = clean_provider
        changes["provider"] = clean_provider

    if payload.provider_plan_id is not None and payload.provider_plan_id.strip():
        clean_provider_plan_id = payload.provider_plan_id.strip()
        plan.provider_plan_id = clean_provider_plan_id
        changes["provider_plan_id"] = clean_provider_plan_id

    if payload.clear_fallback_provider:
        if plan.fallback_provider is not None:
            plan.fallback_provider = None
            changes["fallback_provider"] = None
    elif payload.fallback_provider is not None:
        plan.fallback_provider = payload.fallback_provider
        changes["fallback_provider"] = payload.fallback_provider

    if payload.clear_fallback_provider_plan_id:
        if plan.fallback_provider_plan_id is not None:
            plan.fallback_provider_plan_id = None
            changes["fallback_provider_plan_id"] = None
    elif payload.fallback_provider_plan_id is not None:
        plan.fallback_provider_plan_id = payload.fallback_provider_plan_id
        changes["fallback_provider_plan_id"] = payload.fallback_provider_plan_id

    if payload.clear_data_type:
        if plan.data_type is not None:
            plan.data_type = None
            changes["data_type"] = None
    elif payload.data_type is not None:
        plan.data_type = payload.data_type
        changes["data_type"] = payload.data_type

    # Multi-dispatch / Bundle Splitting
    if payload.dispatch_count is not None:
        if payload.dispatch_count < 1:
            raise HTTPException(status_code=400, detail="dispatch_count must be at least 1")
        plan.dispatch_count = payload.dispatch_count
        changes["dispatch_count"] = payload.dispatch_count

    if payload.clear_dispatch_plan_id:
        if plan.dispatch_plan_id is not None:
            plan.dispatch_plan_id = None
            changes["dispatch_plan_id"] = None
    elif payload.dispatch_plan_id is not None:
        plan.dispatch_plan_id = payload.dispatch_plan_id
        changes["dispatch_plan_id"] = payload.dispatch_plan_id

    if not changes:
        return {
            "status": "no_change",
            "id": plan.id,
            "is_active": plan.is_active,
            "display_price": float(plan.display_price) if plan.display_price is not None else None,
            "agent_price": float(plan.agent_price) if plan.agent_price is not None else None,
            "plan_name": plan.plan_name,
            "promo_active": plan.promo_active,
        }

    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="data_plan_update",
        target=str(plan_id),
        details={"plan_code": plan.plan_code, "network": plan.network, **changes},
    )
    db.add(audit_log)
    db.commit()
    _invalidate_plans_cache()
    return {
        "status": "ok",
        "id": plan.id,
        "is_active": plan.is_active,
        "display_price": float(plan.display_price) if plan.display_price is not None else None,
        "promo_active": plan.promo_active,
    }


@router.get("/referrals", response_model=AdminReferralsResponse)
@cache_endpoint(ttl_seconds=15)
def list_referrals(
    page: int = 1, page_size: int = 50, admin=Depends(require_admin), db: Session = Depends(get_db)
):
    query = db.query(Referral)
    total = query.count()
    items = query.order_by(Referral.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size
    }


@router.get("/audit-logs", response_model=AdminAuditLogsResponse)
@cache_endpoint(ttl_seconds=15)
def get_audit_logs(
    page: int = 1,
    page_size: int = 50,
    reference: Optional[str] = None,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    query = db.query(AdminAuditLog)
    if reference:
        query = query.filter(AdminAuditLog.target == reference.strip())
    total = query.count()
    items = []
    for log in query.order_by(AdminAuditLog.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all():
        items.append({
            "id": log.id,
            "admin_email": log.admin_email,
            "action": log.action,
            "target": log.target,
            "details": log.details,
            "created_at": log.created_at,
        })
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size
    }

@router.post("/data-plans/delete-autosynced")
def delete_autosynced_data_plans(
    scope: str = Query("autosynced", description="Scope: 'autosynced', 'all', or provider name"),
    admin: User = Depends(require_admin), 
    db: Session = Depends(get_db)
):
    """
    Deletes autosynced data plans (from amigo, autosync, clubkonnect, unknown, or legacy codes)
    or all data plans if scope='all', while leaving manually added plans intact by default.
    """
    plans = db.query(DataPlan).all()
    deleted = 0
    scope_lower = (scope or "autosynced").strip().lower()
    
    for plan in plans:
        code = str(plan.plan_code or "").strip().lower()
        colons = code.count(":")
        provider = str(plan.provider or "").strip().lower()
        
        name = str(plan.plan_name or "").strip().lower()
        should_delete = False
        if scope_lower == "all":
            should_delete = True
        elif scope_lower == "autosynced":
            if (
                colons < 2
                or not provider
                or provider in ("unknown", "amigo", "autosync", "clubkonnect")
                or code.startswith(("amigo:", "autosync:", "clubkonnect:", "legacy:"))
                or (provider == "smeplug" and ("talk more" in name or "20min" in name or "30min" in name or "min" in name or str(plan.data_size or "").strip() in ("—", "-", "")))
            ):
                should_delete = True
        else:
            # Delete plans for a specific provider
            if provider == scope_lower or code.startswith(f"{scope_lower}:"):
                should_delete = True
                
        if should_delete:
            db.delete(plan)
            deleted += 1

    db.commit()

    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="data_plans_delete_autosynced",
        target=scope_lower,
        details={"deleted_count": deleted, "scope": scope_lower},
    )
    db.add(audit_log)
    db.commit()

    try:
        _invalidate_plans_cache()
    except Exception:
        pass
        
    return {
        "status": "ok",
        "deleted_count": deleted,
        "message": f"Successfully deleted {deleted} data plan(s) (scope: {scope_lower})."
    }


@router.post("/data-plans/clean-legacy")
def clean_legacy_data_plans(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """
    Deletes legacy data plans and autosynced plans (amigo, autosync, clubkonnect, unknown).
    """
    return delete_autosynced_data_plans(scope="autosynced", admin=admin, db=db)


@router.delete("/data-plans/by-network/{network}")
def delete_plans_by_network(
    network: str,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Deletes all data plans for a particular network (e.g., mtn, airtel, glo, 9mobile).
    """
    clean_network = network.strip().lower()
    plans = db.query(DataPlan).filter(func.lower(DataPlan.network) == clean_network).all()
    deleted = len(plans)
    for p in plans:
        db.delete(p)
    db.commit()

    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="data_plans_delete_by_network",
        target=clean_network,
        details={"deleted_count": deleted, "network": clean_network},
    )
    db.add(audit_log)
    db.commit()

    try:
        _invalidate_plans_cache()
    except Exception:
        pass
        
    return {
        "status": "ok",
        "deleted_count": deleted,
        "network": clean_network.upper(),
        "message": f"Successfully deleted all {deleted} {clean_network.upper()} data plan(s)!"
    }


@router.post("/data-plans")
def create_data_plan(payload: DataPlanUpdate, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """
    Manually create a new data plan.
    """
    # Reuse DataPlanUpdate but we need to ensure required fields for creation are present
    if not payload.network or not payload.plan_code or not payload.plan_name:
        raise HTTPException(status_code=400, detail="Network, plan_code, and plan_name are required.")
    
    # Check if plan_code already exists
    existing = db.query(DataPlan).filter(DataPlan.plan_code == payload.plan_code).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Plan code {payload.plan_code} already exists.")

    plan = DataPlan(
        network=payload.network,
        plan_code=payload.plan_code,
        plan_name=payload.plan_name,
        data_size=payload.data_size or "—",
        validity=payload.validity or "30 Days",
        base_price=payload.base_price or Decimal("0"),
        display_price=payload.display_price,
        agent_price=payload.agent_price,
        api_price=payload.api_price,
        is_active=payload.is_active if payload.is_active is not None else True,
        provider=payload.provider,
        provider_plan_id=payload.provider_plan_id,
        fallback_provider=payload.fallback_provider if payload.fallback_provider != 'none' else None,
        fallback_provider_plan_id=payload.fallback_provider_plan_id,
        data_type=payload.data_type,
        promo_active=payload.promo_active if payload.promo_active is not None else False,
        promo_old_price=payload.promo_old_price,
        promo_label=payload.promo_label,
        cashback_amount=payload.cashback_amount,
        cashback_label=payload.cashback_label,
        dispatch_count=payload.dispatch_count if payload.dispatch_count is not None and payload.dispatch_count >= 1 else 1,
        dispatch_plan_id=payload.dispatch_plan_id
    )
    db.add(plan)
    db.commit()
    db.refresh(plan)
    
    try:
        _invalidate_plans_cache()
    except Exception:
        pass
        
    return plan


@router.delete("/data-plans/{plan_id}")
def delete_data_plan(
    plan_id: int, admin: User = Depends(require_admin), db: Session = Depends(get_db)
):
    """
    Manually delete a specific data plan.
    """
    plan = db.query(DataPlan).filter(DataPlan.id == plan_id).first()
    if not plan:
        raise HTTPException(status_code=404, detail="Data plan not found")

    plan_code = plan.plan_code
    db.delete(plan)

    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="data_plan_delete",
        target=str(plan_id),
        details={"plan_code": plan_code, "network": plan.network},
    )
    db.add(audit_log)
    db.commit()

    try:
        _invalidate_plans_cache()
    except Exception:
        pass

    return {"status": "ok", "message": f"Data plan {plan_code} successfully deleted."}


@router.post("/users/reset-virtual-accounts")
def admin_reset_virtual_accounts(
    email: str = Query(..., description="Email address of the user to reset accounts for"),
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    from app.models.virtual_account import VirtualAccount, VirtualAccountProvider
    user = db.query(User).filter(User.email == email.strip().lower()).first()
    if not user:
        raise HTTPException(status_code=404, detail=f"User with email {email} not found.")
        
    deleted = db.query(VirtualAccount).filter(
        VirtualAccount.user_id == user.id,
        VirtualAccount.provider == VirtualAccountProvider.MONNIFY
    ).delete()
    db.commit()
    
    return {"status": "ok", "message": f"Successfully deleted {deleted} cached virtual accounts for {email}."}


class UpdateUserRoleRequest(BaseModel):
    user_id: int
    role: str


@router.post("/users/update-role")
def update_user_role(
    payload: UpdateUserRoleRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Manually upgrade or downgrade a user's role (e.g. from 'user' to 'reseller').
    """
    user_id = payload.user_id
    raw_role = payload.role.strip().lower()
    
    if raw_role not in {"user", "reseller", "customer", "agent", "ambassador", "admin"}:
        raise HTTPException(status_code=400, detail="Invalid role. Must be 'customer', 'agent', 'ambassador', or 'admin'.")
        
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail=f"User with ID {user_id} not found.")
        
    if raw_role in ("reseller", "agent"):
        user.role = UserRole.AGENT
    elif raw_role == "ambassador":
        user.role = UserRole.AMBASSADOR
    elif raw_role == "admin":
        user.role = UserRole.ADMIN
    else:
        user.role = UserRole.CUSTOMER
        
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="user_role_update",
        target=str(user.id),
        details={"email": user.email, "new_role": raw_role},
    )
    db.add(audit_log)
    db.commit()
    db.refresh(user)
    
    return {
        "status": "ok",
        "message": f"User {user.email} role successfully updated to {raw_role}.",
        "user_id": user.id,
        "new_role": raw_role
    }


from app.models.referral import ReferralStatus

@router.post("/referrals/{referral_id}/manual-reward")
def manual_reward_referral(
    referral_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Manually mark a referral as rewarded because the admin has already rewarded them manually.
    Bypasses wallet crediting.
    """
    referral = db.query(Referral).filter(Referral.id == referral_id).first()
    if not referral:
        raise HTTPException(status_code=404, detail="Referral not found")
        
    if referral.status == ReferralStatus.REWARDED:
        raise HTTPException(status_code=400, detail="Referral is already marked as rewarded")

    import uuid
    tx_ref = f"MANUAL_REWARD_{uuid.uuid4().hex[:8].upper()}"
    
    referral.status = ReferralStatus.REWARDED
    referral.rewarded_at = datetime.now(timezone.utc)
    referral.reward_transaction_reference = tx_ref
    
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="referral_manual_reward",
        target=str(referral_id),
        details={"referrer_id": referral.referrer_id, "referred_user_id": referral.referred_user_id, "tx_ref": tx_ref},
    )
    db.add(audit_log)
    db.commit()
    
    return {"status": "ok", "message": "Referral successfully marked as manually rewarded.", "referral_id": referral_id}


@router.post("/referrals/{referral_id}/revoke")
def revoke_referral(
    referral_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Revoke a referral connection. Removes the referrer link from the referred user 
    and deletes/deactivates the referral record to prevent future automatic qualification or reward.
    """
    referral = db.query(Referral).filter(Referral.id == referral_id).first()
    if not referral:
        raise HTTPException(status_code=404, detail="Referral not found")

    # Set referred user's referred_by_id to None
    referred_user = db.query(User).filter(User.id == referral.referred_user_id).first()
    if referred_user:
        referred_user.referred_by_id = None
        
    # Delete the referral record completely
    db.delete(referral)
    
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="referral_revoke",
        target=str(referral_id),
        details={
            "referrer_id": referral.referrer_id,
            "referred_user_id": referral.referred_user_id,
            "message": "Referral record deleted and referred_by_id cleared"
        },
    )
    db.add(audit_log)
    db.commit()
    
    return {"status": "ok", "message": "Referral successfully revoked and connection cleared."}


def _sum_api_data_gb_by_user(
    db: Session,
    user_ids: list[int],
    *,
    exclude_internal: bool = True,
) -> dict[int, float]:
    """Sum delivered data volume (GB) strictly from SUCCESS API DATA transactions (reference LIKE 'DEV_%')."""
    if not user_ids:
        return {}
    from app.services.commissions import parse_size_gb
    from app.models.data_plan import DataPlan

    query = db.query(
        Transaction.user_id,
        Transaction.data_plan_code,
        Transaction.external_reference,
        Transaction.provider_plan_id,
    ).filter(
        Transaction.user_id.in_(user_ids),
        Transaction.reference.like("DEV_%"),
        or_(
            Transaction.tx_type == TransactionType.DATA,
            Transaction.tx_type.in_(["DATA", "data"]),
        ),
        Transaction.status.in_([TransactionStatus.SUCCESS, "SUCCESS", "success"]),
        Transaction.amount > 0,
    )
    if exclude_internal:
        query = query.filter(
            ~func.lower(func.coalesce(Transaction.provider, "")).startswith("sandbox"),
            func.lower(func.coalesce(Transaction.provider, "")).notin_(["mock", "test"]),
            func.lower(func.coalesce(Transaction.provider_plan_id, "")) != "sandbox_test",
        )
    api_data_txs = query.all()

    plan_gb_cache: dict[str, float] = {}
    totals: dict[int, float] = {uid: 0.0 for uid in user_ids}
    for tx_uid, data_plan_code, external_ref, provider_plan_id in api_data_txs:
        gb = 0.0
        for val in (data_plan_code, external_ref, provider_plan_id):
            if val:
                parsed = parse_size_gb(val)
                if parsed > 0:
                    gb = parsed
                    break
        if gb <= 0.0 and data_plan_code:
            code = str(data_plan_code).strip()
            if code in plan_gb_cache:
                gb = plan_gb_cache[code]
            else:
                dp = db.query(DataPlan).filter(DataPlan.plan_code == code).first()
                if not dp and ":" in code:
                    suffix = code.split(":")[-1]
                    dp = db.query(DataPlan).filter(DataPlan.provider_plan_id == suffix).first()
                if dp:
                    gb = parse_size_gb(dp.plan_name) or parse_size_gb(dp.data_size) or 0.0
                plan_gb_cache[code] = gb
        totals[tx_uid] = totals.get(tx_uid, 0.0) + gb
    return totals


@router.get("/developers", response_model=AdminDevelopersResponse)
def list_admin_developers(
    q: Optional[str] = None,
    status: Optional[str] = "all",
    brand: Optional[str] = "all",
    sort_by: Optional[str] = "api_spend_desc",
    activity: Optional[str] = "all",
    exclude_internal: bool = True,
    page: int = 1,
    page_size: int = 50,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    List all API developers/resellers who vend data or use the platform API,
    with their sales volume, data GB delivered, wallet balance, and API credentials.
    """
    import os
    from datetime import datetime, timedelta, timezone
    from app.models.wallet import Wallet

    internal_emails = [
        e.strip().lower()
        for e in (os.getenv("INTERNAL_TEST_EMAILS") or "").split(",")
        if e.strip()
    ]

    # Strictly identify authorized developers who are permitted to vend data
    is_approved_dev = or_(
        User.is_developer == True,
        User.developer_status == "approved",
        User.role == UserRole.RESELLER,
    )

    st = (status or "all").lower().strip()
    if st == "applied":
        conds = [User.developer_status == "applied"]
    elif st == "suspended":
        conds = [User.developer_status == "suspended"]
    elif st in ("approved", "active"):
        conds = [
            is_approved_dev,
            User.developer_status != "suspended",
            User.is_active == True
        ]
    else:
        # Default "all": Strictly authorized and actively permitted developers only
        conds = [
            is_approved_dev,
            User.developer_status != "suspended",
            User.is_active == True
        ]

    if q and q.strip():
        term = f"%{q.strip()}%"
        conds.append(or_(
            User.email.ilike(term),
            User.full_name.ilike(term),
            User.phone_number.ilike(term),
            User.api_public_key.ilike(term)
        ))

    if exclude_internal:
        conds.append(User.role != UserRole.ADMIN)
        conds.append(~func.lower(User.email).like("%@example.com"))
        if internal_emails:
            conds.append(~func.lower(User.email).in_(internal_emails))

    base_query = db.query(User).filter(*conds)
    users = base_query.order_by(User.updated_at.desc(), User.id.desc()).all()

    user_ids = [u.id for u in users]

    # Pre-fetch wallets
    wallets_map = {}
    if user_ids:
        wallets = db.query(Wallet).filter(Wallet.user_id.in_(user_ids)).all()
        for w in wallets:
            wallets_map[w.user_id] = float(w.balance or 0.0)

    # Pre-fetch transaction stats strictly for API-originated orders (DEV_%)
    tx_stats_map = {}
    if user_ids:
        tx_filters = [
            Transaction.user_id.in_(user_ids),
            Transaction.reference.like("DEV_%"),
            Transaction.tx_type.notin_([TransactionType.WALLET_FUND, TransactionType.WALLET_TRANSFER]),
        ]
        if exclude_internal:
            tx_filters.extend([
                ~func.lower(func.coalesce(Transaction.provider, "")).startswith("sandbox"),
                func.lower(func.coalesce(Transaction.provider, "")).notin_(["mock", "test"]),
                func.lower(func.coalesce(Transaction.provider_plan_id, "")) != "sandbox_test",
            ])
        rows = (
            db.query(
                Transaction.user_id,
                func.count(Transaction.id).label("total_orders"),
                func.coalesce(func.sum(case((Transaction.status.in_([TransactionStatus.SUCCESS, "SUCCESS", "success"]), 1), else_=0)), 0).label("success_orders"),
                func.coalesce(func.sum(case((Transaction.status.in_([TransactionStatus.SUCCESS, "SUCCESS", "success"]), Transaction.amount), else_=0)), 0).label("total_spent"),
                func.max(Transaction.created_at).label("last_tx"),
                func.max(case((Transaction.status.in_([TransactionStatus.SUCCESS, "SUCCESS", "success"]), Transaction.created_at), else_=None)).label("last_api_order_at"),
            )
            .filter(*tx_filters)
            .group_by(Transaction.user_id)
            .all()
        )
        for r in rows:
            tx_stats_map[r.user_id] = {
                "total_orders": int(r.total_orders or 0),
                "success_orders": int(r.success_orders or 0),
                "total_spent": float(r.total_spent or 0.0),
                "last_tx": r.last_tx,
                "last_api_order_at": r.last_api_order_at,
            }

    api_gb_map = _sum_api_data_gb_by_user(db, user_ids, exclude_internal=exclude_internal)

    # Pre-fetch last API log timestamp
    api_log_map = {}
    if user_ids:
        log_rows = (
            db.query(ApiLog.user_id, func.max(ApiLog.created_at).label("last_log"))
            .filter(ApiLog.user_id.in_(user_ids))
            .group_by(ApiLog.user_id)
            .all()
        )
        for lr in log_rows:
            api_log_map[lr.user_id] = lr.last_log

    items = []
    for u in users:
        w_bal = wallets_map.get(u.id, 0.0)
        t_stat = tx_stats_map.get(u.id, {
            "total_orders": 0,
            "success_orders": 0,
            "total_spent": 0.0,
            "last_tx": None,
            "last_api_order_at": None,
        })
        last_log = api_log_map.get(u.id)
        candidates = [c for c in [t_stat["last_tx"], last_log, u.updated_at] if c is not None]
        last_act = max(candidates) if candidates else None

        total_gb = api_gb_map.get(u.id, 0.0)

        items.append(
            DeveloperListItem(
                id=u.id,
                full_name=u.full_name,
                email=u.email,
                phone_number=u.phone_number,
                state=u.state,
                brand=u.brand or "meledata",
                role=u.role.value if hasattr(u.role, "value") else str(u.role),
                is_developer=bool(u.is_developer),
                developer_status=str(u.developer_status or ("approved" if u.is_developer else "none")),
                api_public_key=u.api_public_key,
                webhook_url=u.webhook_url,
                has_keys=bool(u.api_public_key and u.api_secret_key_hash),
                wallet_balance=w_bal,
                total_api_orders=t_stat["total_orders"],
                successful_api_orders=t_stat["success_orders"],
                total_api_spent=t_stat["total_spent"],
                total_api_data_gb=round(total_gb, 2),
                last_api_order_at=t_stat.get("last_api_order_at"),
                last_api_activity=last_act,
                created_at=u.created_at,
            )
        )

    # Apply activity filter
    act = (activity or "all").lower().strip()
    if act == "active":
        items = [it for it in items if it.total_api_orders > 0]
    elif act == "zero_orders":
        items = [it for it in items if it.total_api_orders == 0]
    elif act == "funded":
        items = [it for it in items if it.wallet_balance > 0]
    elif act == "dormant_14d":
        dormant_cutoff = datetime.now(timezone.utc) - timedelta(days=14)
        dormant_items = []
        for it in items:
            if it.total_api_orders > 0 and it.last_api_order_at is not None:
                dt = it.last_api_order_at if it.last_api_order_at.tzinfo else it.last_api_order_at.replace(tzinfo=timezone.utc)
                if dt < dormant_cutoff:
                    dormant_items.append(it)
        items = dormant_items

    # Apply sort
    sb = (sort_by or "api_spend_desc").lower().strip()
    if sb == "api_orders_desc":
        items.sort(key=lambda it: (it.total_api_orders, it.total_api_spent), reverse=True)
    elif sb == "api_gb_desc":
        items.sort(key=lambda it: (it.total_api_data_gb, it.total_api_spent), reverse=True)
    elif sb == "wallet_desc":
        items.sort(key=lambda it: (it.wallet_balance, it.total_api_spent), reverse=True)
    elif sb == "last_order_desc":
        items.sort(
            key=lambda it: (
                it.last_api_order_at.replace(tzinfo=timezone.utc).timestamp()
                if it.last_api_order_at
                else 0.0
            ),
            reverse=True,
        )
    else:
        # Default: api_spend_desc
        items.sort(key=lambda it: (it.total_api_spent, it.total_api_orders), reverse=True)

    total = len(items)
    start_idx = max(0, (page - 1) * page_size)
    items = items[start_idx : start_idx + page_size]

    # Summary metrics across all legitimate developer accounts (approved, applied, suspended)
    all_devs_query = db.query(User).filter(
        or_(
            User.is_developer == True,
            User.developer_status.in_(["approved", "applied", "suspended"]),
            User.role == UserRole.RESELLER,
        )
    )
    if exclude_internal:
        all_devs_query = all_devs_query.filter(
            User.role != UserRole.ADMIN,
            ~func.lower(User.email).like("%@example.com"),
        )
        if internal_emails:
            all_devs_query = all_devs_query.filter(~func.lower(User.email).in_(internal_emails))
    if brand and brand != "all":
        all_devs_query = all_devs_query.filter(User.brand == brand)

    all_dev_users = all_devs_query.all()

    active_dev_users = [
        d for d in all_dev_users
        if (d.is_developer or d.developer_status == "approved" or d.role == UserRole.RESELLER)
        and d.developer_status != "suspended"
        and d.is_active
    ]
    suspended_dev_users = [d for d in all_dev_users if d.developer_status == "suspended"]
    applied_dev_users = [d for d in all_dev_users if d.developer_status == "applied"]

    total_devs = len(active_dev_users)
    active_devs = len(active_dev_users)
    suspended_devs = len(suspended_dev_users)
    applied_devs = len(applied_dev_users)

    all_dev_ids = [d.id for d in active_dev_users]

    total_vol_spent = 0.0
    total_gb_all = 0.0
    total_api_requests = 0

    if all_dev_ids:
        vol_filters = [
            Transaction.user_id.in_(all_dev_ids),
            Transaction.reference.like("DEV_%"),
            Transaction.tx_type.notin_([TransactionType.WALLET_FUND, TransactionType.WALLET_TRANSFER]),
            Transaction.status.in_([TransactionStatus.SUCCESS, "SUCCESS", "success"]),
        ]
        if exclude_internal:
            vol_filters.extend([
                ~func.lower(func.coalesce(Transaction.provider, "")).startswith("sandbox"),
                func.lower(func.coalesce(Transaction.provider, "")).notin_(["mock", "test"]),
                func.lower(func.coalesce(Transaction.provider_plan_id, "")) != "sandbox_test",
            ])
        vol = (
            db.query(func.coalesce(func.sum(Transaction.amount), 0))
            .filter(*vol_filters)
            .scalar()
        )
        total_vol_spent = float(vol or 0.0)

        all_gb_map = _sum_api_data_gb_by_user(db, all_dev_ids, exclude_internal=exclude_internal)
        total_gb_all = round(sum(all_gb_map.values()), 2)

        reqs = db.query(func.count(ApiLog.id)).filter(ApiLog.user_id.in_(all_dev_ids)).scalar()
        total_api_requests = int(reqs or 0)

    summary = DevelopersSummary(
        total_developers=total_devs,
        active_developers=active_devs,
        suspended_developers=suspended_devs,
        applied_developers=applied_devs,
        total_api_volume_spent=total_vol_spent,
        total_api_data_gb=total_gb_all,
        total_api_requests_count=total_api_requests,
    )

    return AdminDevelopersResponse(
        items=items,
        total=total,
        page=page,
        page_size=page_size,
        summary=summary,
    )


@router.get("/developers/applications")
def list_developer_applications(
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    List all user developer applications.
    """
    users = db.query(User).filter(User.developer_status == "applied").all()
    return [{
        "id": u.id,
        "email": u.email,
        "full_name": u.full_name,
        "developer_status": u.developer_status,
        "is_developer": u.is_developer
    } for u in users]


@router.post("/developers/{user_id}/approve")
def approve_developer_application(
    user_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Approve a developer application and give developer access. Auto-generates key pair if missing.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    user.developer_status = "approved"
    user.is_developer = True
    
    sec_plain = None
    if not user.api_public_key or not user.api_secret_key_hash:
        from app.api.v1.endpoints.developer import generate_key_pair
        pub, sec_plain, sec_hash = generate_key_pair()
        user.api_public_key = pub
        user.api_secret_key_hash = sec_hash

    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="developer_approve",
        target=str(user_id),
        details={"email": user.email, "message": "Developer application approved"}
    )
    db.add(audit_log)
    db.commit()
    db.refresh(user)
    return {
        "status": "ok",
        "message": "Developer successfully approved.",
        "api_public_key": user.api_public_key,
        "api_secret_key": sec_plain
    }


@router.post("/developers/{user_id}/suspend")
def suspend_developer_access(
    user_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Suspend developer access.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    user.developer_status = "suspended"
    user.is_developer = False
    
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="developer_suspend",
        target=str(user_id),
        details={"email": user.email, "message": "Developer access suspended"}
    )
    db.add(audit_log)
    db.commit()
    return {"status": "ok", "message": "Developer successfully suspended."}


@router.post("/developers/{user_id}/reset-keys", response_model=DeveloperKeyResetResponse)
def reset_developer_keys(
    user_id: int,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Regenerate API keys for a developer and return the new public and secret keys.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    from app.api.v1.endpoints.developer import generate_key_pair
    pub, sec_plain, sec_hash = generate_key_pair()
    user.api_public_key = pub
    user.api_secret_key_hash = sec_hash

    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="developer_reset_keys",
        target=str(user_id),
        details={"email": user.email, "message": "Regenerated API key pair"}
    )
    db.add(audit_log)
    db.commit()
    db.refresh(user)

    return {
        "user_id": user.id,
        "api_public_key": pub,
        "api_secret_key": sec_plain
    }


@router.put("/developers/{user_id}/webhook")
def update_developer_webhook(
    user_id: int,
    payload: DeveloperWebhookUpdate,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Update or configure developer webhook URL for instant delivery notifications.
    """
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.webhook_url = payload.webhook_url.strip() if payload.webhook_url else None

    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="developer_update_webhook",
        target=str(user_id),
        details={"email": user.email, "webhook_url": user.webhook_url}
    )
    db.add(audit_log)
    db.commit()
    return {"status": "ok", "webhook_url": user.webhook_url}


@router.post("/developers/register")
def register_developer(
    payload: DeveloperRegisterRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db)
):
    """
    Register or upgrade an existing user to an API developer with immediate approved status and key pair.
    """
    user = db.query(User).filter(User.id == payload.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    user.is_developer = True
    user.developer_status = "approved"

    sec_plain = None
    if not user.api_public_key or not user.api_secret_key_hash:
        from app.api.v1.endpoints.developer import generate_key_pair
        pub, sec_plain, sec_hash = generate_key_pair()
        user.api_public_key = pub
        user.api_secret_key_hash = sec_hash

    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="developer_register",
        target=str(user.id),
        details={"email": user.email, "message": "Upgraded user to API developer"}
    )
    db.add(audit_log)
    db.commit()
    db.refresh(user)

    return {
        "status": "ok",
        "user_id": user.id,
        "email": user.email,
        "full_name": user.full_name,
        "api_public_key": user.api_public_key,
        "api_secret_key": sec_plain
    }



@router.get("/provider-balances")
def get_provider_balances(admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """
    Get current balances of all API providers configured to display on the dashboard.
    """
    results, providers = check_provider_balances_detailed(db)
    return {"status": "ok", "balances": results, "providers": providers}


@router.post("/system/trigger-balance-checks")
def trigger_balance_checks(db: Session = Depends(get_db)):
    """
    Cron endpoint to periodically check balances.
    """
    results, providers = check_provider_balances_detailed(db)
    return {"status": "ok", "balances": results, "providers": providers}


@router.post("/system/trigger-daily-report")
def trigger_daily_report(db: Session = Depends(get_db)):
    """
    Cron endpoint to generate and email daily report.
    """
    from app.services.reports import generate_daily_report
    results = generate_daily_report(db)
    return {"status": "ok", "report": results}




from app.models.agent import AgentStat

@router.get("/agents", response_model=AdminAgentsResponse)
def list_agents(
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    query = db.query(User).filter(User.role == UserRole.AGENT)
    total = query.count()
    users = query.order_by(User.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()

    items = []
    for user in users:
        wallet = get_or_create_wallet(db, user.id)
        stat = db.query(AgentStat).filter(AgentStat.agent_id == user.id).first()
        cum_mb = stat.total_data_mb if stat else 0
        
        items.append({
            "id": user.id,
            "name": user.full_name or "Unknown",
            "email": user.email,
            "phone": user.phone_number,
            "wallet_balance": wallet.balance,
            "cumulative_sales_gb": Decimal(cum_mb) / Decimal(1024),
            "upgraded_at": user.updated_at,
        })

    return AdminAgentsResponse(items=items, total=total, page=page, page_size=page_size)


@router.get("/ambassadors", response_model=AdminAmbassadorsResponse)
def list_ambassadors(
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    query = db.query(User).filter(User.role == UserRole.AMBASSADOR)
    total = query.count()
    ambassadors = query.order_by(User.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()

    items = []
    for amb in ambassadors:
        referrals = db.query(Referral).filter(Referral.referrer_id == amb.id).all()
        
        vendors = []
        for ref in referrals:
            vendor = db.query(User).filter(User.id == ref.referred_id).first()
            if vendor:
                vendors.append({
                    "vendor_id": vendor.id,
                    "vendor_name": vendor.full_name or "Unknown",
                    "vendor_email": vendor.email,
                    "initial_deposit_amount": ref.first_deposit_amount,
                    "is_ten_percent_paid": ref.is_ten_percent_paid,
                    "accumulated_gb": Decimal(ref.accumulated_mb) / Decimal(1024),
                    "is_50gb_milestone_reached": ref.is_50gb_milestone_reached,
                    "is_milestone_bonus_paid": ref.is_milestone_bonus_paid,
                })
        
        items.append({
            "id": amb.id,
            "name": amb.full_name or "Unknown",
            "email": amb.email,
            "phone": amb.phone_number,
            "referral_code": amb.referral_code,
            "total_vendors_onboarded": len(vendors),
            "vendors": vendors
        })

    return AdminAmbassadorsResponse(items=items, total=total, page=page, page_size=page_size)


@router.post("/users/referral-code")
def update_user_referral_code(
    req: UpdateReferralCodeRequest,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == req.user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    from app.services.referrals import normalize_referral_code
    new_code = normalize_referral_code(req.new_code)
    if not new_code or len(new_code) < 3:
        raise HTTPException(status_code=400, detail="Referral code must be at least 3 characters")
        
    if len(new_code) > 16:
        raise HTTPException(status_code=400, detail="Referral code must be 16 characters or less")

    if not new_code.isalnum():
        raise HTTPException(status_code=400, detail="Referral code must be alphanumeric (letters and numbers only)")
        
    existing = db.query(User).filter(func.lower(User.referral_code) == func.lower(new_code), User.id != user.id).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Referral code '{new_code}' is already taken by another user ({existing.email})")
        
    old_code = user.referral_code
    user.referral_code = new_code
    db.commit()
    
    # Optionally log the change
    audit_log = AdminAuditLog(
        admin_email=admin.email,
        action="UPDATE_REFERRAL_CODE",
        target=user.email,
        details={"old": old_code, "new": new_code}
    )
    db.add(audit_log)
    db.commit()
    
    return {
        "message": "Referral code updated successfully",
        "user_id": user.id,
        "old_code": old_code,
        "referral_code": new_code,
    }


@router.post("/ambassadors/pay-commission")
def pay_ambassador_commission(
    req: PayCommissionRequest,
    admin=Depends(require_admin),
    db: Session = Depends(get_db),
):
    ambassador = db.query(User).filter(User.id == req.ambassador_id, User.role == UserRole.AMBASSADOR).first()
    if not ambassador:
        raise HTTPException(status_code=404, detail="Ambassador not found")
        
    referral = db.query(Referral).filter(
        Referral.referrer_id == req.ambassador_id,
        Referral.referred_id == req.vendor_id
    ).first()
    
    if not referral:
        raise HTTPException(status_code=404, detail="Referral not found")
        
    wallet = get_or_create_wallet(db, ambassador.id)
    
    if req.commission_type == "10_PERCENT":
        if referral.is_ten_percent_paid:
            raise HTTPException(status_code=400, detail="Commission already paid")
        if not referral.first_deposit_amount:
            raise HTTPException(status_code=400, detail="Vendor has not made a deposit yet")
            
        amount = Decimal(referral.first_deposit_amount) * Decimal('0.10')
        credit_wallet(db, wallet.id, amount, "Ambassador 10% Onboarding Commission")
        
        referral.is_ten_percent_paid = True
        
    elif req.commission_type == "50GB_MILESTONE":
        raise HTTPException(status_code=400, detail="50GB milestone bonuses have been discontinued.")
        
    else:
        raise HTTPException(status_code=400, detail="Invalid commission type")
        
    db.commit()
    return {"status": "success", "message": f"Paid {amount} commission to Ambassador."}


@router.post("/users/{user_id}/upgrade-developer", response_model=UpgradeApiUserResponse)
def upgrade_user_to_developer(
    user_id: int,
    admin=Depends(require_admin),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    user.is_developer = True
    user.developer_status = "approved"
    
    sec_plain = None
    if not user.api_public_key or not user.api_secret_key_hash:
        from app.api.v1.endpoints.developer import generate_key_pair
        pub, sec_plain, sec_hash = generate_key_pair()
        user.api_public_key = pub
        user.api_secret_key_hash = sec_hash
        
    db.commit()
    db.refresh(user)
    
    return {
        "user_id": user.id,
        "is_developer": user.is_developer,
        "developer_status": user.developer_status,
        "role": user.role.value if hasattr(user.role, "value") else str(user.role),
        "api_public_key": user.api_public_key,
        "api_secret_key": sec_plain
    }


@router.post("/users/{user_id}/pricing-overrides", response_model=UserPricingOverrideOut)
def set_user_pricing_override(
    user_id: int,
    payload: UserPricingOverrideCreate,
    admin=Depends(require_admin),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    plan = db.query(DataPlan).filter(DataPlan.id == payload.data_plan_id).first()
    if not plan:
        raise HTTPException(status_code=404, detail="Data plan not found")
        
    override = db.query(UserPricingOverride).filter(
        UserPricingOverride.user_id == user_id,
        UserPricingOverride.data_plan_id == payload.data_plan_id
    ).first()
    
    if override:
        override.custom_price = payload.custom_price
    else:
        override = UserPricingOverride(
            user_id=user_id,
            data_plan_id=payload.data_plan_id,
            custom_price=payload.custom_price
        )
        db.add(override)
        
    db.commit()
    db.refresh(override)
    _invalidate_plans_cache()
    return override


@router.get("/users/{user_id}/pricing-overrides", response_model=list[UserPricingOverrideOut])
def get_user_pricing_overrides(
    user_id: int,
    admin=Depends(require_admin),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    overrides = db.query(UserPricingOverride).filter(UserPricingOverride.user_id == user_id).all()
    return overrides


@router.delete("/users/{user_id}/pricing-overrides/{override_id}")
def delete_user_pricing_override(
    user_id: int,
    override_id: int,
    admin=Depends(require_admin),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
        
    override = db.query(UserPricingOverride).filter(
        UserPricingOverride.id == override_id,
        UserPricingOverride.user_id == user_id
    ).first()
    if not override:
        raise HTTPException(status_code=404, detail="Pricing override not found")
        
    db.delete(override)
    db.commit()
    _invalidate_plans_cache()
    return {"status": "ok", "message": "Pricing override deleted."}


@router.get("/ops/ledger-audit")
def admin_ledger_audit(notify: bool = False, admin=Depends(require_admin), db: Session = Depends(get_db)):
    from app.services.ledger_audit import run_ledger_audit
    return run_ledger_audit(db, notify_telegram=notify)
