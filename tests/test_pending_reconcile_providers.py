from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.main import app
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
    tx_ta = Transaction(
        user_id=user.id,
        reference="DATA_TA_PENDING_1",
        network="mtn",
        recipient_phone="08055556666",
        data_plan_code="1001",
        amount=Decimal("250.00"),
        status=TransactionStatus.PENDING,
        tx_type=TransactionType.DATA,
        provider="telecom_abode",
        created_at=old_time,
    )
    db.add_all([tx_mz, tx_sme, tx_ta])
    db.commit()
    db.close()

    with patch("app.providers.mzdata_provider.MZDataProvider.check_transaction_status") as mock_mz, \
         patch("app.providers.smeplug_provider.SMEPlugProvider.query_transaction") as mock_sme, \
         patch("app.services.pending_reconcile.AmigoClient") as mock_amigo:
        mock_mz.return_value = {"status": "success", "provider_reference": "MZ_EXT_1", "error": ""}
        mock_sme.return_value = {"status": "failed", "provider_reference": "", "error": "SMEPlug rejected"}
        stats = pending_reconcile.reconcile_pending_data_once(limit=20)

    mock_amigo.assert_not_called()
    mock_mz.assert_called_once_with("DATA_MZ_PENDING_1")
    mock_sme.assert_called_once_with("DATA_SME_PENDING_1")
    assert stats["success"] == 1
    assert stats["refunded"] == 1
    assert stats["pending"] == 1

    # Telecom Abode webhook marks DATA_TA_PENDING_1 as SUCCESS
    def override_get_db():
        s = TestingSessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        wh = client.post(
            "/api/v1/webhooks/telecom_abode",
            json={"request-id": "DATA_TA_PENDING_1", "status": "success", "id": "TA_999"},
        )
        assert wh.status_code == 200
        assert wh.json()["message"] == "marked success"
    finally:
        app.dependency_overrides.clear()

    db = TestingSessionLocal()
    mz_after = db.query(Transaction).filter(Transaction.reference == "DATA_MZ_PENDING_1").first()
    sme_after = db.query(Transaction).filter(Transaction.reference == "DATA_SME_PENDING_1").first()
    ta_after = db.query(Transaction).filter(Transaction.reference == "DATA_TA_PENDING_1").first()
    assert mz_after.status == TransactionStatus.SUCCESS
    assert sme_after.status == TransactionStatus.REFUNDED
    assert ta_after.status == TransactionStatus.SUCCESS
    assert ta_after.external_reference == "TA_999"
    db.close()
