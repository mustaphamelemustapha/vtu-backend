from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base
from app.models import ServiceTransaction, Transaction, TransactionStatus, TransactionType, User, UserRole
from app.services.alerts import send_telegram_alert
from app.services.monitoring import check_stuck_pending_orders


def test_telegram_alert_and_stuck_pending_orders(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    # 1. No-op when Telegram env vars are unset
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)
    assert send_telegram_alert("test") is False

    # 2. Sends POST to Telegram Bot API when configured
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST_TOKEN")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "-100999888")
    with patch("app.services.alerts.requests.post") as mock_post:
        mock_post.return_value.status_code = 200
        assert send_telegram_alert("Low balance test") is True
        mock_post.assert_called_once()

    # 3. Stuck-order alert triggers when count >= threshold and respects cooldown
    db = TestingSessionLocal()
    user = User(
        email="ops@meledata.ng",
        full_name="Ops Tester",
        hashed_password="mock",
        role=UserRole.USER,
        referral_code="OPS001",
        is_active=True,
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    for i in range(4):
        db.add(
            Transaction(
                user_id=user.id,
                reference=f"STUCK_DATA_{i}",
                network="mtn",
                recipient_phone="08012345678",
                data_plan_code="1001",
                amount=Decimal("250.00"),
                status=TransactionStatus.PENDING,
                tx_type=TransactionType.DATA,
                provider="amigo",
                created_at=old,
            )
        )
    db.add(
        ServiceTransaction(
            user_id=user.id,
            reference="STUCK_BILL_1",
            tx_type="airtime",
            amount=Decimal("100.00"),
            status="pending",
            provider="mtn",
            customer="08012345678",
            created_at=old,
        )
    )
    db.commit()

    with patch("app.services.monitoring.send_telegram_alert") as mock_tg:
        res1 = check_stuck_pending_orders(db)
        assert res1["total_stuck"] == 5
        assert res1["alerted"] is True
        mock_tg.assert_called_once()

        # Immediate second check should respect 30-minute cooldown
        res2 = check_stuck_pending_orders(db)
        assert res2["alerted"] is False
        assert mock_tg.call_count == 1
    db.close()
