from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.dependencies import require_admin
from app.models.brand_feature_config import BrandFeatureConfig
from app.models.user import User

router = APIRouter()
admin_router = APIRouter()

DEFAULT_BRAND_FEATURES: Dict[str, bool] = {
    "enable_data": True,
    "enable_airtime": True,
    "enable_electricity": True,
    "enable_cable_tv": True,
    "enable_exam_pins": True,
    "enable_wallet_transfer": True,
    "enable_referrals": True,
    "enable_leaderboard": True,
    "enable_promos": True,
    "enable_agent_dashboard": True,
    "enable_app_lock": True,
    "enable_opay_fund": True,
}

KNOWN_BRAND_KEYS = ["meledata", "mzdata", "kullomadata", "yaskudata"]


def _normalize_brand_key(raw: Optional[str]) -> str:
    clean = (raw or "meledata").strip().lower()
    if not clean:
        return "meledata"
    return "".join(ch for ch in clean if ch.isalnum() or ch in ("-", "_"))[:64] or "meledata"


def _merge_features(raw_features: Any) -> Dict[str, bool]:
    merged = dict(DEFAULT_BRAND_FEATURES)
    if isinstance(raw_features, dict):
        for key in DEFAULT_BRAND_FEATURES:
            if key in raw_features and isinstance(raw_features[key], bool):
                merged[key] = raw_features[key]
    return merged


class BrandFeaturesUpdateRequest(BaseModel):
    features: Dict[str, bool]


@router.get("")
@router.get("/")
def get_public_app_config(
    brand: str = Query(default="meledata"),
    db: Session = Depends(get_db),
):
    brand_key = _normalize_brand_key(brand)
    row = (
        db.query(BrandFeatureConfig)
        .filter(BrandFeatureConfig.brand_key == brand_key)
        .first()
    )
    return {
        "brand_key": brand_key,
        "features": _merge_features(row.features if row else None),
    }


@admin_router.get("")
@admin_router.get("/")
def list_brand_features(
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    rows = db.query(BrandFeatureConfig).all()
    by_key = {row.brand_key: row for row in rows}
    ordered_keys = list(KNOWN_BRAND_KEYS) + [
        k for k in sorted(by_key.keys()) if k not in KNOWN_BRAND_KEYS
    ]
    items = []
    for key in ordered_keys:
        row = by_key.get(key)
        items.append(
            {
                "brand_key": key,
                "features": _merge_features(row.features if row else None),
                "updated_by_email": row.updated_by_email if row else None,
                "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
            }
        )
    return {"brands": items, "feature_keys": list(DEFAULT_BRAND_FEATURES.keys())}


@admin_router.put("/{brand_key}")
def update_brand_features(
    brand_key: str,
    payload: BrandFeaturesUpdateRequest,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    normalized = _normalize_brand_key(brand_key)
    if not normalized:
        raise HTTPException(status_code=400, detail="Invalid brand_key")

    row = (
        db.query(BrandFeatureConfig)
        .filter(BrandFeatureConfig.brand_key == normalized)
        .first()
    )
    merged = _merge_features(row.features if row else None)
    for k, v in (payload.features or {}).items():
        if k in DEFAULT_BRAND_FEATURES:
            merged[k] = bool(v)

    if not row:
        row = BrandFeatureConfig(
            brand_key=normalized,
            features=merged,
            updated_by_email=admin.email,
        )
        db.add(row)
    else:
        row.features = merged
        row.updated_by_email = admin.email

    db.commit()
    db.refresh(row)
    return {
        "status": "ok",
        "brand_key": normalized,
        "features": _merge_features(row.features),
        "updated_by_email": row.updated_by_email,
    }
