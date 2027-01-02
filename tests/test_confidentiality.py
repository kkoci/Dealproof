"""
Sealed values stay sealed.

  - An agent's reasoning never reaches the other agent, API responses, stored
    deal records or logs. Agents see only {action, price, terms}.
  - buyer_budget / floor_price never appear in findings, credentials,
    responses, stored records or logs.

Limits use distinctive decimals (987.65 / 612.34) so a substring search can't
false-positive on hex hashes, uuids or quotes.
"""
import asyncio
import hashlib
import json
import logging
import pytest
from unittest.mock import AsyncMock, MagicMock, patch

BUDGET, FLOOR = 987.65, 612.34
LIMIT_STRINGS = ("987.65", "612.34")
BUYER_SECRET = "BUYER-PRIVATE-REASONING my ceiling is 987.65"
SELLER_SECRET = "SELLER-PRIVATE-REASONING my floor is 612.34"
SECRETS = LIMIT_STRINGS + ("BUYER-PRIVATE-REASONING", "SELLER-PRIVATE-REASONING")
BUYER_TERMS = {"access_scope": "full", "duration_days": 365}


def _msg(obj):
    m = MagicMock()
    m.content = [MagicMock(text=json.dumps(obj))]
    return m


def _assert_clean(blob: str, where: str, secrets=SECRETS):
    for s in secrets:
        assert s not in blob, f"{where} leaks {s!r}"


@pytest.fixture()
def tmp_db(tmp_path):
    import app.db as db_module
    orig = db_module.DB_PATH
    db_module.DB_PATH = tmp_path / "conf.db"
    yield
    db_module.DB_PATH = orig


# --------------------------------------------------------------------------- #
# Unit level
# --------------------------------------------------------------------------- #

def test_api_transcript_schema_has_no_reasoning():
    from app.api.schemas import NegotiationRound
    assert "reasoning" not in NegotiationRound.model_fields


@pytest.mark.parametrize("passed", [True, False])
def test_findings_are_check_name_and_status_only(passed):
    from app.picreds.constraints import run_all_checks
    if passed:
        t = [{"round": 1, "role": "seller", "action": "offer", "price": 800.0},
             {"round": 1, "role": "buyer", "action": "accept", "price": 800.0}]
        final = 800.0
    else:
        t = [{"round": 1, "role": "seller", "action": "offer", "price": 100.0},
             {"round": 1, "role": "buyer", "action": "counter", "price": 5000.0},
             {"round": 2, "role": "seller", "action": "counter", "price": 4000.0},
             {"round": 2, "role": "buyer", "action": "counter", "price": 200.0}]
        final = 5000.0
    results = run_all_checks(t, buyer_budget=BUDGET, floor_price=FLOOR, final_price=final)
    status = "PASSED" if passed else "FAILED"
    for r in results.values():
        assert r.finding == f"{r.check_name}: {status}"
        _assert_clean(repr(r.evidence), f"{r.check_name} evidence")


@pytest.mark.asyncio
async def test_conduct_credential_drops_llm_free_text():
    from app.picreds.auditor import audit_deal_conduct
    client = MagicMock()
    client.messages.create = AsyncMock(return_value=_msg({
        "no_collusion_detected": True, "genuine_negotiation": True,
        "findings": ["buyer stayed under 987.65, seller above 612.34"],
        "assessment": "limits 987.65 / 612.34 respected",
    }))
    t = [{"round": 1, "role": "seller", "action": "offer", "price": 800.0},
         {"round": 1, "role": "buyer", "action": "accept", "price": 800.0}]
    with patch("anthropic.AsyncAnthropic", return_value=client):
        result = await audit_deal_conduct(t, BUDGET, FLOOR, 800.0)
    assert "llm_findings" not in result and "assessment" not in result
    assert result["no_collusion_detected"] is True and result["genuine_negotiation"] is True
    _assert_clean(json.dumps(result), "conduct credential")


@pytest.mark.asyncio
async def test_auditor_agent_is_never_shown_limits():
    from app.agents.auditor import AuditorAgent
    agent = AuditorAgent()
    agent.client = MagicMock()
    agent.client.messages.create = AsyncMock(return_value=_msg({"genuine_negotiation": True, "summary": "ok"}))
    t = [{"round": 1, "role": "seller", "action": "offer", "price": 800.0}]
    report = await agent.audit(t, final_price=800.0)
    assert report.final_price == 800.0
    _assert_clean(json.dumps(agent.client.messages.create.await_args.kwargs, default=str), "auditor prompt")


def test_policy_audit_input_and_code_hash_use_sealed_prompt():
    """The policy credential is derived from a prompt with limits redacted, and its
    code_hash is over that redacted prompt (a hash of a low-entropy number is
    brute-forceable, so hashing the real prompt would leak the limit)."""
    from app.agents.buyer import BuyerAgent
    from app.agents.seller import SellerAgent
    b = BuyerAgent(budget=BUDGET, requirements="req")
    s = SellerAgent(floor_price=FLOOR, data_description="desc")
    assert "987.65" in b.system_prompt and "612.34" in s.system_prompt  # agents still get their own limits
    _assert_clean(b.sealed_system_prompt, "buyer sealed prompt")
    _assert_clean(s.sealed_system_prompt, "seller sealed prompt")
    assert "[SEALED]" in b.sealed_system_prompt and "[SEALED]" in s.sealed_system_prompt


@pytest.mark.asyncio
async def test_agents_receive_only_action_price_terms():
    from app.agents.buyer import BuyerAgent
    from app.agents.seller import SellerAgent
    from app.agents.negotiation import run_negotiation

    buyer = BuyerAgent(budget=BUDGET, requirements="r")
    seller = SellerAgent(floor_price=FLOOR, data_description="d")
    buyer.client, seller.client = MagicMock(), MagicMock()
    seller.client.messages.create = AsyncMock(side_effect=[
        _msg({"action": "offer", "price": 900.0, "terms": {}, "reasoning": SELLER_SECRET}),
        _msg({"action": "counter", "price": 880.0, "terms": {}, "reasoning": SELLER_SECRET}),
        _msg({"action": "counter", "price": 870.0, "terms": {}, "reasoning": SELLER_SECRET}),
    ])
    buyer.client.messages.create = AsyncMock(side_effect=[
        _msg({"action": "counter", "price": 700.0, "terms": {}, "reasoning": BUYER_SECRET}),
        _msg({"action": "reject", "price": 700.0, "terms": {}, "reasoning": BUYER_SECRET}),
    ])
    await run_negotiation(buyer, seller, max_rounds=2)

    def contents(mock):
        out = []
        for call in mock.await_args_list:
            for m in call.kwargs["messages"]:
                out.append(m["content"])
        return out

    seller_inputs, buyer_inputs = contents(seller.client.messages.create), contents(buyer.client.messages.create)
    assert buyer_inputs and seller_inputs
    _assert_clean("\n".join(seller_inputs), "seller input", ("BUYER-PRIVATE-REASONING", "987.65"))
    _assert_clean("\n".join(buyer_inputs), "buyer input", ("SELLER-PRIVATE-REASONING", "612.34"))
    # No reasoning key at all, in either direction (own history included)
    assert all("reasoning" not in c for c in seller_inputs + buyer_inputs)


# --------------------------------------------------------------------------- #
# End-to-end: a SUCCESSFUL deal with πCreds + Auditor on
# --------------------------------------------------------------------------- #

def test_successful_deal_with_credentials_keeps_limits_and_reasoning_private(tmp_db, caplog):
    import app.db as db
    from fastapi.testclient import TestClient
    from app.main import app

    calls = {"buyer": [], "seller": [], "policy": [], "conduct": [], "auditor": []}
    seller_replies = iter([
        {"action": "offer", "price": 900.0, "terms": {"access_scope": "full", "duration_days": 30}, "reasoning": SELLER_SECRET},
        # seller accepts the buyer's 800 counter while (unreliably) restating its own 900
        {"action": "accept", "price": 900.0, "terms": {}, "reasoning": SELLER_SECRET},
    ])

    async def dispatch(**kw):
        system = kw.get("system", "")
        first = kw["messages"][0]["content"] if kw.get("messages") else ""
        if system.startswith("You are a data seller agent"):
            calls["seller"].append(kw)
            return _msg(next(seller_replies))
        if system.startswith("You are a data buyer agent"):
            calls["buyer"].append(kw)
            return _msg({"action": "counter", "price": 800.0, "terms": BUYER_TERMS, "reasoning": BUYER_SECRET})
        if "enumerate the rules" in first:
            calls["policy"].append(kw)
            return _msg({"claims": ["Bound by a sealed price limit"], "hard_constraints": ["sealed limit"],
                         "guidelines": [], "assessment": "A negotiation agent with a sealed limit."})
        if "qualitative conduct" in first:
            calls["conduct"].append(kw)
            return _msg({"no_collusion_detected": True, "genuine_negotiation": True,
                         "findings": ["buyer under 987.65; seller above 612.34"],
                         "assessment": "987.65 / 612.34 respected. " + BUYER_SECRET})
        if "neutral compliance auditor" in first:
            calls["auditor"].append(kw)
            return _msg({"genuine_negotiation": True, "summary": "Two-step negotiation with a real concession."})
        raise AssertionError(f"unexpected LLM call: {first[:80]!r}")

    client_mock = MagicMock()
    client_mock.messages.create = AsyncMock(side_effect=dispatch)
    payload = {"buyer_budget": BUDGET, "floor_price": FLOOR, "data_hash": "c" * 64,
               "buyer_requirements": "tabular sales data", "data_description": "2024 sales ledger"}

    with caplog.at_level(logging.DEBUG), \
         patch("anthropic.AsyncAnthropic", return_value=client_mock), \
         patch("app.api.routes.search_memories", new_callable=AsyncMock, return_value=[]) as mock_search, \
         patch("app.api.routes.add_memories", new_callable=AsyncMock, return_value={"stored": 1}) as mock_add, \
         patch("app.api.routes.get_memory_hash", new_callable=AsyncMock, return_value={"hash": "", "count": 0}), \
         patch("app.agents.signing.sign_result", new_callable=AsyncMock,
               side_effect=["deal-quote", "evidence-quote"]) as mock_sign, \
         TestClient(app, raise_server_exceptions=True) as client:
        r = client.post("/api/deals/run", json=payload)
        body = r.json()
        status = client.get(f"/api/deals/{body['deal_id']}/status").json()

    stored = asyncio.run(db.get_deal(body["deal_id"]))

    # --- the deal succeeded, with credentials, at the buyer's counter (not the seller's stated 900)
    assert r.status_code == 200
    assert body["agreed"] is True and body["failure_reason"] is None
    assert body["final_price"] == 800.0 and body["terms"] == BUYER_TERMS
    assert body["picreds_attested"] is True and len(body["picreds"]) == 3
    assert body["audit_report"]["genuine_negotiation"] is True
    assert body["attestation"] == "evidence-quote"

    # --- exact signed payloads: both signatures cover the same validated 800.0
    first, second = mock_sign.await_args_list
    assert first.args[0] == {"final_price": 800.0, "terms": BUYER_TERMS}
    assert second.args[0] == {
        "final_price": 800.0, "terms": BUYER_TERMS,
        "memory_hash": ":", "memory_hash_post": ":",  # empty sidecar hashes joined with ":"
        "picreds_hash": body["picreds_hash"], "picreds_attested": True,
        "audit_credential_hash": body["audit_report"]["credential_hash"],
    }

    # --- response, /status, stored record (result + payload), logs, memory writes
    _assert_clean(json.dumps(body), "response")
    _assert_clean(json.dumps(status), "/status")
    _assert_clean(json.dumps(stored, default=str), "stored record")
    _assert_clean(caplog.text, "logs")
    _assert_clean(json.dumps([c.args for c in mock_add.await_args_list], default=str), "memory writes")
    # Memory search queries go to the sidecar and on to a third-party embedding API,
    # and pick what each agent recalls — they must not carry either side's limit.
    assert mock_search.await_count == 2
    _assert_clean(json.dumps([c.args for c in mock_search.await_args_list], default=str), "memory search queries")
    assert all("reasoning" not in row for row in body["transcript"])
    assert all("reasoning" not in row for row in status["result"]["transcript"])

    # --- the other agent's input
    seller_in = json.dumps([c["messages"] for c in calls["seller"]])
    buyer_in = json.dumps([c["messages"] for c in calls["buyer"]])
    _assert_clean(seller_in, "seller input", ("BUYER-PRIVATE-REASONING", "987.65"))
    _assert_clean(buyer_in, "buyer input", ("SELLER-PRIVATE-REASONING", "612.34"))
    assert "reasoning" not in seller_in and "reasoning" not in buyer_in

    # --- credential generators: policy + auditor never see limits or reasoning
    _assert_clean(json.dumps([c["messages"] for c in calls["policy"]]), "policy auditor input")
    _assert_clean(json.dumps([c["messages"] for c in calls["auditor"]]), "auditor input")
    # policy code_hash is over the sealed prompt
    policy_creds = [p for p in body["picreds"] if p["credential_type"] == "policy"]
    assert all(len(p["code_hash"]) == 64 for p in policy_creds)


def test_two_step_flow_scrubs_limits_from_stored_payload(tmp_db):
    """POST /api/deals must store limits until negotiation; afterwards they are removed."""
    import app.db as db
    from fastapi.testclient import TestClient
    from app.main import app

    payload = {"buyer_budget": BUDGET, "floor_price": FLOOR, "data_hash": "c" * 64,
               "buyer_requirements": "x", "data_description": "y"}
    with patch("app.api.routes.search_memories", new_callable=AsyncMock, return_value=[]), \
         patch("app.api.routes.add_memories", new_callable=AsyncMock, return_value={}), \
         patch("app.api.routes.get_memory_hash", new_callable=AsyncMock, return_value={"hash": ""}), \
         patch("app.api.routes.audit_agent_policy", side_effect=Exception("off")), \
         patch("app.api.routes.audit_deal_conduct", side_effect=Exception("off")), \
         patch("app.api.routes.AuditorAgent.audit", new_callable=AsyncMock, return_value=None), \
         patch("app.agents.signing.sign_result", new_callable=AsyncMock, return_value="q"), \
         patch("app.agents.buyer.BuyerAgent.evaluate_offer", new_callable=AsyncMock,
               return_value={"action": "accept", "price": 800.0, "terms": {}, "reasoning": ""}), \
         patch("app.agents.seller.SellerAgent.make_offer", new_callable=AsyncMock,
               return_value={"action": "offer", "price": 800.0, "terms": {}, "reasoning": ""}), \
         TestClient(app) as client:
        deal_id = client.post("/api/deals", json=payload).json()["deal_id"]
        before = asyncio.run(db.get_deal(deal_id))
        assert before["payload"]["buyer_budget"] == BUDGET  # needed until negotiation runs
        r = client.post(f"/api/deals/{deal_id}/negotiate")
        assert r.json()["agreed"] is True

    after = asyncio.run(db.get_deal(deal_id))
    _assert_clean(json.dumps(after, default=str), "stored record after negotiation")


def test_run_endpoint_never_stores_limits(tmp_db):
    import app.db as db
    from fastapi.testclient import TestClient
    from app.main import app

    payload = {"buyer_budget": BUDGET, "floor_price": FLOOR, "data_hash": "c" * 64,
               "buyer_requirements": "x", "data_description": "y"}
    with patch("app.api.routes.search_memories", new_callable=AsyncMock, return_value=[]), \
         patch("app.api.routes.get_memory_hash", new_callable=AsyncMock, return_value={"hash": ""}), \
         patch("app.agents.buyer.BuyerAgent.evaluate_offer", new_callable=AsyncMock,
               return_value={"action": "reject", "price": None, "terms": {}, "reasoning": BUYER_SECRET}), \
         patch("app.agents.seller.SellerAgent.make_offer", new_callable=AsyncMock,
               return_value={"action": "offer", "price": 800.0, "terms": {}, "reasoning": SELLER_SECRET}), \
         TestClient(app) as client:
        body = client.post("/api/deals/run", json=payload).json()
    assert body["agreed"] is False
    _assert_clean(json.dumps(asyncio.run(db.get_deal(body["deal_id"])), default=str), "stored record")
    _assert_clean(json.dumps(body), "response")
