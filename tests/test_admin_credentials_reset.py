from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.security import create_access_token, hash_password, verify_password, verify_pin
from app.main import app
from app.models import AdminAuditLog, User, UserRole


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


def test_admin_reset_pin_and_password():
    SessionLocal = _setup_test_db()
    client = TestClient(app)

    try:
        db = SessionLocal()
        admin = User(
            email="admin@meledata.ng",
            full_name="Main Admin",
            hashed_password=hash_password("adminpass123"),
            role=UserRole.ADMIN,
            referral_code="ADM001",
            is_active=True,
        )
        other_admin = User(
            email="admin2@meledata.ng",
            full_name="Other Admin",
            hashed_password=hash_password("admin2pass123"),
            role=UserRole.ADMIN,
            referral_code="ADM002",
            is_active=True,
        )
        customer = User(
            email="user@meledata.ng",
            full_name="Test User",
            hashed_password=hash_password("oldpassword"),
            role=UserRole.USER,
            referral_code="USR001",
            is_active=True,
            pin_failed_attempts=5,
            reset_token="123456",
        )
        db.add_all([admin, other_admin, customer])
        db.commit()
        db.refresh(admin)
        db.refresh(other_admin)
        db.refresh(customer)
        admin_id, other_admin_id, customer_id = admin.id, other_admin.id, customer.id
        db.close()

        admin_headers = {"Authorization": f"Bearer {create_access_token(str(admin_id), UserRole.ADMIN.value)}"}
        user_headers = {"Authorization": f"Bearer {create_access_token(str(customer_id), UserRole.USER.value)}"}

        # 1. Non-admin cannot access admin reset endpoints
        assert client.post(f"/api/v1/admin/users/{customer_id}/reset-pin", headers=user_headers).status_code == 403
        assert client.post(f"/api/v1/admin/users/{customer_id}/set-pin", json={"pin": "1234"}, headers=user_headers).status_code == 403
        assert client.post(f"/api/v1/admin/users/{customer_id}/reset-password", json={"generate": True}, headers=user_headers).status_code == 403

        # 2. Admin cannot reset another admin's PIN or password
        assert client.post(f"/api/v1/admin/users/{other_admin_id}/reset-pin", headers=admin_headers).status_code == 403
        assert client.post(f"/api/v1/admin/users/{other_admin_id}/set-pin", json={"pin": "1234"}, headers=admin_headers).status_code == 403
        assert client.post(f"/api/v1/admin/users/{other_admin_id}/reset-password", json={"generate": True}, headers=admin_headers).status_code == 403

        # 3. Admin sets user PIN
        res = client.post(f"/api/v1/admin/users/{customer_id}/set-pin", json={"pin": "4321"}, headers=admin_headers)
        assert res.status_code == 200
        db = SessionLocal()
        refreshed = db.query(User).filter(User.id == customer_id).first()
        assert refreshed.pin_hash and verify_pin("4321", refreshed.pin_hash)
        db.close()

        # 4. Admin clears user PIN
        res = client.post(f"/api/v1/admin/users/{customer_id}/reset-pin", headers=admin_headers)
        assert res.status_code == 200
        db = SessionLocal()
        refreshed = db.query(User).filter(User.id == customer_id).first()
        assert refreshed.pin_hash is None
        assert refreshed.pin_failed_attempts == 0
        db.close()

        # 5. Admin resets user password (auto-generated)
        res = client.post(f"/api/v1/admin/users/{customer_id}/reset-password", json={"generate": True}, headers=admin_headers)
        assert res.status_code == 200
        temp_pw = res.json().get("temporary_password")
        assert temp_pw and len(temp_pw) >= 8
        db = SessionLocal()
        refreshed = db.query(User).filter(User.id == customer_id).first()
        assert verify_password(temp_pw, refreshed.hashed_password)
        assert refreshed.reset_token is None
        db.close()

        # 6. Admin resets user password (explicit) and rejects short password
        bad = client.post(f"/api/v1/admin/users/{customer_id}/reset-password", json={"new_password": "123"}, headers=admin_headers)
        assert bad.status_code == 400
        res = client.post(f"/api/v1/admin/users/{customer_id}/reset-password", json={"new_password": "NewUserPass99"}, headers=admin_headers)
        assert res.status_code == 200
        assert "temporary_password" not in res.json()
        db = SessionLocal()
        refreshed = db.query(User).filter(User.id == customer_id).first()
        assert verify_password("NewUserPass99", refreshed.hashed_password)
        actions = [log.action for log in db.query(AdminAuditLog).filter(AdminAuditLog.target == str(customer_id)).all()]
        assert "user_set_pin" in actions
        assert "user_reset_pin" in actions
        assert actions.count("user_reset_password") == 2
        db.close()
    finally:
        app.dependency_overrides.clear()
