"""Report data plans with the most failures over the last N days (default 10).

Usage (inside Coolify meledata backend container):
    python -m scripts.failed_plans_report
    python -m scripts.failed_plans_report --days 10 --min-failures 2
"""
import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from app.core.database import SessionLocal
from app.models.data_plan import DataPlan
from app.models.transaction import Transaction, TransactionStatus, TransactionType


def main() -> None:
    parser = argparse.ArgumentParser(description="Report top failing data plans")
    parser.add_argument("--days", type=int, default=10, help="Lookback window in days")
    parser.add_argument("--min-failures", type=int, default=1, help="Minimum failed/refunded orders to show")
    args = parser.parse_args()

    since = datetime.now(timezone.utc) - timedelta(days=args.days)
    db = SessionLocal()
    try:
        plans_map = {p.plan_code: p for p in db.query(DataPlan).all()}
        txs = (
            db.query(Transaction)
            .filter(Transaction.tx_type == TransactionType.DATA, Transaction.created_at >= since)
            .all()
        )

        stats: dict[str, dict] = defaultdict(
            lambda: {"total": 0, "success": 0, "failed": 0, "pending": 0, "reasons": Counter(), "providers": Counter()}
        )
        for tx in txs:
            code = tx.data_plan_code or "(unknown)"
            s = stats[code]
            s["total"] += 1
            if tx.status == TransactionStatus.SUCCESS:
                s["success"] += 1
            elif tx.status in (TransactionStatus.FAILED, TransactionStatus.REFUNDED):
                s["failed"] += 1
                reason = (tx.failure_reason or "Unknown failure").strip()[:90]
                s["reasons"][reason] += 1
                if tx.provider:
                    s["providers"][tx.provider] += 1
            else:
                s["pending"] += 1

        failing = [(code, s) for code, s in stats.items() if s["failed"] >= args.min_failures]
        failing.sort(key=lambda item: (-item[1]["failed"], -(item[1]["failed"] / max(item[1]["total"], 1))))

        print(f"\n=== Failing Data Plans (Last {args.days} Days, min_failures={args.min_failures}) ===")
        if not failing:
            print("No failing plans found.")
            return

        for code, s in failing:
            fail_rate = (s["failed"] / s["total"] * 100.0) if s["total"] else 0.0
            plan_obj = plans_map.get(code)
            name = plan_obj.plan_name if plan_obj else "—"
            active_flag = "ACTIVE" if (plan_obj and plan_obj.is_active) else "PAUSED/MISSING"
            top_reasons = "; ".join(f"{r} ({c}x)" for r, c in s["reasons"].most_common(2))
            top_provs = ", ".join(f"{p}:{c}" for p, c in s["providers"].most_common(3))
            print(
                f"- {code} | {name} [{active_flag}] | "
                f"failed={s['failed']}/{s['total']} ({fail_rate:.1f}%) | ok={s['success']} | "
                f"providers=[{top_provs}] | reasons: {top_reasons}"
            )
    finally:
        db.close()


if __name__ == "__main__":
    main()
