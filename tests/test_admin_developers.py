from decimal import Decimal

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.core.database import Base, get_db
from app.core.security import create_access_token
from app.main import app
from app.models import ApiLog, DataPlan, Transaction, TransactionStatus, TransactionType, User, UserRole, Wallet


def test_admin_developers_endpoint_aggregates_only_api_orders_and_preserves_keys(tmp_path):
    db_file = tmp_path / "test_admin_devs.db"
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    Base.metadata.create_all(bind=engine)

    db = TestingSessionLocal()
    try:
        admin = User(
            email="admin@meledata.ng",
            full_name="Admin User",
            hashed_password="x",
            role=UserRole.ADMIN,
            is_active=True,
            is_verified=True,
            referral_code="ADM001",
        )
        reseller = User(
            email="michael@realreseller.ng",
            full_name="Wellborn Michael",
            hashed_password="x",
            role=UserRole.AGENT,
            is_active=True,
            is_verified=True,
            referral_code="DEV001",
            is_developer=True,
            developer_status="approved",
            api_public_key="mele_pub_live_12345",
            api_secret_key_hash="hash_12345",
        )
        internal_test_user = User(
            email="test@example.com",
            full_name="Internal Test User",
            hashed_password="x",
            role=UserRole.ADMIN,
            is_active=True,
            is_verified=True,
            referral_code="ADM002",
            is_developer=True,
            developer_status="approved",
            api_public_key="mele_pub_test_999",
            api_secret_key_hash="hash_999",
        )
        db.add_all([admin, reseller, internal_test_user])
        db.commit()
        db.refresh(admin)
        db.refresh(reseller)
        db.refresh(internal_test_user)

        db.add(Wallet(user_id=reseller.id, balance=Decimal("500.00")))
        db.add(
            DataPlan(
                network="mtn",
                plan_code="smeplug:mtn:1gb",
                plan_name="MTN 1GB SME",
                data_size="1GB",
                validity="30 days",
                base_price=Decimal("250.00"),
                display_price=Decimal("300.00"),
                agent_price=Decimal("280.00"),
                api_price=Decimal("270.00"),
                provider="smeplug",
                provider_plan_id="1001",
                is_active=True,
            )
        )
        # Non-API wallet funding (must NOT be counted in API sales volume or orders)
        db.add(
            Transaction(
                user_id=reseller.id,
                reference="FUND_12345678",
                amount=Decimal("100.00"),
                status=TransactionStatus.SUCCESS,
                tx_type=TransactionType.WALLET_FUND,
            )
        )
        # Non-API app purchase (must NOT be counted in API sales volume or orders)
        db.add(
            Transaction(
                user_id=reseller.id,
                reference="APP_999999",
                amount=Decimal("400.00"),
                status=TransactionStatus.SUCCESS,
                tx_type=TransactionType.DATA,
                data_plan_code="smeplug:mtn:1gb",
            )
        )
        # Real API purchase (MUST be counted)
        db.add(
            Transaction(
                user_id=reseller.id,
                reference=f"DEV_{reseller.id}_ORDER1",
                amount=Decimal("270.00"),
                status=TransactionStatus.SUCCESS,
                tx_type=TransactionType.DATA,
                data_plan_code="smeplug:mtn:1gb",
            )
        )
        db.add(
            ApiLog(
                user_id=reseller.id,
                service="smeplug",
                endpoint="/developer/data/purchase",
                status_code=200,
                duration_ms=Decimal("120.50"),
                reference=f"DEV_{reseller.id}_ORDER1",
                success=1,
            )
        )
        # Sandbox API purchase on real reseller (must NOT be counted when exclude_internal=True)
        db.add(
            Transaction(
                user_id=reseller.id,
                reference=f"DEV_{reseller.id}_SANDBOX1",
                amount=Decimal("999.00"),
                status=TransactionStatus.SUCCESS,
                tx_type=TransactionType.DATA,
                data_plan_code="smeplug:mtn:1gb",
                provider="sandbox",
                provider_plan_id="sandbox_test",
            )
        )
        # Internal admin/test user API order (must NOT be counted when exclude_internal=True)
        db.add(
            Transaction(
                user_id=internal_test_user.id,
                reference=f"DEV_{internal_test_user.id}_INT1",
                amount=Decimal("500.00"),
                status=TransactionStatus.SUCCESS,
                tx_type=TransactionType.DATA,
                data_plan_code="smeplug:mtn:1gb",
            )
        )
        db.commit()

        def override_get_db():
            try:
                yield db
            finally:
                pass

        app.dependency_overrides[get_db] = override_get_db
        token = create_access_token(str(admin.id), role="admin")
        client = TestClient(app)
        resp = client.get(
            "/api/v1/admin/developers",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()

        assert body["summary"]["total_developers"] == 1
        assert body["summary"]["total_api_volume_spent"] == 270.0
        assert body["summary"]["total_api_data_gb"] == 1.0
        assert body["summary"]["total_api_requests_count"] == 1

        item = body["items"][0]
        assert item["api_public_key"] == "mele_pub_live_12345"
        assert item["has_keys"] is True
        assert item["total_api_orders"] == 1
        assert item["successful_api_orders"] == 1
        assert item["total_api_spent"] == 270.0
        assert item["total_api_data_gb"] == 1.0
        assert item["last_api_order_at"] is not None

        # Verify activity filter & sort params
        resp_zero = client.get(
            "/api/v1/admin/developers?activity=zero_orders&sort_by=wallet_desc",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp_zero.status_code == 200
        assert resp_zero.json()["items"] == []

        resp_funded = client.get(
            "/api/v1/admin/developers?activity=funded&sort_by=api_orders_desc",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp_funded.status_code == 200
        assert len(resp_funded.json()["items"]) == 1

        # Verify exclude_internal=false includes internal/admin account & sandbox tx
        resp_all = client.get(
            "/api/v1/admin/developers?exclude_internal=false",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp_all.status_code == 200
        assert resp_all.json()["summary"]["total_developers"] == 2
        assert resp_all.json()["summary"]["total_api_volume_spent"] == 1769.0
    finally:
        app.dependency_overrides.clear()
        db.close()
