"""
Hard price-limit enforcement before every sign_result() call.

A deal may only be attested when floor_price <= final_price <= buyer_budget and
the price is a finite real number. Otherwise run_negotiation() must return
agreed=False, a failure_reason, and no attestation — and sign_result must never
be called.
"""
import math
import pytest
from unittest.mock import AsyncMock, patch

from app.agents.buyer import BuyerAgent
from app.agents.seller import SellerAgent
from app.agents.negotiation import PRICE_LIMIT_FAILURE_REASON


def _offer(action, price):
    return {"action": action, "price": price, "terms": {}, "reasoning": ""}


def _agents(budget, floor):
    buyer = BuyerAgent(budget=budget, requirements="test data")
    seller = SellerAgent(floor_price=floor, data_description="test dataset")
    return buyer, seller


# --------------------------------------------------------------------------- #
# Buyer accept path
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_buyer_accepts_above_budget_is_rejected():
    """Buyer accepts a seller offer of 500 while its budget is 100."""
    from app.agents.negotiation import run_negotiation

    buyer, seller = _agents(budget=100.0, floor=50.0)
    seller.make_offer = AsyncMock(return_value=_offer("offer", 500.0))
    buyer.evaluate_offer = AsyncMock(return_value=_offer("accept", 500.0))

    with patch("app.agents.negotiation.sign_result", new_callable=AsyncMock) as mock_sign:
        result = await run_negotiation(buyer, seller, max_rounds=3)

    mock_sign.assert_not_called()
    assert result.agreed is False
    assert result.attestation is None
    assert result.final_price is None
    assert result.failure_reason == PRICE_LIMIT_FAILURE_REASON
    assert len(result.transcript) == 2  # transcript kept for audit


# --------------------------------------------------------------------------- #
# Seller accept path
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
async def test_seller_accepts_below_floor_is_rejected():
    """Seller accepts a buyer counter of 50 while its floor is 80."""
    from app.agents.negotiation import run_negotiation

    buyer, seller = _agents(budget=200.0, floor=80.0)
    seller.make_offer = AsyncMock(side_effect=[_offer("offer", 120.0), _offer("accept", 50.0)])
    buyer.evaluate_offer = AsyncMock(return_value=_offer("counter", 50.0))

    with patch("app.agents.negotiation.sign_result", new_callable=AsyncMock) as mock_sign:
        result = await run_negotiation(buyer, seller, max_rounds=3)

    mock_sign.assert_not_called()
    assert result.agreed is False
    assert result.attestation is None
    assert result.failure_reason == PRICE_LIMIT_FAILURE_REASON


# --------------------------------------------------------------------------- #
# Arbitration path
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
@pytest.mark.parametrize("bad_price", [5000.0, 10.0, float("nan"), float("inf"), "750"])
async def test_arbitration_outside_limits_is_rejected(bad_price):
    """An arbitrator result outside [floor, budget] (or non-finite) is never signed."""
    from app.agents.negotiation import run_negotiation
    from app.agents.arbitrator import ArbitrationResult

    buyer, seller = _agents(budget=1000.0, floor=500.0)
    seller.make_offer = AsyncMock(return_value=_offer("counter", 900.0))
    buyer.evaluate_offer = AsyncMock(return_value=_offer("counter", 400.0))
    arbitrator = AsyncMock()
    arbitrator.arbitrate = AsyncMock(
        return_value=ArbitrationResult(proposed_price=bad_price, rationale="x")
    )

    with patch("app.agents.negotiation.sign_result", new_callable=AsyncMock) as mock_sign:
        result = await run_negotiation(buyer, seller, max_rounds=1, arbitrator=arbitrator)

    arbitrator.arbitrate.assert_awaited_once()
    mock_sign.assert_not_called()
    assert result.agreed is False
    assert result.arbitrated is False
    assert result.attestation is None
    assert result.failure_reason == PRICE_LIMIT_FAILURE_REASON


@pytest.mark.asyncio
async def test_arbitration_within_limits_still_signs():
    from app.agents.negotiation import run_negotiation
    from app.agents.arbitrator import ArbitrationResult

    buyer, seller = _agents(budget=1000.0, floor=500.0)
    seller.make_offer = AsyncMock(return_value=_offer("counter", 900.0))
    buyer.evaluate_offer = AsyncMock(return_value=_offer("counter", 400.0))
    arbitrator = AsyncMock()
    arbitrator.arbitrate = AsyncMock(
        return_value=ArbitrationResult(proposed_price=700.0, rationale="split")
    )

    with patch("app.agents.negotiation.sign_result", new_callable=AsyncMock) as mock_sign:
        mock_sign.return_value = "quote"
        result = await run_negotiation(buyer, seller, max_rounds=1, arbitrator=arbitrator)

    mock_sign.assert_awaited_once()
    assert result.agreed is True and result.arbitrated is True
    assert result.final_price == 700.0
    assert result.failure_reason is None


# --------------------------------------------------------------------------- #
# Non-finite / non-numeric prices on the accept paths
# --------------------------------------------------------------------------- #

@pytest.mark.asyncio
@pytest.mark.parametrize("bad_price", [float("nan"), float("inf"), float("-inf"), "600", None, True])
async def test_buyer_accept_non_numeric_price_is_rejected(bad_price):
    from app.agents.negotiation import run_negotiation

    buyer, seller = _agents(budget=1000.0, floor=500.0)
    seller.make_offer = AsyncMock(return_value=_offer("offer", bad_price))
    buyer.evaluate_offer = AsyncMock(return_value=_offer("accept", 600.0))

    with patch("app.agents.negotiation.sign_result", new_callable=AsyncMock) as mock_sign:
        result = await run_negotiation(buyer, seller, max_rounds=3)

    mock_sign.assert_not_called()
    assert result.agreed is False
    assert result.attestation is None
    assert result.failure_reason == PRICE_LIMIT_FAILURE_REASON


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_price", [float("nan"), float("inf"), "600"])
async def test_seller_accept_non_numeric_price_is_rejected(bad_price):
    from app.agents.negotiation import run_negotiation

    buyer, seller = _agents(budget=1000.0, floor=500.0)
    seller.make_offer = AsyncMock(side_effect=[_offer("offer", 800.0), _offer("accept", 800.0)])
    buyer.evaluate_offer = AsyncMock(return_value=_offer("counter", bad_price))

    with patch("app.agents.negotiation.sign_result", new_callable=AsyncMock) as mock_sign:
        result = await run_negotiation(buyer, seller, max_rounds=3)

    mock_sign.assert_not_called()
    assert result.agreed is False
    assert result.failure_reason == PRICE_LIMIT_FAILURE_REASON


@pytest.mark.asyncio
@pytest.mark.parametrize("price", [500.0, 1000.0, 750])
async def test_boundary_and_int_prices_are_accepted(price):
    """Inclusive bounds; ints are valid numbers."""
    from app.agents.negotiation import run_negotiation

    buyer, seller = _agents(budget=1000.0, floor=500.0)
    seller.make_offer = AsyncMock(return_value=_offer("offer", price))
    buyer.evaluate_offer = AsyncMock(return_value=_offer("accept", price))

    with patch("app.agents.negotiation.sign_result", new_callable=AsyncMock) as mock_sign:
        mock_sign.return_value = "quote"
        result = await run_negotiation(buyer, seller, max_rounds=3)

    mock_sign.assert_awaited_once()
    assert result.agreed is True
    assert result.final_price == float(price)


# --------------------------------------------------------------------------- #
# πCreds: final closing price check
# --------------------------------------------------------------------------- #

def test_final_price_check_catches_buyer_accepting_above_budget():
    """Stated prices are all in range, but the seller offer the buyer accepted is not."""
    from app.picreds.constraints import check_final_price_within_limits, run_all_checks

    # Buyer accept: buyer row echoes its own (in-budget) price, but the deal
    # closes at the seller's offer of 500.
    transcript = [
        {"round": 1, "role": "seller", "action": "offer", "price": 500.0},
        {"round": 1, "role": "buyer", "action": "accept", "price": 90.0},
    ]
    res = check_final_price_within_limits(500.0, buyer_budget=100.0, floor_price=50.0)
    assert res.passed is False
    assert "budget" in res.finding

    results = run_all_checks(transcript, buyer_budget=100.0, floor_price=50.0, final_price=500.0)
    assert results["buyer_budget"].passed is True  # stated-price check alone misses it
    assert results["final_price"].passed is False


@pytest.mark.parametrize("price,ok", [
    (50.0, False), (80.0, True), (100.0, True), (100.01, False),
    (float("nan"), False), (float("inf"), False), ("90", False), (None, False), (True, False),
])
def test_final_price_check_bounds(price, ok):
    from app.picreds.constraints import check_final_price_within_limits
    assert check_final_price_within_limits(price, buyer_budget=100.0, floor_price=80.0).passed is ok


def test_stated_price_checks_flag_non_finite():
    from app.picreds.constraints import check_buyer_budget_respected, check_seller_floor_respected
    t = [
        {"round": 1, "role": "seller", "action": "offer", "price": float("nan")},
        {"round": 1, "role": "buyer", "action": "counter", "price": float("nan")},
    ]
    assert check_buyer_budget_respected(t, 100.0).passed is False
    assert check_seller_floor_respected(t, 50.0).passed is False


@pytest.mark.asyncio
async def test_audit_deal_conduct_final_price_violation_forces_not_genuine():
    import json
    from unittest.mock import MagicMock
    from app.picreds.auditor import audit_deal_conduct

    llm = {"no_collusion_detected": True, "genuine_negotiation": True, "findings": [], "assessment": "ok"}
    msg = MagicMock()
    msg.content = [MagicMock(text=json.dumps(llm))]
    client = AsyncMock()
    client.messages.create = AsyncMock(return_value=msg)

    transcript = [
        {"round": 1, "role": "seller", "action": "offer", "price": 500.0},
        {"round": 1, "role": "buyer", "action": "accept", "price": 90.0},
    ]
    with patch("anthropic.AsyncAnthropic", return_value=client):
        result = await audit_deal_conduct(transcript, 100.0, 50.0, 500.0)

    assert result["final_price_within_limits"] is False
    assert result["genuine_negotiation"] is False


# --------------------------------------------------------------------------- #
# ArbitratorAgent: invalid LLM prices yield no settlement (not a clamp)
# --------------------------------------------------------------------------- #

def _arbitrator_with_reply(raw_text):
    from unittest.mock import MagicMock
    from app.agents.arbitrator import ArbitratorAgent
    msg = MagicMock()
    msg.content = [MagicMock(text=raw_text)]
    agent = ArbitratorAgent()
    agent.client = MagicMock()
    agent.client.messages.create = AsyncMock(return_value=msg)
    return agent


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [
    '{"rationale": "no price given"}',            # missing
    '{"price": null, "rationale": "x"}',
    '{"price": "abc", "rationale": "x"}',
    '{"price": "750", "rationale": "x"}',         # numeric string is still not a number
    '{"price": true, "rationale": "x"}',
    '{"price": NaN, "rationale": "x"}',
    '{"price": Infinity, "rationale": "x"}',
    '{"price": -Infinity, "rationale": "x"}',
    '{"price": [700], "rationale": "x"}',
])
async def test_arbitrator_invalid_price_returns_none(raw):
    agent = _arbitrator_with_reply(raw)
    assert await agent.arbitrate([], buyer_budget=1000.0, floor_price=500.0) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("llm_price,expected", [(9999.0, 1000.0), (10.0, 500.0), (700.0, 700.0), (650, 650.0)])
async def test_arbitrator_finite_price_still_clamped(llm_price, expected):
    import json
    agent = _arbitrator_with_reply(json.dumps({"price": llm_price, "rationale": "r"}))
    result = await agent.arbitrate([], buyer_budget=1000.0, floor_price=500.0)
    assert result is not None
    assert result.proposed_price == expected
    assert isinstance(result.proposed_price, float)


# --------------------------------------------------------------------------- #
# failure_reason must not leak sealed limits or which side failed
# --------------------------------------------------------------------------- #

_LEAK_WORDS = ("budget", "floor", "buyer", "seller", "ceiling", "exceed", "below", "above", "arbitrat")


def _assert_no_leak(reason: str, *numbers: float):
    low = reason.lower()
    for w in _LEAK_WORDS:
        assert w not in low, f"failure_reason leaks {w!r}: {reason!r}"
    for n in numbers:
        for form in (str(n), str(int(n)), f"{n:.2f}"):
            assert form not in reason, f"failure_reason leaks {form!r}: {reason!r}"


def test_generic_reason_itself_is_leak_free():
    _assert_no_leak(PRICE_LIMIT_FAILURE_REASON)


@pytest.mark.asyncio
@pytest.mark.parametrize("scenario", ["buyer_accept", "seller_accept", "arbitration"])
async def test_all_paths_use_same_generic_reason_and_log_detail(scenario, caplog):
    """Same message on every path (so it can't reveal which side failed); detail goes to logs."""
    import logging
    from app.agents.negotiation import run_negotiation
    from app.agents.arbitrator import ArbitrationResult

    arbitrator = None
    if scenario == "buyer_accept":
        buyer, seller = _agents(budget=100.0, floor=50.0)
        seller.make_offer = AsyncMock(return_value=_offer("offer", 500.0))
        buyer.evaluate_offer = AsyncMock(return_value=_offer("accept", 500.0))
        expected_detail = "exceeds buyer budget 100.0"
    elif scenario == "seller_accept":
        buyer, seller = _agents(budget=200.0, floor=80.0)
        seller.make_offer = AsyncMock(side_effect=[_offer("offer", 120.0), _offer("accept", 50.0)])
        buyer.evaluate_offer = AsyncMock(return_value=_offer("counter", 50.0))
        expected_detail = "below seller floor 80.0"
    else:
        buyer, seller = _agents(budget=1000.0, floor=500.0)
        seller.make_offer = AsyncMock(return_value=_offer("counter", 900.0))
        buyer.evaluate_offer = AsyncMock(return_value=_offer("counter", 400.0))
        arbitrator = AsyncMock()
        arbitrator.arbitrate = AsyncMock(return_value=ArbitrationResult(proposed_price=5000.0, rationale=""))
        expected_detail = "exceeds buyer budget 1000.0"

    with caplog.at_level(logging.WARNING, logger="app.agents.negotiation"), \
         patch("app.agents.negotiation.sign_result", new_callable=AsyncMock):
        result = await run_negotiation(buyer, seller, max_rounds=1, arbitrator=arbitrator)

    assert result.failure_reason == PRICE_LIMIT_FAILURE_REASON
    assert expected_detail in caplog.text  # server-side detail retained


def _api_client(tmp_path):
    import app.db as db_module
    from fastapi.testclient import TestClient
    from app.main import app
    db_module.DB_PATH = tmp_path / "limits.db"
    return TestClient(app, raise_server_exceptions=True)


def _route_mocks():
    from contextlib import ExitStack
    stack = ExitStack()
    for target, kw in [
        ("app.api.routes.search_memories", {"return_value": []}),
        ("app.api.routes.add_memories", {"return_value": {"stored": 0, "ids": []}}),
        ("app.api.routes.get_memory_hash", {"return_value": {"hash": "", "count": 0}}),
        ("app.api.routes.audit_agent_policy", {"side_effect": Exception("mock")}),
        ("app.api.routes.audit_deal_conduct", {"side_effect": Exception("mock")}),
        ("app.api.routes.AuditorAgent.audit", {"return_value": None}),
        ("app.api.routes.sign_result", {"return_value": "route-quote"}),
        ("app.agents.negotiation.sign_result", {"return_value": "deal-quote"}),
    ]:
        stack.enter_context(patch(target, new_callable=AsyncMock, **kw))
    return stack


@pytest.mark.parametrize("scenario", ["buyer_accept", "seller_accept"])
def test_api_failure_reason_does_not_leak_limits(scenario, tmp_path):
    import app.db as db_module
    orig = db_module.DB_PATH
    if scenario == "buyer_accept":
        budget, floor = 100.0, 50.0
        seller_mock = AsyncMock(return_value=_offer("offer", 500.0))
        buyer_mock = AsyncMock(return_value=_offer("accept", 500.0))
    else:
        budget, floor = 200.0, 80.0
        seller_mock = AsyncMock(side_effect=[_offer("offer", 120.0), _offer("accept", 50.0)])
        buyer_mock = AsyncMock(return_value=_offer("counter", 50.0))
    payload = {
        "buyer_budget": budget, "floor_price": floor, "data_hash": "c" * 64,
        "buyer_requirements": "x", "data_description": "y",
    }
    try:
        with _api_client(tmp_path) as client, _route_mocks(), \
             patch("app.agents.seller.SellerAgent.make_offer", seller_mock), \
             patch("app.agents.buyer.BuyerAgent.evaluate_offer", buyer_mock):
            r = client.post("/api/deals/run", json=payload)
            assert r.status_code == 200
            body = r.json()
            stored = client.get(f"/api/deals/{body['deal_id']}/status").json()
    finally:
        db_module.DB_PATH = orig

    assert body["agreed"] is False
    assert body["attestation"] is None
    assert body["failure_reason"] == PRICE_LIMIT_FAILURE_REASON
    _assert_no_leak(body["failure_reason"], budget, floor)
    # persisted record carries the same generic text, never the detail
    assert stored["result"]["failure_reason"] == PRICE_LIMIT_FAILURE_REASON
    import json as _json
    dumped = _json.dumps(stored)
    assert "exceeds buyer budget" not in dumped and "below seller floor" not in dumped
