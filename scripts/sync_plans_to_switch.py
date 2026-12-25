"""Export active DataPlans from meledata DB and bulk-import them into Central VTU Switch.

Usage (inside Coolify meledata backend container):
    SWITCH_ADMIN_KEY=your_switch_admin_key python -m scripts.sync_plans_to_switch
"""
import os
import sys
from decimal import Decimal
import httpx

from app.core.database import SessionLocal
from app.models.data_plan import DataPlan

SUPPORTED_SWITCH_PROVIDERS = {"smeplug", "simplug", "autosync", "boltnet", "amigo", "telecom_abode"}


def main() -> None:
    base_url = os.environ.get("SWITCH_BASE_URL", "https://switch.meledata.ng").strip().rstrip("/")
    admin_key = os.environ.get("SWITCH_ADMIN_KEY", "").strip()
    if not admin_key:
        print("ERROR: Set SWITCH_ADMIN_KEY env var before running.", file=sys.stderr)
        sys.exit(1)

    db = SessionLocal()
    try:
        rows = db.query(DataPlan).filter(DataPlan.is_active.is_(True)).order_by(DataPlan.network, DataPlan.id).all()
        payload_plans = []
        for p in rows:
            wholesale = Decimal(p.api_price or p.agent_price or p.display_price or p.base_price)
            routes = []
            p1 = (p.provider or "").strip().lower()
            if p1 in SUPPORTED_SWITCH_PROVIDERS and p.provider_plan_id:
                routes.append(
                    {
                        "provider_name": p1,
                        "upstream_plan_id": str(p.provider_plan_id).strip(),
                        "upstream_cost": str(Decimal(p.base_price)),
                        "priority": 1,
                        "is_active": True,
                    }
                )
            p2 = (p.fallback_provider or "").strip().lower()
            if p2 in SUPPORTED_SWITCH_PROVIDERS and p.fallback_provider_plan_id:
                routes.append(
                    {
                        "provider_name": p2,
                        "upstream_plan_id": str(p.fallback_provider_plan_id).strip(),
                        "upstream_cost": str(Decimal(p.base_price)),
                        "priority": 2,
                        "is_active": True,
                    }
                )

            payload_plans.append(
                {
                    "plan_code": p.plan_code.strip(),
                    "network": p.network.strip().lower(),
                    "name": p.plan_name.strip(),
                    "data_size": p.data_size,
                    "validity": p.validity,
                    "default_wholesale_price": str(wholesale),
                    "is_active": True,
                    "routes": routes,
                }
            )

        if not payload_plans:
            print("No active plans found in DB.")
            return

        with httpx.Client(timeout=30.0) as client:
            resp = client.post(
                f"{base_url}/v1/admin/plans/bulk",
                headers={"X-Admin-Key": admin_key, "Content-Type": "application/json"},
                json={"plans": payload_plans},
            )
            print(f"HTTP {resp.status_code}: {resp.text}")
            resp.raise_for_status()
    finally:
        db.close()


if __name__ == "__main__":
    main()
