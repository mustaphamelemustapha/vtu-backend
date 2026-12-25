"""Bulk-flip active DataPlans in meledata to route through Central VTU Switch.

Usage (inside Coolify meledata backend container):
    python -m scripts.cutover_to_switch --dry-run
    python -m scripts.cutover_to_switch
"""
import argparse
from app.core.database import SessionLocal
from app.models.data_plan import DataPlan

SUPPORTED_SWITCH_PROVIDERS = {"smeplug", "simplug", "autosync", "boltnet", "amigo", "telecom_abode"}


def main() -> None:
    parser = argparse.ArgumentParser(description="Cut over active data plans to provider='switch'")
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without committing")
    args = parser.parse_args()

    db = SessionLocal()
    try:
        rows = db.query(DataPlan).filter(DataPlan.is_active.is_(True)).order_by(DataPlan.id).all()
        updated = 0
        skipped_already_switch = 0
        skipped_unsupported = 0

        for p in rows:
            prov = (p.provider or "").strip().lower()
            if prov == "switch":
                skipped_already_switch += 1
                continue
            if prov not in SUPPORTED_SWITCH_PROVIDERS:
                skipped_unsupported += 1
                print(f"SKIP (unsupported provider '{prov}'): {p.plan_code}")
                continue

            if args.dry_run:
                print(f"DRY-RUN: {p.plan_code} ({prov} -> switch, plan_id={p.plan_code})")
            else:
                p.provider = "switch"
                p.provider_plan_id = p.plan_code.strip()
            updated += 1

        if not args.dry_run:
            db.commit()

        mode = "DRY-RUN" if args.dry_run else "COMMITTED"
        print(
            f"[{mode}] updated={updated}, already_switch={skipped_already_switch}, "
            f"skipped_unsupported={skipped_unsupported}"
        )
    finally:
        db.close()


if __name__ == "__main__":
    main()
