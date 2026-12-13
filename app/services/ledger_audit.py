from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import logging

from sqlalchemy import case, func
from sqlalchemy.orm import Session

from app.models import LedgerType, ServiceTransaction, Transaction, TransactionStatus, Wallet, WalletLedger
from app.services.alerts import send_telegram_alert

logger = logging.getLogger(__name__)


def run_ledger_audit(db: Session, max_mismatches: int = 20, notify_telegram: bool = True) -> dict:
    """Verify Wallet.balance matches WalletLedger net credits-debits and summarize 24h volume."""
    net_expr = func.coalesce(
        func.sum(
            case(
                (WalletLedger.entry_type == LedgerType.CREDIT, WalletLedger.amount),
                else_=-WalletLedger.amount,
            )
        ),
        0,
    )

    rows = (
        db.query(
            Wallet.id.label("wallet_id"),
            Wallet.user_id.label("user_id"),
            Wallet.balance.label("wallet_balance"),
            net_expr.label("ledger_net"),
        )
        .join(WalletLedger, WalletLedger.wallet_id == Wallet.id)
        .group_by(Wallet.id, Wallet.user_id, Wallet.balance)
        .all()
    )

    mismatches = []
    for row in rows:
        wb = Decimal(str(row.wallet_balance or 0))
        ln = Decimal(str(row.ledger_net or 0))
        diff = wb - ln
        if abs(diff) > Decimal("0.01"):
            mismatches.append({
                "wallet_id": int(row.wallet_id),
                "user_id": int(row.user_id),
                "wallet_balance": float(wb),
                "ledger_net": float(ln),
                "difference": float(diff),
            })

    since = datetime.now(timezone.utc) - timedelta(hours=24)
    data_success = db.query(Transaction).filter(Transaction.status == TransactionStatus.SUCCESS, Transaction.created_at >= since).count()
    data_pending = db.query(Transaction).filter(Transaction.status == TransactionStatus.PENDING, Transaction.created_at >= since).count()
    data_refunded = db.query(Transaction).filter(Transaction.status == TransactionStatus.REFUNDED, Transaction.created_at >= since).count()

    bills_success = db.query(ServiceTransaction).filter(ServiceTransaction.status == TransactionStatus.SUCCESS.value, ServiceTransaction.created_at >= since).count()
    bills_pending = db.query(ServiceTransaction).filter(ServiceTransaction.status == TransactionStatus.PENDING.value, ServiceTransaction.created_at >= since).count()
    bills_refunded = db.query(ServiceTransaction).filter(ServiceTransaction.status == TransactionStatus.REFUNDED.value, ServiceTransaction.created_at >= since).count()

    summary = {
        "checked_wallets": len(rows),
        "mismatch_count": len(mismatches),
        "mismatches": mismatches[:max_mismatches],
        "last_24h": {
            "data_success": data_success,
            "data_pending": data_pending,
            "data_refunded": data_refunded,
            "bills_success": bills_success,
            "bills_pending": bills_pending,
            "bills_refunded": bills_refunded,
        },
    }

    if notify_telegram:
        header = (
            f"Daily Ledger Audit: {len(rows)} wallets checked, "
            f"{len(mismatches)} mismatches."
        )
        stats_line = (
            f"24h Data: {data_success} ok / {data_pending} pending / {data_refunded} refunded\n"
            f"24h Bills: {bills_success} ok / {bills_pending} pending / {bills_refunded} refunded"
        )
        if mismatches:
            sample = "\n".join(
                f"- user_id={m['user_id']} diff=₦{m['difference']:,.2f}" for m in mismatches[:5]
            )
            send_telegram_alert(f"ALERT {header}\n{stats_line}\nTop mismatches:\n{sample}")
        else:
            send_telegram_alert(f"OK {header}\n{stats_line}")

    return summary
