import hashlib
import hmac
import json
from decimal import Decimal
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.core.database import Base, get_db
from app.models import Transaction, TransactionStatus, TransactionType, User, UserRole, Wallet
from app.api.v1.endpoints import wallet as _wallet_ep  # noqa: F401
from app.api.v1.endpoints import webhooks as webhooks_ep


def _build_test_app():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    Base.metadata.create_all(bind=engine)

    app = FastAPI()
    app.include_router(webhooks_ep.router, prefix="/api/v1/webhooks")

    def override_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    return app, SessionLocal


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()


def test_switch_webhook_hmac_and_idempotency(monkeypatch):
    secret = "whsec_test_secret_123"
    settings = get_settings()
    monkeypatch.setattr(settings, "switch_webhook_secret", secret)

    app, SessionLocal = _build_test_app()
    client = TestClient(app)

    db = SessionLocal()
    u = User(
        email="sw_test@example.com",
        full_name="Switch Tester",
        hashed_password="x",
        role=UserRole.CUSTOMER,
        referral_code="SWTEST01",
    )
    db.add(u)
    db.flush()
    db.add(Wallet(user_id=u.id, balance=Decimal("100.00")))
    db.add(
        Transaction(
            user_id=u.id,
            reference="DATA-SW-1",
            network="mtn",
            recipient_phone="08031234567",
            data_plan_code="MTN_1GB_SME",
            amount=Decimal("280.00"),
            status=TransactionStatus.PENDING,
            tx_type=TransactionType.DATA,
            provider="switch",
            external_reference="SW-MELEDA-1",
        )
    )
    db.add(
        Transaction(
            user_id=u.id,
            reference="DATA-SW-2",
            network="mtn",
            recipient_phone="08031234567",
            data_plan_code="MTN_1GB_SME",
            amount=Decimal("280.00"),
            status=TransactionStatus.PENDING,
            tx_type=TransactionType.DATA,
            provider="switch",
            external_reference="SW-MELEDA-2",
        )
    )
    db.commit()
    user_id = u.id
    db.close()

    # 1. Invalid signature -> 401
    bad_body = json.dumps({"idempotency_key": "DATA-SW-1", "reference": "SW-MELEDA-1", "status": "success"}).encode()
    r = client.post("/api/v1/webhooks/switch", content=bad_body, headers={"X-Switch-Signature": "sha256=bad"})
    assert r.status_code == 401

    # 2. Valid signature -> marks SUCCESS
    r = client.post(
        "/api/v1/webhooks/switch",
        content=bad_body,
        headers={"X-Switch-Signature": _sign(secret, bad_body)},
    )
    assert r.status_code == 200
    assert r.json()["message"] == "marked success"

    # 3. Duplicate callback -> ignored / idempotent
    r_dup = client.post(
        "/api/v1/webhooks/switch",
        content=bad_body,
        headers={"X-Switch-Signature": _sign(secret, bad_body)},
    )
    assert r_dup.status_code == 200
    assert r_dup.json()["message"] == "already finalized"

    # 4. Refund callback -> credits wallet once, duplicate refund ignored
    refund_body = json.dumps(
        {"idempotency_key": "DATA-SW-2", "reference": "SW-MELEDA-2", "status": "refunded", "failure_reason": "Upstream down"}
    ).encode()
    r_ref = client.post(
        "/api/v1/webhooks/switch",
        content=refund_body,
        headers={"X-Switch-Signature": _sign(secret, refund_body)},
    )
    assert r_ref.status_code == 200
    assert r_ref.json()["message"] == "refunded"

    r_ref_dup = client.post(
        "/api/v1/webhooks/switch",
        content=refund_body,
        headers={"X-Switch-Signature": _sign(secret, refund_body)},
    )
    assert r_ref_dup.status_code == 200
    assert r_ref_dup.json()["message"] == "already finalized"

    db = SessionLocal()
    wallet = db.query(Wallet).filter(Wallet.user_id == user_id).first()
    assert wallet.balance == Decimal("380.00")
    db.close()
