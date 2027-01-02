"""
Negotiation loop.

Signing: every agreed price (buyer accept, seller accept, arbitration) is
attested through app.agents.signing.sign_deal(), which converts the price once,
validates that exact value against floor_price <= price <= buyer_budget, and
signs that same value. Payload: {final_price, terms} plus
{data_hash, data_verified: True} when Props verification supplied a data_hash.
A refusal returns agreed=False, no attestation, and the generic
DEAL_REFUSED_REASON.

Confidentiality:
  - Agents exchange only {action, price, terms} (app.agents.moves.public_move),
    and terms is reduced to the public schema (app.agents.terms.public_terms).
    An agent's reasoning is kept on the internal NegotiationRound for in-TEE
    use but is never sent to the other agent, returned by the API, stored, or
    logged.
  - Logs carry the deal id, round, role, action, and generic reason codes —
    never prices, limits or reasoning.

Prices: agent parsers return None for anything that is not a finite JSON
number. A None price on an offer/counter ends the negotiation (refused,
REASON_AGENT_PRICE_INVALID) rather than being treated as 0.
"""
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.agents.buyer import BuyerAgent
from app.agents.moves import public_move
from app.agents.seller import SellerAgent
from app.agents.terms import public_terms
from app.agents.signing import (
    DEAL_REFUSED_REASON,
    REASON_AGENT_PRICE_INVALID,
    DealRefused,
    log_refusal,
    sign_deal,
)

if TYPE_CHECKING:
    from app.agents.arbitrator import ArbitratorAgent

logger = logging.getLogger(__name__)


@dataclass
class NegotiationRound:
    round: int
    role: str
    action: str
    price: float | None
    terms: dict
    reasoning: str  # internal only — never leaves the TEE process


@dataclass
class NegotiationResult:
    agreed: bool
    final_price: float | None = None
    terms: dict | None = None
    attestation: str | None = None  # TDX quote; includes data_hash when Props proof present
    transcript: list[NegotiationRound] = field(default_factory=list)
    arbitrated: bool = False  # True when ArbitratorAgent resolved a deadlock
    failure_reason: str | None = None  # DEAL_REFUSED_REASON when a deal was refused


def _normalise_action(response: dict, valid: set[str], default: str, deal_id: str | None) -> dict:
    """
    Ensure the 'action' field in an agent response is a known value.

    If Claude returns null, an empty string, or an unexpected action string,
    we fall back to `default` rather than letting the negotiation loop silently
    misbehave. The original response dict is copied so callers' history is
    not mutated. The offending value is not logged (it is model output).
    """
    action = response.get("action")
    if not isinstance(action, str) or action.lower() not in valid:
        logger.warning(f"Deal {deal_id or '-'}: unexpected agent action — normalising to '{default}'")
        response = dict(response)
        response["action"] = default
    return response


def _round(round_num: int, role: str, move: dict, price=None) -> NegotiationRound:
    return NegotiationRound(
        round=round_num,
        role=role,
        action=move["action"],
        price=move.get("price") if price is None else price,
        terms=public_terms(move.get("terms")),
        reasoning=move.get("reasoning", ""),
    )


def _refused(transcript: list[NegotiationRound]) -> NegotiationResult:
    return NegotiationResult(agreed=False, transcript=transcript, failure_reason=DEAL_REFUSED_REASON)


async def run_negotiation(
    buyer: BuyerAgent,
    seller: SellerAgent,
    max_rounds: int = 10,
    data_hash: str | None = None,  # from Props verification; embedded in the deal attestation
    memory_hash: str = "",  # buyer:seller memory state; included in attestation when non-empty
    arbitrator: "ArbitratorAgent | None" = None,  # when set, resolves deadlocks instead of returning agreed=False
    deal_id: str | None = None,  # for logs only
) -> NegotiationResult:
    history: list[dict] = []  # public moves only: {action, price, terms}
    transcript: list[NegotiationRound] = []
    did = deal_id or "-"

    async def close(price, terms: dict, arbitrated: bool = False) -> NegotiationResult:
        try:
            signed_price, signed_terms, attestation = await sign_deal(
                price, terms,
                buyer_budget=buyer.budget, floor_price=seller.floor_price,
                data_hash=data_hash, memory_hash=memory_hash, deal_id=deal_id,
            )
        except DealRefused:
            return _refused(transcript)  # sign_deal already logged id + reason code
        logger.info(f"Deal {did}: agreement attested")
        return NegotiationResult(
            agreed=True,
            final_price=signed_price,
            terms=signed_terms,
            attestation=attestation,
            transcript=transcript,
            arbitrated=arbitrated,
        )

    def invalid_price() -> NegotiationResult:
        log_refusal(deal_id, REASON_AGENT_PRICE_INVALID)
        return _refused(transcript)

    for round_num in range(1, max_rounds + 1):
        seller_offer = await seller.make_offer(history)
        seller_offer = _normalise_action(seller_offer, {"offer", "counter", "accept", "reject"}, "counter", deal_id)
        logger.info(f"Deal {did}: round {round_num} seller {seller_offer['action']}")
        transcript.append(_round(round_num, "seller", seller_offer))
        history.append({"role": "seller", "content": public_move(seller_offer)})

        if seller_offer["action"] == "reject":
            return NegotiationResult(agreed=False, transcript=transcript)
        if seller_offer.get("price") is None:
            return invalid_price()

        buyer_response = await buyer.evaluate_offer(public_move(seller_offer), history[:-1])
        buyer_response = _normalise_action(buyer_response, {"accept", "counter", "reject"}, "counter", deal_id)
        logger.info(f"Deal {did}: round {round_num} buyer {buyer_response['action']}")
        transcript.append(_round(round_num, "buyer", buyer_response))
        history.append({"role": "buyer", "content": public_move(buyer_response)})

        if buyer_response["action"] == "accept":
            # The buyer accepted the seller's offer: the deal closes at the
            # seller's price and terms, whatever the buyer restated.
            return await close(seller_offer["price"], seller_offer.get("terms", {}))
        if buyer_response["action"] == "reject":
            return NegotiationResult(agreed=False, transcript=transcript)
        if buyer_response.get("price") is None:
            return invalid_price()

        seller_eval = await seller.make_offer(list(history))
        seller_eval = _normalise_action(seller_eval, {"offer", "counter", "accept", "reject"}, "counter", deal_id)
        logger.info(f"Deal {did}: round {round_num} seller {seller_eval['action']}")

        # When the seller accepts, the deal closes at the buyer's counter price.
        # The transcript records that price: the seller's stated price on an
        # accept is unreliable (the LLM may echo its own last ask).
        accepted = seller_eval["action"] == "accept"
        transcript.append(_round(
            round_num, "seller", seller_eval,
            price=buyer_response["price"] if accepted else None,
        ))
        history.append({"role": "seller", "content": public_move(seller_eval)})

        if accepted:
            return await close(buyer_response["price"], buyer_response.get("terms", {}))
        if seller_eval["action"] == "reject":
            return NegotiationResult(agreed=False, transcript=transcript)
        if seller_eval.get("price") is None:
            return invalid_price()

    logger.info(f"Deal {did}: max rounds reached without agreement")

    if arbitrator is not None:
        transcript_data = [
            {"round": r.round, "role": r.role, "action": r.action, "price": r.price}
            for r in transcript
        ]
        arbitration = await arbitrator.arbitrate(transcript_data, buyer.budget, seller.floor_price)
        if arbitration is not None:
            return await close(arbitration.proposed_price, {}, arbitrated=True)
        logger.warning(f"Deal {did}: arbitration produced no settlement")

    return NegotiationResult(agreed=False, transcript=transcript)
