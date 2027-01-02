"""
Public records: limits, terms, stored deals and error text.

  1. buyer_budget / floor_price must be finite, positive JSON numbers no larger
     than MAX_DEAL_AMOUNT (1e12), checked before any float conversion. sign_deal
     enforces the same maximum.
  2. terms has an explicit public schema (access_scope: fixed choice,
     duration_days: bounded int). Everything else is dropped before it reaches
     the other agent, the signed payload, responses, storage, logs or memory.
  3. /status sanitises previously stored (old-format) records on read.
  4. audit_error is a generic message, never exception text.
  5. The second signing step in routes.py (evidence re-attestation) refuses a
     bad price on its own, without relying on the earlier gate.

Secrets use distinctive values so substring searches cannot false-positive.
"""
import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

BUDGET, FLOOR = 987.65, 612.34
TERMS_SECRET = "TERMS-SMUGGLED-NOTE"
REASONING_SECRET = "TERMS-SMUGGLED-REASONING"
SECRETS = ("987.65", "612.34", TERMS_SECRET, REASONING_SECRET)

GOOD_TERMS = {"access_scope": "full", "duration_days": 30}


def _dirty_terms(**extra):
    """Agent terms that try to carry the limits, reasoning and nested data."""
    t = {
        "access_scope": "full",
        "duration_days": 30,
        "floor_price": FLOOR,
        "buyer_budget": BUDGET,
        "reasoning": REASONING_SECRET,
        "note": TERMS_SECRET,
        "nested": {"floor_price": FLOOR, "note": TERMS_SECRET},
        "list": [BUDGET, TERMS_SECRET],
    }
    t.update(extra)
    return t


def _assert_clean(blob: str, where: str, secrets=SECRETS):
    for s in secrets:
        assert s not in blob, f"{where} leaks {s!r}"


def _msg(obj):
    m = MagicMock()
    m.content = [MagicMock(text=json.dumps(obj))]
    return m


@pytest.fixture()
def tmp_db(tmp_path):
    import app.db as db_module
    orig = db_module.DB_PATH
    db_module.DB_PATH = tmp_path / "public.db"
    yield
    db_module.DB_PATH = orig


def _base_payload(**over):
    p = {"buyer_budget": 1000.0, "floor_price": 500.0, "data_hash": "c" * 64,
         "buyer_requirements": "x", "data_description": "y"}
    p.update(over)
    return p


# =========================================================================== #
# 1. Budget / floor validation
# =========================================================================== #

@pytest.mark.parametrize("field", ["buyer_budget", "floor_price"])
@pytest.mark.parametrize("raw", [
    "NaN", "Infinity", "-Infinity", "1e400",        # non-finite JSON literals
    "-5", "-0.01",                                   # negative
    "1000000000001", "1e13",                         # above 1e12
    "1" + "0" * 400,                                 # huge int: must not hit float()
    '"1000"', "true", "null", "[1000]", '{"v": 1}',  # not a number
])
def test_schema_rejects_bad_limits_in_raw_json(field, raw, tmp_db):
    from fastapi.testclient import TestClient
    from app.main import app

    body = json.dumps(_base_payload(**{field: "__RAW__"})).replace('"__RAW__"', raw)
    with patch("app.api.routes.run_negotiation", new_callable=AsyncMock) as mock_neg, \
         TestClient(app) as client:
        r = client.post("/api/deals/run", content=body,
                        headers={"Content-Type": "application/json"})
        r2 = client.post("/api/deals", content=body,
                         headers={"Content-Type": "application/json"})
    assert r.status_code == 422, raw
    assert r2.status_code == 422, raw
    mock_neg.assert_not_called()
    # 422 body is plain JSON and never echoes the submitted value
    for resp in (r, r2):
        errors = resp.json()["detail"]
        assert errors and all(set(e) == {"loc", "msg", "type"} for e in errors)


@pytest.mark.parametrize("value", [1e12, 10**12, 1, 0.01])
def test_schema_accepts_limits_up_to_max(value):
    from app.api.schemas import DealCreate
    d = DealCreate(**_base_payload(buyer_budget=value, floor_price=value))
    assert d.buyer_budget == float(value) and d.floor_price == float(value)


def test_max_deal_amount_is_shared():
    from app.agents import signing
    from app.api import schemas
    assert signing.MAX_DEAL_AMOUNT == 1e12
    assert schemas.MAX_DEAL_AMOUNT is signing.MAX_DEAL_AMOUNT


def test_is_finite_number_handles_huge_ints():
    from app.picreds.constraints import is_finite_number
    from app.agents.moves import parse_price
    assert is_finite_number(10**400) is False  # no OverflowError
    assert parse_price(10**400) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("price,budget,floor", [
    (1.5e12, 2e12, 1.0),        # budget above max
    (1.5e12, 2e12, 1.2e12),     # both limits above max
    (10.0, 100.0, -5.0),        # negative floor
    (-1.0, 100.0, -5.0),        # negative price within negative limits
    (0.0, 100.0, 0.0),          # zero floor / zero price
    (10**400, 10**401, 1.0),    # huge ints
])
async def test_sign_deal_enforces_limit_bounds(price, budget, floor):
    from app.agents.signing import sign_deal, DealRefused
    with patch("app.agents.signing.sign_result", new_callable=AsyncMock) as mock_sign:
        with pytest.raises(DealRefused):
            await sign_deal(price, {}, buyer_budget=budget, floor_price=floor)
    mock_sign.assert_not_called()


@pytest.mark.asyncio
async def test_sign_deal_accepts_max_amount():
    from app.agents.signing import sign_deal
    with patch("app.agents.signing.sign_result", new_callable=AsyncMock, return_value="q") as mock_sign:
        price, terms, quote = await sign_deal(1e12, GOOD_TERMS, buyer_budget=1e12, floor_price=1e12)
    assert (price, terms, quote) == (1e12, GOOD_TERMS, "q")
    assert mock_sign.await_args.args[0] == {"final_price": 1e12, "terms": GOOD_TERMS}


# =========================================================================== #
# 2. Public terms schema
# =========================================================================== #

def test_public_terms_keeps_only_schema_fields():
    from app.agents.terms import public_terms
    assert public_terms(_dirty_terms()) == GOOD_TERMS


@pytest.mark.parametrize("raw,expected", [
    ({"access_scope": "full", "duration_days": 365}, {"access_scope": "full", "duration_days": 365}),
    ({"access_scope": "subset"}, {"access_scope": "subset"}),
    ({"access_scope": "sample", "duration_days": 1}, {"access_scope": "sample", "duration_days": 1}),
    ({"access_scope": "full dataset"}, {}),                 # free text, not a fixed choice
    ({"access_scope": "read-only, no redistribution"}, {}),
    ({"access_scope": "FULL"}, {}),
    ({"access_scope": 1}, {}),
    ({"access_scope": ["full"]}, {}),
    ({"duration_days": "365"}, {}),                          # string, never coerced
    ({"duration_days": True}, {}),                           # bool is not an int here
    ({"duration_days": 30.5}, {}),
    ({"duration_days": float("nan")}, {}),
    ({"duration_days": 0}, {}),
    ({"duration_days": -1}, {}),
    ({"duration_days": 3651}, {}),
    ({"duration_days": 10**400}, {}),
    ({"duration_days": {"v": 30}}, {}),
    ({"floor_price": 612.34, "reasoning": "x", "extra": 1}, {}),
    (None, {}), ("full", {}), ([("access_scope", "full")], {}), (42, {}),
])
def test_public_terms_cases(raw, expected):
    from app.agents.terms import public_terms
    assert public_terms(raw) == expected


def test_public_terms_returns_a_new_dict():
    from app.agents.terms import public_terms
    raw = {"access_scope": "full"}
    out = public_terms(raw)
    out["x"] = 1
    assert raw == {"access_scope": "full"}


@pytest.mark.parametrize("agent_kind", ["buyer", "seller"])
def test_agent_parsers_drop_non_schema_terms(agent_kind):
    from app.agents.buyer import BuyerAgent
    from app.agents.seller import SellerAgent
    with patch("anthropic.AsyncAnthropic"):
        agent = BuyerAgent(budget=BUDGET, requirements="r") if agent_kind == "buyer" \
            else SellerAgent(floor_price=FLOOR, data_description="d")
    parsed = agent._parse_response(json.dumps(
        {"action": "counter", "price": 700.0, "terms": _dirty_terms(), "reasoning": "r"}))
    assert parsed["terms"] == GOOD_TERMS


def test_public_move_sanitises_terms():
    from app.agents.moves import public_move
    move = {"action": "offer", "price": 700.0, "terms": _dirty_terms(), "reasoning": "r"}
    assert public_move(move) == {"action": "offer", "price": 700.0, "terms": GOOD_TERMS}


@pytest.mark.parametrize("agent_kind", ["buyer", "seller"])
def test_agent_prompts_describe_the_fixed_terms_schema(agent_kind):
    from app.agents.buyer import BuyerAgent
    from app.agents.seller import SellerAgent
    with patch("anthropic.AsyncAnthropic"):
        agent = BuyerAgent(budget=BUDGET, requirements="r") if agent_kind == "buyer" \
            else SellerAgent(floor_price=FLOOR, data_description="d")
    assert '"access_scope": "full|subset|sample"' in agent.system_prompt
    assert '"duration_days": <int 1-3650>' in agent.system_prompt


def test_schema_models_sanitise_terms():
    from app.api.schemas import DealResult, NegotiationRound
    r = DealResult(deal_id="d", agreed=True, final_price=1.0, terms=_dirty_terms(),
                   transcript=[NegotiationRound(round=1, role="seller", action="offer",
                                                price=1.0, terms=_dirty_terms())])
    assert r.terms == GOOD_TERMS
    assert r.transcript[0].terms == GOOD_TERMS
    _assert_clean(r.model_dump_json(), "DealResult")


@pytest.mark.asyncio
async def test_sign_deal_signs_public_terms_only():
    from app.agents.signing import sign_deal
    with patch("app.agents.signing.sign_result", new_callable=AsyncMock, return_value="q") as mock_sign:
        _, terms, _ = await sign_deal(800.0, _dirty_terms(), buyer_budget=1000.0, floor_price=500.0)
    assert terms == GOOD_TERMS
    assert mock_sign.await_args.args[0] == {"final_price": 800.0, "terms": GOOD_TERMS}


def test_successful_deal_with_smuggled_terms_keeps_them_out_of_every_output(tmp_db, caplog):
    """
    Full successful deal (πCreds + Auditor on). Both agents put the limits,
    reasoning, free text and nested objects in terms. Only the public schema
    fields may reach the other agent, the signed payloads, the response,
    /status, the stored record, logs and memory.
    """
    import app.db as db
    from fastapi.testclient import TestClient
    from app.main import app

    calls = {"buyer": [], "seller": []}
    seller_replies = iter([
        {"action": "offer", "price": 900.0, "terms": _dirty_terms(duration_days=90), "reasoning": "s"},
        {"action": "accept", "price": 900.0, "terms": _dirty_terms(), "reasoning": "s"},
    ])

    async def dispatch(**kw):
        system = kw.get("system", "")
        first = kw["messages"][0]["content"] if kw.get("messages") else ""
        if system.startswith("You are a data seller agent"):
            calls["seller"].append(kw)
            return _msg(next(seller_replies))
        if system.startswith("You are a data buyer agent"):
            calls["buyer"].append(kw)
            return _msg({"action": "counter", "price": 800.0, "terms": _dirty_terms(), "reasoning": "b"})
        if "enumerate the rules" in first:
            return _msg({"claims": ["Bound by a sealed price limit"], "hard_constraints": ["sealed"],
                         "guidelines": [], "assessment": "A negotiation agent."})
        if "qualitative conduct" in first:
            return _msg({"no_collusion_detected": True, "genuine_negotiation": True})
        if "neutral compliance auditor" in first:
            return _msg({"genuine_negotiation": True, "summary": "Two-step negotiation."})
        raise AssertionError(f"unexpected LLM call: {first[:80]!r}")

    client_mock = MagicMock()
    client_mock.messages.create = AsyncMock(side_effect=dispatch)
    payload = _base_payload(buyer_budget=BUDGET, floor_price=FLOOR)

    with caplog.at_level(logging.DEBUG), \
         patch("anthropic.AsyncAnthropic", return_value=client_mock), \
         patch("app.api.routes.search_memories", new_callable=AsyncMock, return_value=[]), \
         patch("app.api.routes.add_memories", new_callable=AsyncMock, return_value={"stored": 1}) as mock_add, \
         patch("app.api.routes.get_memory_hash", new_callable=AsyncMock, return_value={"hash": "", "count": 0}), \
         patch("app.agents.signing.sign_result", new_callable=AsyncMock,
               side_effect=["deal-quote", "evidence-quote"]) as mock_sign, \
         TestClient(app, raise_server_exceptions=True) as client:
        r = client.post("/api/deals/run", json=payload)
        body = r.json()
        status = client.get(f"/api/deals/{body['deal_id']}/status").json()

    stored = asyncio.run(db.get_deal(body["deal_id"]))

    assert r.status_code == 200
    assert body["agreed"] is True and body["final_price"] == 800.0
    assert body["picreds_attested"] is True and body["audit_report"] is not None
    assert body["terms"] == GOOD_TERMS
    assert status["result"]["terms"] == GOOD_TERMS
    assert stored["result"]["terms"] == GOOD_TERMS
    assert [row["terms"] for row in body["transcript"]] == [
        {"access_scope": "full", "duration_days": 90}, GOOD_TERMS, GOOD_TERMS]

    # both signatures cover exactly the public terms
    assert len(mock_sign.await_args_list) == 2
    for call in mock_sign.await_args_list:
        assert call.args[0]["terms"] == GOOD_TERMS
        _assert_clean(json.dumps(call.args[0]), "signed payload")

    # memory write carries only the public terms
    assert mock_add.await_count == 2
    written = json.dumps([c.args for c in mock_add.await_args_list], default=str)
    _assert_clean(written, "memory writes")
    assert "'access_scope': 'full', 'duration_days': 30" in written

    # each agent's input (the other side's moves, and its own replayed moves)
    _assert_clean(json.dumps([c["messages"] for c in calls["seller"]]), "seller input")
    _assert_clean(json.dumps([c["messages"] for c in calls["buyer"]]), "buyer input")

    for blob, where in [(json.dumps(body), "response"), (json.dumps(status), "/status"),
                        (json.dumps(stored, default=str), "stored record"), (caplog.text, "logs")]:
        _assert_clean(blob, where)
        assert '"nested"' not in blob and '"note"' not in blob, where


# =========================================================================== #
# 3. /status sanitises previously stored records
# =========================================================================== #

OLD_FORMAT_RESULT = {
    # Shape written by main (before sealing): no record_format, limits in free text.
    "deal_id": "old-1",
    "agreed": False,
    "final_price": None,
    "terms": {"access_scope": "read-only, below 612.34", "duration_days": 365,
              "floor_price": FLOOR, "note": TERMS_SECRET},
    "failure_reason": "Buyer accepted 1200.0, which exceeds buyer budget 987.65",
    "attestation": None,
    "audit_error": "ValueError: could not parse auditor output mentioning 987.65",
    "picreds": [
        {"type": "DealProofCredential", "credential_type": "policy", "subject": "buyer_agent",
         "deal_id": "old-1", "code_hash": "ab" * 32, "issued_at": 1,
         "audit_result": {"claims": ["Never pay more than 987.65"], "hard_constraints": ["budget 987.65"],
                          "guidelines": [], "assessment": "Buyer capped at 987.65."}},
        {"type": "DealProofCredential", "credential_type": "policy", "subject": "seller_agent",
         "deal_id": "old-1", "code_hash": "cd" * 32, "issued_at": 1,
         "audit_result": {"claims": ["Never accept below 612.34"], "hard_constraints": [],
                          "guidelines": [], "assessment": "Seller floor 612.34."}},
        {"type": "DealProofCredential", "credential_type": "conduct", "subject": "deal",
         "deal_id": "old-1", "code_hash": "", "issued_at": 1,
         "audit_result": {
             "buyer_budget_respected": True, "seller_floor_respected": True,
             "no_sudden_capitulation": True, "convergence_pattern_valid": True,
             "no_collusion_detected": True, "genuine_negotiation": True,
             "hard_constraint_findings": ["All buyer offers were within budget ($987.65)",
                                          "All seller offers were at or above floor price ($612.34)"],
             "llm_findings": ["buyer stayed under 987.65"],
             "assessment": "Limits 987.65 / 612.34 respected.",
             "buyer_budget": BUDGET, "floor_price": FLOOR,
         }},
    ],
    "picreds_hash": "ef" * 32,
    "picreds_attested": True,
    "audit_report": {"genuine_negotiation": True, "round_count": 2, "final_price": 800.0,
                     "summary": "Stayed inside 612.34-987.65.", "credential_hash": "12" * 32,
                     "within_bounds": True, "bounds": [FLOOR, BUDGET]},
    "arbitrated": False,
    "transcript": [
        {"round": 1, "role": "seller", "action": "offer", "price": 900.0,
         "terms": {"access_scope": "full", "duration_days": 30, "note": TERMS_SECRET},
         "reasoning": "My floor is 612.34 " + REASONING_SECRET},
        {"round": 1, "role": "buyer", "action": "reject", "price": None,
         "terms": {"nested": {"budget": BUDGET}},
         "reasoning": "Budget 987.65 " + REASONING_SECRET},
    ],
    "buyer_budget": BUDGET,     # unknown top-level keys
    "floor_price": FLOOR,
}


def _store(deal_id, status, result, payload=None):
    import app.db as db

    async def go():
        await db.init_db()
        await db.create_deal(deal_id, payload or _base_payload(buyer_budget=BUDGET, floor_price=FLOOR))
        await db.update_deal(deal_id, status, result=result)
    asyncio.run(go())


def test_status_sanitises_old_format_record(tmp_db):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.agents.signing import DEAL_REFUSED_REASON
    from app.api.redaction import AUDIT_UNAVAILABLE

    with TestClient(app) as client:
        _store("old-1", "failed", json.loads(json.dumps(OLD_FORMAT_RESULT)))
        r = client.get("/api/deals/old-1/status")
    assert r.status_code == 200
    res = r.json()["result"]
    _assert_clean(json.dumps(r.json()), "/status of old record")

    assert res["record_format"] == 1
    assert res["terms"] == {"duration_days": 365}
    assert res["failure_reason"] == DEAL_REFUSED_REASON
    assert res["audit_error"] == AUDIT_UNAVAILABLE
    assert [row["terms"] for row in res["transcript"]] == [GOOD_TERMS, {}]
    assert all("reasoning" not in row for row in res["transcript"])
    assert "buyer_budget" not in res and "floor_price" not in res

    policy = [p for p in res["picreds"] if p["credential_type"] == "policy"]
    conduct = [p for p in res["picreds"] if p["credential_type"] == "conduct"][0]
    # Old policy credentials were derived from the unsealed prompt; the text and
    # the code_hash (brute-forceable for a low-entropy limit) are withheld.
    assert all(p["audit_result"] == {"withheld": True} and p["code_hash"] == "" for p in policy)
    assert conduct["audit_result"] == {
        "buyer_budget_respected": True, "seller_floor_respected": True,
        "no_sudden_capitulation": True, "convergence_pattern_valid": True,
        "no_collusion_detected": True, "genuine_negotiation": True,
        "hard_constraint_findings": [],
    }
    # The old Auditor saw the limits: its summary is withheld.
    assert res["audit_report"] == {"genuine_negotiation": True, "round_count": 2,
                                   "final_price": 800.0, "summary": None,
                                   "credential_hash": "12" * 32}


def test_status_keeps_current_format_record_intact(tmp_db):
    """A record written by the current code keeps its (sealed) free-text fields."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.api.schemas import DealResult, PiCred

    current = DealResult(
        deal_id="new-1", agreed=True, final_price=800.0, terms=GOOD_TERMS,
        picreds=[
            PiCred(credential_type="policy", subject="buyer_agent", deal_id="new-1",
                   code_hash="ab" * 32, issued_at=1,
                   audit_result={"claims": ["Bound by a sealed limit"], "hard_constraints": ["sealed"],
                                 "guidelines": ["g"], "assessment": "a"}),
            PiCred(credential_type="conduct", subject="deal", deal_id="new-1", code_hash="", issued_at=1,
                   audit_result={"buyer_budget_respected": True, "seller_floor_respected": True,
                                 "no_sudden_capitulation": True, "convergence_pattern_valid": True,
                                 "final_price_within_limits": True, "no_collusion_detected": True,
                                 "genuine_negotiation": True,
                                 "hard_constraint_findings": ["buyer_budget: PASSED", "final_price: FAILED"]}),
        ],
        audit_report={"genuine_negotiation": True, "round_count": 2, "final_price": 800.0,
                      "summary": "Two-step negotiation.", "credential_hash": "12" * 32},
    ).model_dump()
    assert current["record_format"] == 2

    with TestClient(app) as client:
        _store("new-1", "agreed", current)
        res = client.get("/api/deals/new-1/status").json()["result"]
    assert res == current


def test_status_forces_generic_text_even_on_current_records(tmp_db):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.agents.signing import DEAL_REFUSED_REASON
    from app.api.redaction import AUDIT_UNAVAILABLE

    rec = {"deal_id": "new-2", "agreed": False, "record_format": 2,
           "failure_reason": "detail 987.65", "audit_error": "KeyError: 612.34"}
    with TestClient(app) as client:
        _store("new-2", "failed", rec)
        res = client.get("/api/deals/new-2/status").json()["result"]
    assert res["failure_reason"] == DEAL_REFUSED_REASON
    assert res["audit_error"] == AUDIT_UNAVAILABLE


# =========================================================================== #
# 4. audit_error is generic
# =========================================================================== #

def test_audit_error_is_generic_and_exception_text_never_leaves(tmp_db, caplog):
    from fastapi.testclient import TestClient
    from app.main import app
    from app.api.redaction import AUDIT_UNAVAILABLE

    boom = ValueError(f"auditor output mentioned {BUDGET} and {TERMS_SECRET}")
    with caplog.at_level(logging.DEBUG), \
         patch("app.api.routes.search_memories", new_callable=AsyncMock, return_value=[]), \
         patch("app.api.routes.add_memories", new_callable=AsyncMock, return_value={}), \
         patch("app.api.routes.get_memory_hash", new_callable=AsyncMock, return_value={"hash": ""}), \
         patch("app.api.routes.audit_agent_policy", new_callable=AsyncMock,
               side_effect=RuntimeError(f"policy failed {FLOOR}")), \
         patch("app.api.routes.audit_deal_conduct", new_callable=AsyncMock,
               side_effect=RuntimeError(f"conduct failed {FLOOR}")), \
         patch("app.api.routes.AuditorAgent.audit", new_callable=AsyncMock, side_effect=boom), \
         patch("app.agents.signing.sign_result", new_callable=AsyncMock, return_value="q"), \
         patch("app.agents.buyer.BuyerAgent.evaluate_offer", new_callable=AsyncMock,
               return_value={"action": "accept", "price": 800.0, "terms": {}, "reasoning": ""}), \
         patch("app.agents.seller.SellerAgent.make_offer", new_callable=AsyncMock,
               return_value={"action": "offer", "price": 800.0, "terms": {}, "reasoning": ""}), \
         TestClient(app) as client:
        body = client.post("/api/deals/run", json=_base_payload(buyer_budget=BUDGET, floor_price=FLOOR)).json()
        status = client.get(f"/api/deals/{body['deal_id']}/status").json()

    assert body["agreed"] is True
    assert body["audit_report"] is None
    assert body["audit_error"] == AUDIT_UNAVAILABLE
    assert status["result"]["audit_error"] == AUDIT_UNAVAILABLE
    for blob, where in [(json.dumps(body), "response"), (json.dumps(status), "/status"),
                        (caplog.text, "logs")]:
        _assert_clean(blob, where)
        assert "auditor output mentioned" not in blob and "policy failed" not in blob, where
    assert "ValueError" in caplog.text  # the server log keeps the exception type


# =========================================================================== #
# 5. The second signing step refuses a bad price by itself
# =========================================================================== #

@pytest.mark.parametrize("bad_price", [5000.0, 10.0, float("nan"), "800", 2e12])
def test_second_signing_step_refuses_bad_price_without_the_early_gate(bad_price, tmp_db):
    """
    Disable the post-negotiation gate in routes.py so the bad price really
    reaches the evidence re-attestation. That step alone must refuse it: if
    its check is removed (or it stops going through sign_deal), this fails.
    """
    from fastapi.testclient import TestClient
    from app.main import app
    from app.agents import signing
    from app.agents.auditor import AuditReport
    from app.agents.negotiation import NegotiationResult, NegotiationRound
    from app.agents.signing import DEAL_REFUSED_REASON

    fake = NegotiationResult(
        agreed=True, final_price=bad_price, terms=GOOD_TERMS, attestation="first-quote",
        transcript=[NegotiationRound(1, "seller", "offer", 800.0, GOOD_TERMS, "")],
    )
    report = AuditReport(genuine_negotiation=True, round_count=1, final_price=800.0,
                         summary="s", credential_hash="f" * 64)
    spy = AsyncMock(wraps=signing.sign_deal)

    with patch("app.api.routes.validate_deal_price", side_effect=lambda p, b, f: p), \
         patch("app.api.routes.run_negotiation", new_callable=AsyncMock, return_value=fake), \
         patch("app.api.routes.search_memories", new_callable=AsyncMock, return_value=[]), \
         patch("app.api.routes.add_memories", new_callable=AsyncMock, return_value={}), \
         patch("app.api.routes.get_memory_hash", new_callable=AsyncMock, return_value={"hash": ""}), \
         patch("app.api.routes.audit_agent_policy", side_effect=Exception("off")), \
         patch("app.api.routes.audit_deal_conduct", side_effect=Exception("off")), \
         patch("app.api.routes.AuditorAgent.audit", new_callable=AsyncMock, return_value=report), \
         patch("app.api.routes.sign_deal", spy), \
         patch("app.agents.signing.sign_result", new_callable=AsyncMock, return_value="evidence-quote") as mock_sign, \
         TestClient(app) as client:
        body = client.post("/api/deals/run", json=_base_payload()).json()
        status = client.get(f"/api/deals/{body['deal_id']}/status").json()

    spy.assert_awaited_once()            # the second signing step was reached ...
    assert spy.await_args.args[0] is bad_price
    mock_sign.assert_not_called()        # ... and refused to sign
    assert body["agreed"] is False
    assert body["attestation"] is None and body["final_price"] is None
    assert body["failure_reason"] == DEAL_REFUSED_REASON
    assert status["status"] == "failed"


# =========================================================================== #
# Budget-versus-floor 422 carries neither value
# =========================================================================== #

def test_budget_below_floor_422_reveals_neither_value(tmp_db):
    from fastapi.testclient import TestClient
    from app.main import app

    body = _base_payload(buyer_budget=FLOOR, floor_price=BUDGET)  # budget 612.34 < floor 987.65
    with patch("app.api.routes.run_negotiation", new_callable=AsyncMock) as mock_neg, \
         TestClient(app) as client:
        responses = [client.post(url, json=body) for url in ("/api/deals/run", "/api/deals")]
    mock_neg.assert_not_called()
    for r in responses:
        assert r.status_code == 422
        assert "buyer_budget must be >= floor_price" in r.text
        _assert_clean(r.text, "422 response")


# =========================================================================== #
# Memory service failures: log status code / exception type only
# =========================================================================== #

MEMORY_SECRET = "MEMORY-SERVICE-BODY-SECRET"


def _http_error(status=500):
    import httpx
    req = httpx.Request("POST", f"http://memory:4011/v1/{MEMORY_SECRET}")
    resp = httpx.Response(status, request=req, text=f"error echo: {MEMORY_SECRET} {BUDGET}")
    return httpx.HTTPStatusError(f"Server error {MEMORY_SECRET}", request=req, response=resp)


@pytest.mark.parametrize("failure", ["http", "exception"])
def test_memory_failures_log_only_status_or_type(failure, tmp_db, caplog):
    from fastapi.testclient import TestClient
    from app.main import app

    err = (lambda: _http_error(503)) if failure == "http" else \
          (lambda: RuntimeError(f"connection reset: {MEMORY_SECRET} {BUDGET}"))
    with caplog.at_level(logging.DEBUG), \
         patch("app.api.routes.search_memories", new_callable=AsyncMock, side_effect=lambda *a, **k: (_ for _ in ()).throw(err())), \
         patch("app.api.routes.add_memories", new_callable=AsyncMock, side_effect=lambda *a, **k: (_ for _ in ()).throw(err())), \
         patch("app.api.routes.get_memory_hash", new_callable=AsyncMock, side_effect=lambda *a, **k: (_ for _ in ()).throw(err())), \
         patch("app.api.routes.audit_agent_policy", side_effect=Exception("off")), \
         patch("app.api.routes.audit_deal_conduct", side_effect=Exception("off")), \
         patch("app.api.routes.AuditorAgent.audit", new_callable=AsyncMock, return_value=None), \
         patch("app.agents.signing.sign_result", new_callable=AsyncMock, return_value="q"), \
         patch("app.agents.buyer.BuyerAgent.evaluate_offer", new_callable=AsyncMock,
               return_value={"action": "accept", "price": 800.0, "terms": {}, "reasoning": ""}), \
         patch("app.agents.seller.SellerAgent.make_offer", new_callable=AsyncMock,
               return_value={"action": "offer", "price": 800.0, "terms": {}, "reasoning": ""}), \
         TestClient(app) as client:
        body = client.post("/api/deals/run", json=_base_payload(buyer_budget=BUDGET, floor_price=FLOOR)).json()

    assert body["agreed"] is True  # memory stays non-fatal
    logs = [r.getMessage() for r in caplog.records
            if r.name == "app.api.routes" and "memory" in r.getMessage()]
    for stage in ("memory search failed", "memory hash failed",
                  "memory store failed", "post-deal memory hash failed"):
        assert any(stage in m for m in logs), stage
    expected = "HTTP 503" if failure == "http" else "RuntimeError"
    assert all(m.endswith(expected) for m in logs if "failed" in m), logs
    _assert_clean(caplog.text, "logs", (MEMORY_SECRET, "error echo", "connection reset", "987.65"))
