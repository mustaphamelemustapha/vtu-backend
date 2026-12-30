from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.database import SessionLocal
from app.models import DataPlan, Transaction, TransactionStatus, TransactionType
from app.services.amigo import AmigoApiError, AmigoClient, normalize_plan_code, resolve_network_id
from app.services.wallet import credit_wallet, get_or_create_wallet
from app.services.outbound_webhooks import dispatch_developer_webhook

logger = logging.getLogger(__name__)
settings = get_settings()

_SUCCESS_STATUS = {"success", "successful", "delivered", "completed", "ok", "done"}
_PENDING_STATUS = {"pending", "processing", "queued", "in_progress", "accepted", "submitted"}
_FAILURE_STATUS = {"failed", "fail", "error", "rejected", "declined", "cancelled", "canceled", "refunded"}

_AMBIGUOUS_HINTS = (
    "non-json",
    "invalid json",
    "unexpected response",
    "temporarily unavailable",
    "remote protocol",
    "timeout",
    "timed out",
)
_RECHECK_TAG = "[rechecked-once]"
_DEFINITIVE_FAILURE_CODES = {
    "invalid_token",
    "plan_not_found",
    "insufficient_balance",
    "invalid_network",
    "invalid_phone",
    "coming_soon",
}
_DEFINITIVE_FAILURE_HINTS = (
    "invalid token",
    "plan not found",
    "insufficient balance",
    "invalid network",
    "invalid phone",
    "coming soon",
)

_stop_event = threading.Event()
_worker_thread: threading.Thread | None = None


def _normalize_text(value: object) -> str:
    return str(value or "").strip().lower()


def _classify_outcome(response: dict) -> str:
    status_text = _normalize_text(response.get("status") or response.get("delivery_status") or response.get("state"))
    message_text = _normalize_text(response.get("message") or response.get("detail") or response.get("remark"))
    success_flag = response.get("success")
    if isinstance(success_flag, bool) and success_flag:
        return TransactionStatus.SUCCESS.value
    if status_text in _SUCCESS_STATUS:
        return TransactionStatus.SUCCESS.value
    if isinstance(success_flag, bool) and not success_flag and status_text in _FAILURE_STATUS:
        return TransactionStatus.FAILED.value
    if status_text in _FAILURE_STATUS:
        return TransactionStatus.FAILED.value
    if status_text in _PENDING_STATUS:
        return TransactionStatus.PENDING.value
    if "success" in message_text or "delivered" in message_text:
        return TransactionStatus.SUCCESS.value
    if "failed" in message_text or "declined" in message_text or "rejected" in message_text:
        return TransactionStatus.FAILED.value
    return TransactionStatus.PENDING.value


def _is_ambiguous_reason(reason: str | None) -> bool:
    text = _normalize_text(reason)
    return any(hint in text for hint in _AMBIGUOUS_HINTS)


def _should_attempt_recheck(tx: Transaction) -> bool:
    if tx.status != TransactionStatus.PENDING:
        return False
    if tx.tx_type not in (TransactionType.DATA, TransactionType.AIRTIME, TransactionType.CABLE, TransactionType.ELECTRICITY):
        return False
    return True


def _contains_any(text: str, hints: tuple[str, ...]) -> bool:
    return any(hint in text for hint in hints)


def _is_definitive_failure(response: dict | None = None, reason: str | None = None, status_code: int | None = None) -> bool:
    payload = response or {}
    code = _normalize_text(payload.get("error") or payload.get("code") or "")
    message = _normalize_text(reason or payload.get("message") or payload.get("detail") or payload.get("remark"))
    if code in _DEFINITIVE_FAILURE_CODES:
        return True
    if _contains_any(message, _DEFINITIVE_FAILURE_HINTS):
        return True
    if status_code is not None and int(status_code) in {401, 403, 404, 422}:
        return True
    return False


def _finalize_refund(db: Session, tx: Transaction, reason: str) -> None:
    wallet = get_or_create_wallet(db, tx.user_id)
    tx.status = TransactionStatus.FAILED
    tx.failure_reason = reason[:255]
    credit_wallet(db, wallet, Decimal(tx.amount), tx.reference, "Auto refund after pending reconciliation failure")
    tx.status = TransactionStatus.REFUNDED
    dispatch_developer_webhook(tx, tx.user)


def _tx_age_seconds(tx: Transaction) -> int:
    created = tx.created_at
    if not created:
        return 0
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    now = datetime.now(timezone.utc)
    return max(0, int((now - created).total_seconds()))


def reconcile_pending_data_once(limit: int = 50) -> dict[str, int]:
    db = SessionLocal()
    processed = 0
    moved_success = 0
    moved_refunded = 0
    stayed_pending = 0

    try:
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(10, settings.pending_reconcile_min_age_seconds))
        query = (
            db.query(Transaction)
            .filter(
                Transaction.tx_type == TransactionType.DATA,
                Transaction.status == TransactionStatus.PENDING,
                Transaction.created_at <= cutoff,
            )
            .order_by(Transaction.created_at.asc())
            .limit(max(1, limit))
        )
        if db.bind is not None and db.bind.dialect.name != "sqlite":
            query = query.with_for_update(skip_locked=True)
        rows = query.all()

        amigo_client = None
        mzdata_client = None
        smeplug_client = None
        autosync_client = None
        switch_client = None

        def _apply_status_check(tx: Transaction, label: str, res: dict) -> str:
            st = _normalize_text(res.get("status"))
            if st == "success":
                tx.status = TransactionStatus.SUCCESS
                tx.failure_reason = None
                if res.get("provider_reference"):
                    tx.external_reference = str(res["provider_reference"])
                db.commit()
                logger.info("Reconciled pending %s tx %s -> SUCCESS", label, tx.reference)
                try:
                    from app.services.referrals import trigger_referral_data_activity
                    trigger_referral_data_activity(db, tx)
                    db.commit()
                except Exception as ref_exc:
                    logger.error("Failed to trigger referral activity for reconciled tx %s: %s", tx.reference, ref_exc)
                dispatch_developer_webhook(tx, tx.user)
                return "success"
            if st == "failed":
                _finalize_refund(db, tx, str(res.get("error") or f"{label} reported failure"))
                db.commit()
                return "refunded"
            age = _tx_age_seconds(tx)
            if age >= max(30, int(settings.pending_reconcile_auto_success_seconds)):
                _finalize_refund(
                    db,
                    tx,
                    f"Pending {label} reconciliation timeout reached without confirmation",
                )
                db.commit()
                return "refunded"
            db.commit()
            return "pending"

        for tx in rows:
            if not _should_attempt_recheck(tx):
                continue

            processed += 1
            tx_provider = _normalize_text(tx.provider) or "amigo"

            if tx_provider in {"mzdata", "smeplug", "autosync", "switch"}:
                try:
                    if tx_provider == "mzdata":
                        if mzdata_client is None:
                            from app.providers.mzdata_provider import MZDataProvider
                            mzdata_client = MZDataProvider(db=db)
                        res = mzdata_client.check_transaction_status(tx.reference)
                        label = "MZData"
                    elif tx_provider == "smeplug":
                        if smeplug_client is None:
                            from app.providers.smeplug_provider import SMEPlugProvider
                            smeplug_client = SMEPlugProvider(db=db)
                        res = smeplug_client.query_transaction(tx.reference)
                        label = "SMEPlug"
                    elif tx_provider == "switch":
                        if switch_client is None:
                            from app.providers.switch_provider import SwitchProvider
                            switch_client = SwitchProvider(db=db)
                        res = switch_client.query_transaction(tx.reference, tx.external_reference)
                        label = "Switch"
                    else:
                        if autosync_client is None:
                            from app.providers.autosync_provider import AutosyncProvider
                            autosync_client = AutosyncProvider(db=db)
                        res = autosync_client.query_transaction(tx.reference)
                        label = "Autosync"

                    outcome = _apply_status_check(tx, label, res)
                    if outcome == "success":
                        moved_success += 1
                    elif outcome == "refunded":
                        moved_refunded += 1
                    else:
                        stayed_pending += 1
                except Exception as exc:
                    stayed_pending += 1
                    db.commit()
                    logger.warning("Pending %s reconcile exception for %s: %s", tx_provider, tx.reference, exc)
                continue

            if tx_provider != "amigo":
                # Do NOT route non-Amigo orders (e.g. boltnet, telecom_abode) to Amigo.
                stayed_pending += 1
                continue

            if amigo_client is None:
                amigo_client = AmigoClient()
            client = amigo_client
            plan = db.query(DataPlan).filter(DataPlan.plan_code == tx.data_plan_code).first()
            network = str(tx.network or (plan.network if plan else "")).strip()
            recipient_phone = str(tx.recipient_phone or "").strip()
            if not recipient_phone:
                tx.failure_reason = f"{str(tx.failure_reason or '').strip()} {_RECHECK_TAG}".strip()[:255]
                stayed_pending += 1
                db.commit()
                continue
            network_id = resolve_network_id(network)
            if network_id is None:
                _finalize_refund(db, tx, "Unsupported network during pending reconciliation")
                moved_refunded += 1
                db.commit()
                continue

            try:
                response = client.purchase_data(
                    {
                        "network": network_id,
                        "mobile_number": recipient_phone,
                        "plan": normalize_plan_code(tx.data_plan_code),
                        "Ported_number": True,
                    },
                    idempotency_key=tx.reference,
                )
                outcome = _classify_outcome(response)
                if outcome == TransactionStatus.SUCCESS.value:
                    tx.status = TransactionStatus.SUCCESS
                    tx.failure_reason = None
                    tx.external_reference = (
                        response.get("reference")
                        or response.get("transaction_reference")
                        or response.get("transaction_id")
                        or tx.external_reference
                    )
                    db.commit()
                    logger.info("Reconciled pending tx %s -> SUCCESS", tx.reference)
                    try:
                        from app.services.referrals import trigger_referral_data_activity
                        trigger_referral_data_activity(db, tx)
                        db.commit()
                    except Exception as ref_exc:
                        logger.error("Failed to trigger referral activity for reconciled tx %s: %s", tx.reference, ref_exc)
                    dispatch_developer_webhook(tx, tx.user)
                    moved_success += 1
                elif outcome == TransactionStatus.FAILED.value:
                    msg = str(response.get("message") or "Provider rejected transaction")
                    if _is_definitive_failure(response=response, reason=msg):
                        _finalize_refund(db, tx, msg)
                        moved_refunded += 1
                    else:
                        stayed_pending += 1
                else:
                    age = _tx_age_seconds(tx)
                    if age >= max(30, int(settings.pending_reconcile_auto_success_seconds)):
                        _finalize_refund(
                            db,
                            tx,
                            "Pending reconciliation timeout reached without provider confirmation",
                        )
                        moved_refunded += 1
                        logger.warning(
                            "Pending data auto-refunded after reconciliation timeout ref=%s age=%ss",
                            tx.reference,
                            age,
                        )
                    else:
                        tx.failure_reason = f"{str(tx.failure_reason or '').strip()} {_RECHECK_TAG}".strip()[:255]
                        stayed_pending += 1
                db.commit()
            except AmigoApiError as exc:
                msg = str(exc.message or "Provider reconciliation error").strip()
                code = exc.status_code or 0
                # Definitive 4xx failures can be safely refunded.
                if _is_definitive_failure(reason=msg, status_code=code):
                    _finalize_refund(db, tx, msg)
                    moved_refunded += 1
                else:
                    age = _tx_age_seconds(tx)
                    if age >= max(30, int(settings.pending_reconcile_auto_success_seconds)):
                        _finalize_refund(
                            db,
                            tx,
                            "Pending reconciliation timeout reached after provider ambiguity",
                        )
                        moved_refunded += 1
                        logger.warning(
                            "Pending data auto-refunded after provider ambiguity timeout ref=%s age=%ss",
                            tx.reference,
                            age,
                        )
                    else:
                        stayed_pending += 1
                db.commit()
            except Exception as exc:
                stayed_pending += 1
                db.commit()
                logger.warning("Pending reconcile exception for %s: %s", tx.reference, exc)
    finally:
        db.close()

    return {
        "processed": processed,
        "success": moved_success,
        "refunded": moved_refunded,
        "stayed": stayed_pending,
        "pending": stayed_pending,
    }


def reconcile_pending_bills_once(limit: int = 50) -> dict[str, int]:
    db = SessionLocal()
    processed = 0
    moved_success = 0
    moved_refunded = 0
    stayed_pending = 0

    try:
        from app.services.bills import get_bills_provider
        provider = get_bills_provider()

        cutoff = datetime.now(timezone.utc) - timedelta(seconds=max(10, settings.pending_reconcile_min_age_seconds))
        rows = (
            db.query(Transaction)
            .filter(
                Transaction.tx_type.in_([TransactionType.AIRTIME, TransactionType.CABLE, TransactionType.ELECTRICITY]),
                Transaction.status == TransactionStatus.PENDING,
                Transaction.created_at <= cutoff,
            )
            .order_by(Transaction.created_at.asc())
            .limit(max(1, limit))
            .all()
        )

        for tx in rows:
            if not _should_attempt_recheck(tx):
                continue

            processed += 1
            try:
                # Need query_transaction from BillsProvider
                if not hasattr(provider, "query_transaction"):
                    tx.failure_reason = f"{str(tx.failure_reason or '').strip()} [unsupported-provider]".strip()[:255]
                    stayed_pending += 1
                    db.commit()
                    continue

                result = provider.query_transaction(tx)
                if result.success and not result.pending:
                    tx.status = TransactionStatus.SUCCESS
                    tx.failure_reason = None
                    # Update tx.meta with result.meta (like tokens)
                    if result.meta:
                        tx_meta = tx.meta or {}
                        tx_meta.update(result.meta)
                        tx.meta = tx_meta
                    db.commit()
                    logger.info("Reconciled pending bill tx %s -> SUCCESS", tx.reference)
                    dispatch_developer_webhook(tx, tx.user)
                    moved_success += 1
                elif result.pending:
                    age = _tx_age_seconds(tx)
                    if age >= max(30, int(settings.pending_reconcile_auto_success_seconds)):
                        _finalize_refund(
                            db,
                            tx,
                            "Pending bill reconciliation timeout reached without provider confirmation",
                        )
                        moved_refunded += 1
                        logger.warning(
                            "Pending bill auto-refunded after reconciliation timeout ref=%s age=%ss",
                            tx.reference,
                            age,
                        )
                    else:
                        stayed_pending += 1
                else:
                    msg = str(result.message or "Provider rejected bill transaction")
                    if _is_definitive_failure(reason=msg):
                        _finalize_refund(db, tx, msg)
                        moved_refunded += 1
                    else:
                        age = _tx_age_seconds(tx)
                        if age >= max(30, int(settings.pending_reconcile_auto_success_seconds)):
                            _finalize_refund(
                                db,
                                tx,
                                "Pending bill reconciliation timeout reached after ambiguity",
                            )
                            moved_refunded += 1
                        else:
                            stayed_pending += 1
                db.commit()
            except Exception as exc:
                stayed_pending += 1
                logger.warning("Pending bill reconcile exception for %s: %s", tx.reference, exc)
    finally:
        db.close()

    return {
        "processed": processed,
        "success": moved_success,
        "refunded": moved_refunded,
        "stayed": stayed_pending,
        "pending": stayed_pending,
    }


def reconcile_pending_wallet_fund_once(limit: int = 50) -> dict[str, int]:
    """Verify pending Paystack/OPay checkout deposits (FUND_*) against Paystack.

    - If Paystack confirms 'success': credit wallet idempotently and mark SUCCESS.
    - If Paystack confirms 'failed'/'abandoned'/'reversed' or checkout expired (>30m): mark FAILED.
    - If Paystack is unreachable: leave PENDING so we never fail a paid deposit.
    """
    from app.services.paystack import PaystackError, verify_paystack_transaction

    db: Session = SessionLocal()
    processed = 0
    moved_success = 0
    moved_failed = 0
    stayed_pending = 0
    try:
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(minutes=2)
        candidates = (
            db.query(Transaction.id)
            .filter(
                Transaction.tx_type == TransactionType.WALLET_FUND,
                Transaction.status == TransactionStatus.PENDING,
                Transaction.reference.like("FUND_%"),
                Transaction.created_at <= cutoff,
            )
            .order_by(Transaction.created_at.asc())
            .limit(limit)
            .all()
        )
        for (tx_id,) in candidates:
            processed += 1
            try:
                tx = (
                    db.query(Transaction)
                    .filter(Transaction.id == tx_id)
                    .with_for_update()
                    .first()
                )
                if not tx or tx.status != TransactionStatus.PENDING:
                    db.rollback()
                    continue

                created = tx.created_at if tx.created_at.tzinfo else tx.created_at.replace(tzinfo=timezone.utc)
                age = now - created

                try:
                    resp = verify_paystack_transaction(tx.reference)
                    data = resp.get("data") or {}
                    ps_status = str(data.get("status") or "").strip().lower()
                except PaystackError as exc:
                    msg = str(exc).lower()
                    # Paystack returns 404 / "transaction reference not found" when checkout was never completed
                    if ("not found" in msg or "404" in msg) and age >= timedelta(minutes=10):
                        tx.status = TransactionStatus.FAILED
                        tx.failure_reason = "Checkout cancelled / not completed"
                        db.commit()
                        moved_failed += 1
                    else:
                        db.rollback()
                        stayed_pending += 1
                    continue
                except Exception:
                    db.rollback()
                    stayed_pending += 1
                    continue

                if ps_status == "success":
                    amount_kobo = data.get("amount")
                    expected_kobo = int(Decimal(tx.amount) * 100)
                    if amount_kobo is not None and int(amount_kobo) < expected_kobo:
                        tx.status = TransactionStatus.FAILED
                        tx.failure_reason = "Paid amount less than expected"
                        db.commit()
                        moved_failed += 1
                        continue

                    wallet = get_or_create_wallet(db, tx.user_id, commit=False)
                    credit_wallet(
                        db,
                        wallet,
                        Decimal(tx.amount),
                        tx.reference,
                        "Wallet funding via Paystack",
                        commit=False,
                    )
                    tx.status = TransactionStatus.SUCCESS
                    ext_id = str(data.get("id") or "").strip()
                    if ext_id:
                        tx.external_reference = ext_id
                    db.commit()
                    try:
                        from app.api.v1.endpoints.wallet import _maybe_reward_first_deposit
                        if tx.user:
                            _maybe_reward_first_deposit(
                                db,
                                user=tx.user,
                                reference=tx.reference,
                                amount=Decimal(tx.amount),
                                status=TransactionStatus.SUCCESS,
                            )
                    except Exception:
                        pass
                    moved_success += 1
                elif ps_status in ("failed", "abandoned", "reversed"):
                    tx.status = TransactionStatus.FAILED
                    tx.failure_reason = f"Checkout {ps_status}"
                    db.commit()
                    moved_failed += 1
                elif age >= timedelta(minutes=30):
                    tx.status = TransactionStatus.FAILED
                    tx.failure_reason = "Checkout expired / cancelled before completion"
                    db.commit()
                    moved_failed += 1
                else:
                    db.rollback()
                    stayed_pending += 1
            except Exception as exc:
                db.rollback()
                stayed_pending += 1
                logger.warning("Pending wallet_fund reconcile exception for tx_id=%s: %s", tx_id, exc)
    finally:
        db.close()

    return {
        "processed": processed,
        "success": moved_success,
        "failed": moved_failed,
        "stayed": stayed_pending,
    }


def _reconcile_loop() -> None:
    logger.info(
        "Pending data reconciliation worker started (interval=%ss, max_batch=%s).",
        settings.pending_reconcile_interval_seconds,
        settings.pending_reconcile_batch_size,
    )
    while not _stop_event.is_set():
        try:
            stats_data = reconcile_pending_data_once(limit=settings.pending_reconcile_batch_size)
            if stats_data["processed"] > 0:
                logger.info("Pending data reconcile stats: %s", stats_data)
            stats_bills = reconcile_pending_bills_once(limit=settings.pending_reconcile_batch_size)
            if stats_bills["processed"] > 0:
                logger.info("Pending bills reconcile stats: %s", stats_bills)
            stats_fund = reconcile_pending_wallet_fund_once(limit=settings.pending_reconcile_batch_size)
            if stats_fund["processed"] > 0:
                logger.info("Pending wallet_fund reconcile stats: %s", stats_fund)
            from app.services.monitoring import run_periodic_ops_checks
            run_periodic_ops_checks()
        except Exception as exc:
            logger.warning("Pending reconciliation loop failed: %s", exc)
        _stop_event.wait(timeout=max(20, settings.pending_reconcile_interval_seconds))
    logger.info("Pending data reconciliation worker stopped.")


def start_pending_reconcile_worker() -> None:
    global _worker_thread
    if not settings.pending_reconcile_enabled:
        logger.info("Pending reconcile worker disabled by config.")
        return
    if _worker_thread and _worker_thread.is_alive():
        return
    _stop_event.clear()
    _worker_thread = threading.Thread(target=_reconcile_loop, name="pending-reconcile-worker", daemon=True)
    _worker_thread.start()


def stop_pending_reconcile_worker() -> None:
    _stop_event.set()
