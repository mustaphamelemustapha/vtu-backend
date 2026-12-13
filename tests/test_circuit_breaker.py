from app.services.circuit_breaker import (
    is_circuit_open,
    record_provider_outcome,
    reset_circuit_breakers,
    select_provider_with_circuit_breaker,
)


def test_circuit_breaker_opens_routes_to_fallback_and_resets():
    reset_circuit_breakers()

    # User-input errors must not trip the circuit
    for _ in range(6):
        record_provider_outcome("amigo", {"status": "failed", "error": "Invalid phone number"})
    assert is_circuit_open("amigo") is False

    # 4 provider failures -> still closed; 5th -> opens
    for _ in range(4):
        record_provider_outcome("amigo", {"status": "failed", "error": "Upstream gateway error"})
    assert is_circuit_open("amigo") is False

    record_provider_outcome("amigo", {"status": "failed", "error": "Upstream gateway error"})
    assert is_circuit_open("amigo") is True

    # Routes directly to healthy fallback
    prov, plan_id, bypassed = select_provider_with_circuit_breaker("amigo", "1001", "mzdata", "995")
    assert prov == "mzdata"
    assert plan_id == "995"
    assert bypassed is True

    # If no fallback is set, still returns primary
    prov2, plan_id2, bypassed2 = select_provider_with_circuit_breaker("amigo", "1001", None, None)
    assert prov2 == "amigo"
    assert bypassed2 is False

    # Success resets the circuit
    record_provider_outcome("amigo", {"status": "success"})
    assert is_circuit_open("amigo") is False

    # Transport timeouts in pending state also trip the circuit
    for _ in range(5):
        record_provider_outcome("smeplug", {"status": "pending", "error": "ReadTimeout timed out"})
    assert is_circuit_open("smeplug") is True

    reset_circuit_breakers()
