"""Automated OPSEC leak-guard tests ensuring public, retail, and developer routes never expose upstream suppliers, unit costs, or raw errors."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.public_sanitizer import (
    branded_plan_code,
    resolve_public_network,
    sanitize_public_error,
    sanitize_public_meta,
)
from app.core.security import create_access_token
from app.main import app
from app.models import (
    DataPlan,
    Transaction,
    TransactionStatus,
    TransactionType,
    User,
    UserRole,
)
from app.models.service_transaction import ServiceTransaction
from app.services.outbound_webhooks import dispatch_developer_webhook
from app.services.wallet import get_or_create_wallet

FORBIDDEN_TOKENS = (
    "smeplug",
    "telecom_abode",
    "telecom_abude",
    "telecom abode",
    "amigo",
    "bbkdata",
    "clubkonnect",
    "vtpass",
    "boltnet",
    "simplug",
    "autosync",
    "mzdata",
    "base_price",
    "cost_price",
    "provider_plan_id",
    "provider_raw",
    "traceback",
    "fatal:",
)


def _assert_no_leaks(payload, *, context: str) -> None:
    text = json.dumps(payload, default=str).lower()
    for token in FORBIDDEN_TOKENS:
        assert token not in text, f"OPSEC LEAK [{token}] found in {context}: {text[:500]}"


def _make_sqlite_db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    return TestingSession


def test_openapi_schema_hides_cost_and_provider_fields_on_public_and_developer_routes():
    schema = app.openapi()
    components = schema.get("components", {}).get("schemas", {})

    data_plan_out = components.get("DataPlanOut", {})
    props = set((data_plan_out.get("properties") or {}).keys())
    for forbidden in ("base_price", "cost_price", "provider", "provider_plan_id", "api_price", "agent_price"):
        assert forbidden not in props, f"DataPlanOut OpenAPI schema exposes {forbidden}"
    assert {"id", "network", "plan_code", "plan_name", "price"}.issubset(props)

    # Confirm /api/v1/data/plans binds DataPlanOut explicitly.
    plans_ref = (
        schema["paths"]["/api/v1/data/plans"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
    )
    assert "DataPlanOut" in json.dumps(plans_ref)

    # Verify ALL public OpenAPI paths/schemas (admin & webhooks excluded via include_in_schema=False)
    # contain zero upstream vendor tokens or internal cost keys.
    for path in schema.get("paths", {}):
        assert not path.startswith("/api/v1/admin"), f"Admin router leaked into public OpenAPI schema: {path}"
        assert "/webhooks" not in path, f"Webhook route leaked into public OpenAPI schema: {path}"
    _assert_no_leaks(schema, context="full public /openapi.json")

    # Verify all /api/v1/developer/* response schemas do not expose internal cost/provider keys.
    for path, methods in schema.get("paths", {}).items():
        if not path.startswith("/api/v1/developer"):
            continue
        for method, op in methods.items():
            resp_200 = (op.get("responses") or {}).get("200") or {}
            ref_dump = json.dumps(resp_200)
            for schema_name, schema_def in components.items():
                if f"#/components/schemas/{schema_name}" in ref_dump:
                    s_props = set((schema_def.get("properties") or {}).keys())
                    for forbidden in ("base_price", "cost_price", "provider", "provider_plan_id"):
                        assert forbidden not in s_props, (
                            f"{method.upper()} {path} ({schema_name}) exposes {forbidden}"
                        )


def test_public_sanitizer_error_meta_and_webhook_network():
    assert sanitize_public_error("[ClubKonnect] HTTP 502: bad gateway") == (
        "Transaction could not be completed. Please try again."
    )
    assert sanitize_public_error("Autosync API key is not configured") == (
        "Transaction could not be completed. Please try again."
    )
    assert sanitize_public_error('Purchase failed: {"provider": "smeplug"}') == (
        "Transaction could not be completed. Please try again."
    )
    assert sanitize_public_error("FATAL: boom\nTraceback (most recent call last):") == (
        "Transaction could not be completed. Please try again."
    )
    assert sanitize_public_error("Insufficient wallet balance.") == "Insufficient wallet balance."

    clean_meta = sanitize_public_meta(
        {
            "plan_name": "smeplug: MTN 1GB SME",
            "recipient_phone": "08012345678",
            "vtpass": {"status": "failed"},
            "primary_error": "clubkonnect timeout",
            "provider_error": "autosync down",
            "provider_reference": "VTPASS_999",
            "raw": {"secret": True},
        }
    )
    assert clean_meta == {"plan_name": "MTN 1GB SME", "recipient_phone": "08012345678"}

    # Aggregator names MUST NEVER leak into webhook data.network.
    tx_data = SimpleNamespace(network="mtn", provider="smeplug", data_plan_code="smeplug:mtn:173")
    assert resolve_public_network(tx_data) == "MTN"

    tx_missing_network = SimpleNamespace(network=None, provider="switch", data_plan_code=None)
    assert resolve_public_network(tx_missing_network) == "UNKNOWN"

    tx_cable = SimpleNamespace(network=None, provider="dstv", data_plan_code=None)
    assert resolve_public_network(tx_cable) == "DSTV"


def test_outbound_developer_webhook_never_leaks_provider_as_network():
    captured: list[dict] = []

    async def _fake_send(url, payload, signature):
        captured.append(payload)

    user = SimpleNamespace(
        id=77,
        is_developer=True,
        webhook_url="https://partner.example.com/hook",
        webhook_secret="whsec_test",
    )
    tx_mtn = SimpleNamespace(
        reference="DEV_77_ORD1",
        status=TransactionStatus.SUCCESS,
        amount=Decimal("450.00"),
        provider="smeplug",
        network="mtn",
        recipient_phone="08012345678",
    )
    tx_unknown = SimpleNamespace(
        reference="DEV_77_ORD2",
        status=TransactionStatus.FAILED,
        amount=Decimal("450.00"),
        provider="telecom_abode",
        network=None,
        recipient_phone="08012345678",
    )

    with patch("app.services.outbound_webhooks._send_webhook_async", side_effect=_fake_send):
        dispatch_developer_webhook(tx_mtn, user)
        dispatch_developer_webhook(tx_unknown, user)

    assert len(captured) == 2
    assert captured[0]["data"]["network"] == "MTN"
    assert captured[1]["data"]["network"] == "UNKNOWN"
    _assert_no_leaks(captured, context="outbound_developer_webhook")


def test_end_to_end_public_retail_developer_and_support_endpoints_have_no_leaks(monkeypatch):
    SessionLocal = _make_sqlite_db()

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)

    try:
        db = SessionLocal()
        dev_secret = "mele_live_opsec_dev_secret_123456"
        user = User(
            email="opsec_user@meledata.ng",
            full_name="OPSEC Tester",
            hashed_password="mock",
            role=UserRole.USER,
            referral_code="OPSEC01",
            is_active=True,
            is_developer=True,
            developer_status="approved",
            api_public_key="mele_pub_opsec_123456",
            api_secret_key_hash=hashlib.sha256(dev_secret.encode("utf-8")).hexdigest(),
        )
        db.add(user)
        db.commit()
        db.refresh(user)

        wallet = get_or_create_wallet(db, user.id)
        wallet.balance = Decimal("10000.00")

        plan = DataPlan(
            network="mtn",
            plan_code="smeplug:mtn:173",
            plan_name="smeplug: MTN 1GB SME (7 Days)",
            data_size="1GB",
            validity="7 Days",
            base_price=Decimal("410.00"),
            display_price=Decimal("470.00"),
            agent_price=Decimal("455.00"),
            api_price=Decimal("450.00"),
            provider="smeplug",
            provider_plan_id="173",
            is_active=True,
        )
        db.add(plan)
        db.commit()
        db.refresh(plan)

        expected_branded = branded_plan_code(plan.id, plan.network)

        # Seed dirty transactions (data + service) to verify /transactions/me, /developer/*/status, and /support/*
        data_tx = Transaction(
            user_id=user.id,
            reference=f"DEV_{user.id}_REF100",
            external_reference="SMEPLUG_EXT_7788",
            network="mtn",
            recipient_phone="08012345678",
            data_plan_code="smeplug:mtn:173",
            amount=Decimal("450.00"),
            cost_price=Decimal("410.00"),
            status=TransactionStatus.SUCCESS,
            tx_type=TransactionType.DATA,
            provider="smeplug",
            provider_plan_id="173",
        )
        failed_data_tx = Transaction(
            user_id=user.id,
            reference="DATA_FAIL_OPSEC_1",
            external_reference="AMIGO_EXT_999",
            network="mtn",
            recipient_phone="08012345678",
            data_plan_code="amigo:mtn:9999",
            amount=Decimal("2200.00"),
            status=TransactionStatus.FAILED,
            tx_type=TransactionType.DATA,
            provider="amigo",
            failure_reason="[Amigo] HTTP 500: upstream amigo wallet empty",
        )
        dirty_service_tx = ServiceTransaction(
            user_id=user.id,
            reference="ELEC_OPSEC_1",
            external_reference="VTPASS_EXT_555",
            tx_type="electricity",
            amount=Decimal("3000.00"),
            status="refunded",
            provider="ikeja-electric",
            customer="1234567890",
            product_code="prepaid",
            failure_reason="[ClubKonnect] HTTP 502 error",
            meta={
                "plan_name": "Ikeja Electric Prepaid",
                "vtpass": {"code": "099"},
                "primary_error": "vtpass timeout",
                "provider_error": "clubkonnect down",
            },
        )
        db.add_all([data_tx, failed_data_tx, dirty_service_tx])
        db.commit()
        user_id = user.id
        role_val = user.role.value
        plan_id = plan.id
        db.close()

        jwt_headers = {"Authorization": f"Bearer {create_access_token(str(user_id), role_val)}"}
        dev_headers = {"X-API-Key": dev_secret}
        support_key = "support_opsec_key_2026"
        monkeypatch.setenv("SUPPORT_LOOKUP_API_KEY", support_key)
        support_headers = {"X-API-Key": support_key}

        # 1. Public GET /api/v1/data/plans
        r_plans = client.get("/api/v1/data/plans")
        assert r_plans.status_code == 200
        plans_body = r_plans.json()
        assert len(plans_body) == 1
        assert plans_body[0]["plan_code"] == expected_branded
        assert plans_body[0]["plan_name"] == "MTN 1GB SME (7 Days)"
        _assert_no_leaks(plans_body, context="GET /api/v1/data/plans")

        # 2. Developer GET /api/v1/developer/data/plans
        r_dev_plans = client.get("/api/v1/developer/data/plans", headers=dev_headers)
        assert r_dev_plans.status_code == 200
        assert r_dev_plans.json()["data"]["plans"][0]["plan_code"] == expected_branded
        _assert_no_leaks(r_dev_plans.json(), context="GET /api/v1/developer/data/plans")

        # 3. Developer GET /api/v1/developer/transaction/status
        r_dev_status = client.get("/api/v1/developer/transaction/status?ref=REF100", headers=dev_headers)
        assert r_dev_status.status_code == 200
        assert r_dev_status.json()["data"]["plan"] == expected_branded
        assert r_dev_status.json()["data"]["network"] == "MTN"
        _assert_no_leaks(r_dev_status.json(), context="GET /api/v1/developer/transaction/status")

        # 4. Support GET /api/v1/developer/support/transaction/status (missing DataPlan + dirty failure_reason)
        r_sup = client.get("/api/v1/developer/support/transaction/status?ref=DATA_FAIL_OPSEC_1", headers=support_headers)
        assert r_sup.status_code == 200
        assert r_sup.json()["data"]["plan"] == "MD-MTN"
        _assert_no_leaks(r_sup.json(), context="GET /api/v1/developer/support/transaction/status")

        # 5. Retail GET /api/v1/transactions/me
        r_txs = client.get("/api/v1/transactions/me", headers=jwt_headers)
        assert r_txs.status_code == 200
        txs_body = r_txs.json()
        _assert_no_leaks(txs_body, context="GET /api/v1/transactions/me")
        for row in txs_body:
            assert row["external_reference"] is None
        data_row = next(r for r in txs_body if r["reference"] == f"DEV_{user_id}_REF100")
        assert data_row["data_plan_code"] == expected_branded

        # 6. Retail POST /api/v1/data/purchase — 404 must NOT echo raw vendor plan_code_input
        r_404 = client.post(
            "/api/v1/data/purchase",
            json={"plan_code": "smeplug:mtn:999999", "phone_number": "08012345678", "network": "mtn"},
            headers=jwt_headers,
        )
        assert r_404.status_code == 404
        assert r_404.json()["detail"] == "Selected data plan not found or unavailable."
        _assert_no_leaks(r_404.json(), context="POST /api/v1/data/purchase 404")

        # 7. Retail POST /api/v1/data/purchase — unhandled crash must NOT leak traceback
        with patch("app.api.v1.endpoints.data._buy_data_impl", side_effect=RuntimeError("boom smeplug")):
            r_500 = client.post(
                "/api/v1/data/purchase",
                json={"plan_code": expected_branded, "phone_number": "08012345678", "network": "mtn"},
                headers=jwt_headers,
            )
            assert r_500.status_code == 500
            _assert_no_leaks(r_500.json(), context="POST /api/v1/data/purchase 500")

        # 8. Retail POST /api/v1/data/purchase — branded code AND legacy code both resolve server-side
        with (
            patch("app.core.database.SessionLocal", SessionLocal),
            patch(
                "app.api.v1.endpoints.data.SMEPlugProvider.purchase_network_data",
                return_value={"status": "failed", "error": "SMEPlug HTTP 500: empty float"},
            ),
        ):
            r_fail_branded = client.post(
                "/api/v1/data/purchase",
                json={"plan_code": expected_branded, "phone_number": "08012345678", "network": "mtn"},
                headers=jwt_headers,
            )
            assert r_fail_branded.status_code == 200
            body_branded = r_fail_branded.json()
            assert body_branded["plan_code"] == expected_branded
            assert "provider_reference" not in body_branded
            _assert_no_leaks(body_branded, context="POST /api/v1/data/purchase branded fail")

            r_fail_legacy = client.post(
                "/api/v1/data/purchase",
                json={"plan_code": "smeplug:mtn:173", "phone_number": "08012345678", "network": "mtn"},
                headers=jwt_headers,
            )
            assert r_fail_legacy.status_code == 200
            assert r_fail_legacy.json()["plan_code"] == expected_branded
            _assert_no_leaks(r_fail_legacy.json(), context="POST /api/v1/data/purchase legacy fail")

        # 9. Developer POST /api/v1/developer/data/purchase — failure error sanitized & branded code accepted
        with (
            patch("app.core.database.SessionLocal", SessionLocal),
            patch(
                "app.api.v1.endpoints.developer.SMEPlugProvider.purchase_network_data",
                return_value={"status": "failed", "error": "Boltnet reported failure"},
            ),
        ):
            r_dev_fail = client.post(
                "/api/v1/developer/data/purchase",
                json={
                    "phone_number": "08012345678",
                    "network": "MTN",
                    "plan_code": expected_branded,
                    "reference": "DEV_FAIL_OPSEC_1",
                },
                headers=dev_headers,
            )
            assert r_dev_fail.status_code == 200
            assert r_dev_fail.json()["status"] is False
            _assert_no_leaks(r_dev_fail.json(), context="POST /api/v1/developer/data/purchase fail")

        assert plan_id > 0
    finally:
        app.dependency_overrides.clear()


def test_channel_based_pricing_strictly_isolates_api_price_to_x_api_key():
    from app.models.user_pricing_override import UserPricingOverride

    SessionLocal = _make_sqlite_db()

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)

    try:
        db = SessionLocal()
        normal_dev_secret = "mele_live_chan_normal_123456"
        agent_dev_secret = "mele_live_chan_agent_123456"

        normal_dev = User(
            email="chan_normal@meledata.ng",
            full_name="Normal With API",
            hashed_password="mock",
            role=UserRole.USER,
            referral_code="CHANN01",
            is_active=True,
            is_developer=True,
            developer_status="approved",
            api_public_key="mele_pub_chan_normal_123456",
            api_secret_key_hash=hashlib.sha256(normal_dev_secret.encode("utf-8")).hexdigest(),
        )
        agent_dev = User(
            email="chan_agent@meledata.ng",
            full_name="Agent With API",
            hashed_password="mock",
            role=UserRole.AGENT,
            referral_code="CHANA01",
            is_active=True,
            is_developer=True,
            developer_status="approved",
            api_public_key="mele_pub_chan_agent_123456",
            api_secret_key_hash=hashlib.sha256(agent_dev_secret.encode("utf-8")).hexdigest(),
        )
        db.add_all([normal_dev, agent_dev])
        db.commit()
        db.refresh(normal_dev)
        db.refresh(agent_dev)

        w_normal = get_or_create_wallet(db, normal_dev.id)
        w_normal.balance = Decimal("5000.00")
        w_agent = get_or_create_wallet(db, agent_dev.id)
        w_agent.balance = Decimal("5000.00")

        plan = DataPlan(
            network="mtn",
            plan_code="smeplug:mtn:555",
            plan_name="MTN 1GB Channel Test",
            data_size="1GB",
            validity="30 Days",
            base_price=Decimal("400.00"),
            display_price=Decimal("500.00"),
            agent_price=Decimal("470.00"),
            api_price=Decimal("450.00"),
            provider="smeplug",
            provider_plan_id="555",
            is_active=True,
        )
        db.add(plan)
        db.commit()
        db.refresh(plan)

        # Give normal_dev an API-only custom override — MUST NOT apply on JWT app/web channel!
        db.add(
            UserPricingOverride(
                user_id=normal_dev.id,
                data_plan_id=plan.id,
                custom_price=Decimal("430.00"),
            )
        )
        db.commit()

        branded = branded_plan_code(plan.id, plan.network)
        normal_jwt = {"Authorization": f"Bearer {create_access_token(str(normal_dev.id), normal_dev.role.value)}"}
        agent_jwt = {"Authorization": f"Bearer {create_access_token(str(agent_dev.id), agent_dev.role.value)}"}
        normal_api = {"X-API-Key": normal_dev_secret}
        agent_api = {"X-API-Key": agent_dev_secret}
        normal_id = normal_dev.id
        agent_id = agent_dev.id
        plan_id = plan.id
        db.close()

        # (a) API-enabled normal user sees RETAIL price in app/web, API price on docs preview & X-API-Key.
        assert Decimal(str(client.get("/api/v1/data/plans", headers=normal_jwt).json()[0]["price"])) == Decimal("500.00")
        assert Decimal(str(client.get("/api/v1/data/plans?role=developer", headers=normal_jwt).json()[0]["price"])) == Decimal("450.00")
        assert Decimal(str(client.get("/api/v1/developer/data/plans", headers=normal_api).json()["data"]["plans"][0]["price"])) == Decimal("430.00")

        # (b) API-enabled agent sees AGENT price in app/web, API price via X-API-Key.
        assert Decimal(str(client.get("/api/v1/data/plans", headers=agent_jwt).json()[0]["price"])) == Decimal("470.00")
        assert Decimal(str(client.get("/api/v1/developer/data/plans", headers=agent_api).json()["data"]["plans"][0]["price"])) == Decimal("450.00")

        with (
            patch("app.core.database.SessionLocal", SessionLocal),
            patch(
                "app.api.v1.endpoints.data.SMEPlugProvider.purchase_network_data",
                return_value={"status": "success", "provider_reference": "OK_1"},
            ),
            patch(
                "app.api.v1.endpoints.developer.SMEPlugProvider.purchase_network_data",
                return_value={"status": "success", "provider_reference": "OK_2"},
            ),
        ):
            # (c) Spoofing ?role=developer on POST /api/v1/data/purchase MUST still charge retail 500.00!
            r_spoof = client.post(
                "/api/v1/data/purchase?role=developer&for_developer=true",
                json={"plan_code": branded, "phone_number": "08012345678", "network": "mtn", "client_request_id": "SPOOF_1"},
                headers=normal_jwt,
            )
            assert r_spoof.status_code == 200

            # App purchase for agent charges agent_price 470.00!
            r_agent_app = client.post(
                "/api/v1/data/purchase?role=developer",
                json={"plan_code": branded, "phone_number": "08012345678", "network": "mtn", "client_request_id": "AG_APP_1"},
                headers=agent_jwt,
            )
            assert r_agent_app.status_code == 200

            # X-API-Key purchases charge api_price / API override (430.00 for normal_dev, 450.00 for agent_dev).
            r_normal_api = client.post(
                "/api/v1/developer/data/purchase",
                json={"plan_id": plan_id, "phone_number": "08012345678", "network": "MTN", "reference": "API_N1"},
                headers=normal_api,
            )
            assert r_normal_api.status_code == 200
            assert Decimal(str(r_normal_api.json()["data"]["amount"])) == Decimal("430.00")

            r_agent_api = client.post(
                "/api/v1/developer/data/purchase",
                json={"plan_id": plan_id, "phone_number": "08012345678", "network": "MTN", "reference": "API_A1"},
                headers=agent_api,
            )
            assert r_agent_api.status_code == 200
            assert Decimal(str(r_agent_api.json()["data"]["amount"])) == Decimal("450.00")

        # Verify actual debited Transaction.amount rows + wallet balances directly in DB.
        db_check = SessionLocal()
        try:
            tx_by_ref = {t.reference: Decimal(str(t.amount)) for t in db_check.query(Transaction).all()}
            assert tx_by_ref[f"DEV_{normal_id}_API_N1"] == Decimal("430.00")
            assert tx_by_ref[f"DEV_{agent_id}_API_A1"] == Decimal("450.00")
            # Confirm app purchases recorded retail 500.00 (normal_dev spoof blocked) & agent 470.00
            app_amounts = sorted(
                amt for ref, amt in tx_by_ref.items() if ref.startswith("DATA_")
            )
            assert app_amounts == [Decimal("470.00"), Decimal("500.00")]

            wn = get_or_create_wallet(db_check, normal_id)
            wa = get_or_create_wallet(db_check, agent_id)
            # normal_dev: 5000 - 500 (app spoof blocked) - 430 (API override) = 4070.00
            assert Decimal(str(wn.balance)) == Decimal("4070.00")
            # agent_dev: 5000 - 470 (agent app) - 450 (API price) + 9.40 (2% agent app commission) = 4089.40
            assert Decimal(str(wa.balance)) == Decimal("4089.40")
        finally:
            db_check.close()
    finally:
        app.dependency_overrides.clear()
