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
    assert result.failure_reason and "budget" in result.failure_reason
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
    assert result.failure_reason and "floor" in result.failure_reason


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
    assert result.failure_reason and "arbitrat" in result.failure_reason.lower()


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
    assert result.failure_reason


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
    assert result.failure_reason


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
