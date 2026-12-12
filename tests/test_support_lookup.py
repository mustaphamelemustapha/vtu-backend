from decimal import Decimal
import hashlib
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.main import app
from app.models import DataPlan, Transaction, TransactionStatus, TransactionType, User, UserRole
from app.models.service_transaction import ServiceTransaction


def _setup_test_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    return TestingSessionLocal


def test_support_transaction_lookup(monkeypatch):
    SessionLocal = _setup_test_db()
    client = TestClient(app)

    try:
        db = SessionLocal()
        reseller_secret = "mele_live_reseller_secret_12345"
        customer = User(
            email="customer@meledata.ng",
            full_name="Regular Customer",
            hashed_password="mock",
            role=UserRole.USER,
            referral_code="CUST001",
            is_active=True,
        )
        reseller = User(
            email="reseller@meledata.ng",
            full_name="Reseller User",
            hashed_password="mock",
            role=UserRole.AGENT,
            referral_code="RESELL01",
            is_active=True,
            is_developer=True,
            developer_status="approved",
            api_public_key="mele_pub_reseller_12345",
            api_secret_key_hash=hashlib.sha256(reseller_secret.encode("utf-8")).hexdigest(),
        )
        db.add_all([customer, reseller])
        db.commit()
        db.refresh(customer)
        db.refresh(reseller)

        plan = DataPlan(
            network="mtn",
            plan_code="MTN_1GB_SME",
            plan_name="MTN 1GB SME",
            data_size="1GB",
            validity="30 Days",
            base_price=Decimal("250.00"),
            display_price=Decimal("300.00"),
            agent_price=Decimal("280.00"),
            provider="amigo",
            is_active=True,
        )
        db.add(plan)

        data_tx = Transaction(
            user_id=customer.id,
            reference="DATA_22677389DC336B5ACC07C05A",
            external_reference="AMIGO_EXT_998877",
            network="mtn",
            recipient_phone="08012345678",
            data_plan_code="MTN_1GB_SME",
            amount=Decimal("300.00"),
            status=TransactionStatus.SUCCESS,
            tx_type=TransactionType.DATA,
            provider="amigo",
        )
        pending_data_tx = Transaction(
            user_id=customer.id,
            reference="DATA_PENDING_001",
            network="airtel",
            recipient_phone="07089405982",
            data_plan_code="AIRTEL_500MB",
            amount=Decimal("150.00"),
            status=TransactionStatus.PENDING,
            tx_type=TransactionType.DATA,
            provider="smeplug",
        )
        service_tx = ServiceTransaction(
            user_id=customer.id,
            reference="ELEC_9988776655",
            external_reference="VTPASS_REQ_4455",
            tx_type="electricity",
            amount=Decimal("5000.00"),
            status="refunded",
            provider="ikeja-electric",
            customer="45012345678",
            product_code="prepaid",
            meta={"plan_name": "Ikeja Electric Prepaid"},
        )
        db.add_all([data_tx, pending_data_tx, service_tx])
        db.commit()
        db.close()

        # 1. Fail closed when SUPPORT_LOOKUP_API_KEY is not configured
        monkeypatch.delenv("SUPPORT_LOOKUP_API_KEY", raising=False)
        res = client.get(
            "/api/v1/developer/support/transaction/status?ref=DATA_22677389DC336B5ACC07C05A",
            headers={"X-API-Key": "anything"},
        )
        assert res.status_code == 401

        # Configure SUPPORT_LOOKUP_API_KEY
        support_key = "support_secret_voice_saas_key_2026"
        monkeypatch.setenv("SUPPORT_LOOKUP_API_KEY", support_key)

        # 2. Missing key -> 401
        res = client.get("/api/v1/developer/support/transaction/status?ref=DATA_22677389DC336B5ACC07C05A")
        assert res.status_code == 401

        # 3. Invalid key -> 401
        res = client.get(
            "/api/v1/developer/support/transaction/status?ref=DATA_22677389DC336B5ACC07C05A",
            headers={"X-API-Key": "wrong_key"},
        )
        assert res.status_code == 401

        # 4. Regular reseller API key must NOT be able to access support lookup -> 401
        res = client.get(
            "/api/v1/developer/support/transaction/status?ref=DATA_22677389DC336B5ACC07C05A",
            headers={"Authorization": f"Bearer {reseller_secret}"},
        )
        assert res.status_code == 401

        # 5. Valid X-API-Key -> 200 for customer data transaction
        res = client.get(
            "/api/v1/developer/support/transaction/status?ref=DATA_22677389DC336B5ACC07C05A",
            headers={"X-API-Key": support_key},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["status"] is True
        assert body["message"] == "Transaction found"
        assert body["data"] == {
            "reference": "DATA_22677389DC336B5ACC07C05A",
            "status": "delivered",
            "network": "mtn",
            "mobile_number": "08012345678",
            "plan": "MTN 1GB SME",
            "amount_charged": 300.0,
            "message": "Data plan (MTN 1GB SME) delivered to 08012345678 successfully.",
        }

        # 6. Valid Bearer key + external_reference fallback -> 200
        res = client.get(
            "/api/v1/developer/support/transaction/status?ref=AMIGO_EXT_998877",
            headers={"Authorization": f"Bearer {support_key}"},
        )
        assert res.status_code == 200
        assert res.json()["data"]["reference"] == "DATA_22677389DC336B5ACC07C05A"

        # 7. ServiceTransaction (electricity/airtime/cable) -> 200 with refunded status
        res = client.get(
            "/api/v1/developer/support/transaction/status?ref=ELEC_9988776655",
            headers={"X-API-Key": support_key},
        )
        assert res.status_code == 200
        s_data = res.json()["data"]
        assert s_data["reference"] == "ELEC_9988776655"
        assert s_data["status"] == "refunded"
        assert s_data["network"] == "ikeja-electric"
        assert s_data["mobile_number"] == "45012345678"
        assert s_data["plan"] == "Ikeja Electric Prepaid"
        assert s_data["amount_charged"] == 5000.0

        # 8. Pending data transaction -> 200 with pending status
        res = client.get(
            "/api/v1/developer/support/transaction/status?ref=DATA_PENDING_001",
            headers={"X-API-Key": support_key},
        )
        assert res.status_code == 200
        assert res.json()["data"]["status"] == "pending"

        # 9. Missing reference -> 404
        res = client.get(
            "/api/v1/developer/support/transaction/status?ref=NON_EXISTENT_REF_999",
            headers={"X-API-Key": support_key},
        )
        assert res.status_code == 404
        assert res.json() == {"status": False, "message": "Transaction not found"}

        # 10. Customer lookup by email -> 200 with has_pin and recent transactions
        res = client.get(
            "/api/v1/developer/support/customer-lookup?identifier=customer@meledata.ng",
            headers={"X-API-Key": support_key},
        )
        assert res.status_code == 200
        cdata = res.json()["data"]
        assert cdata["user"]["email"] == "customer@meledata.ng"
        assert cdata["user"]["has_pin"] is False
        assert len(cdata["recent_transactions"]) == 3

        # 11. Customer lookup unknown -> 404
        res = client.get(
            "/api/v1/developer/support/customer-lookup?identifier=nobody@meledata.ng",
            headers={"X-API-Key": support_key},
        )
        assert res.status_code == 404
    finally:
        app.dependency_overrides.clear()
