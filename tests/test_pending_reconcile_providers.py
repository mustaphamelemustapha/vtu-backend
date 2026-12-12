from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models import Transaction, TransactionStatus, TransactionType, User, UserRole, Wallet
from app.services import pending_reconcile


def test_pending_reconcile_routes_by_provider(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    monkeypatch.setattr(pending_reconcile, "SessionLocal", TestingSessionLocal)

    db = TestingSessionLocal()
    user = User(
        email="reconcile@meledata.ng",
        full_name="Reconcile Tester",
        hashed_password="mock",
        role=UserRole.USER,
        referral_code="REC001",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)
    db.add(Wallet(user_id=user.id, balance=Decimal("100.00")))

    old_time = datetime.now(timezone.utc) - timedelta(seconds=300)
    tx_mz = Transaction(
        user_id=user.id,
        reference="DATA_MZ_PENDING_1",
        network="mtn",
        recipient_phone="08011112222",
        data_plan_code="995",
        amount=Decimal("370.00"),
        status=TransactionStatus.PENDING,
        tx_type=TransactionType.DATA,
        provider="mzdata",
        created_at=old_time,
    )
    tx_sme = Transaction(
        user_id=user.id,
        reference="DATA_SME_PENDING_1",
        network="airtel",
        recipient_phone="08033334444",
        data_plan_code="506",
        amount=Decimal("370.00"),
        status=TransactionStatus.PENDING,
        tx_type=TransactionType.DATA,
        provider="smeplug",
        created_at=old_time,
    )
    db.add_all([tx_mz, tx_sme])
    db.commit()
    db.close()

    with patch("app.providers.mzdata_provider.MZDataProvider.check_transaction_status") as mock_mz, \
         patch("app.services.pending_reconcile.AmigoClient") as mock_amigo:
        mock_mz.return_value = {"status": "success", "provider_reference": "MZ_EXT_1", "error": ""}
        stats = pending_reconcile.reconcile_pending_data_once(limit=20)

    # SMEPlug order must NOT trigger AmigoClient; MZData order must be marked SUCCESS via status check
    mock_amigo.assert_not_called()
    mock_mz.assert_called_once_with("DATA_MZ_PENDING_1")
    assert stats["success"] == 1
    assert stats["pending"] == 1

    db = TestingSessionLocal()
    mz_after = db.query(Transaction).filter(Transaction.reference == "DATA_MZ_PENDING_1").first()
    sme_after = db.query(Transaction).filter(Transaction.reference == "DATA_SME_PENDING_1").first()
    assert mz_after.status == TransactionStatus.SUCCESS
    assert mz_after.external_reference == "MZ_EXT_1"
    assert sme_after.status == TransactionStatus.PENDING
    db.close()
