from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models import LedgerType, User, UserRole, Wallet, WalletLedger
from app.services.ledger_audit import run_ledger_audit


def test_ledger_audit_detects_mismatches():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = TestingSessionLocal()

    u1 = User(email="clean@meledata.ng", full_name="Clean", hashed_password="x", role=UserRole.USER, referral_code="CLN1", is_active=True)
    u2 = User(email="dirty@meledata.ng", full_name="Dirty", hashed_password="x", role=UserRole.USER, referral_code="DRT1", is_active=True)
    db.add_all([u1, u2])
    db.commit()
    db.refresh(u1)
    db.refresh(u2)

    w1 = Wallet(user_id=u1.id, balance=Decimal("700.00"))
    w2 = Wallet(user_id=u2.id, balance=Decimal("999.00"))  # mismatch: ledger net is 500.00
    db.add_all([w1, w2])
    db.commit()
    db.refresh(w1)
    db.refresh(w2)

    db.add_all([
        WalletLedger(wallet_id=w1.id, amount=Decimal("1000.00"), entry_type=LedgerType.CREDIT, reference="C1", description="Fund"),
        WalletLedger(wallet_id=w1.id, amount=Decimal("300.00"), entry_type=LedgerType.DEBIT, reference="D1", description="Buy"),
        WalletLedger(wallet_id=w2.id, amount=Decimal("500.00"), entry_type=LedgerType.CREDIT, reference="C2", description="Fund"),
    ])
    db.commit()

    with patch("app.services.ledger_audit.send_telegram_alert") as mock_tg:
        summary = run_ledger_audit(db, notify_telegram=True)

    assert summary["checked_wallets"] == 2
    assert summary["mismatch_count"] == 1
    assert summary["mismatches"][0]["user_id"] == u2.id
    assert summary["mismatches"][0]["difference"] == 499.0
    mock_tg.assert_called_once()
    db.close()
