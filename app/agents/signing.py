"""
The single entry point for attesting a deal price.

Every TDX quote that covers a deal price (buyer accept, seller accept,
arbitration, and the Step A evidence-chain re-attestation in routes.py) goes
through sign_deal(). It:

  1. converts the price exactly once (finite int/float only; str, bool, None,
     NaN and +/-inf are refused, never coerced),
  2. validates that exact value against floor_price <= price <= buyer_budget,
  3. signs that same value and returns it, so the caller's final_price is
     byte-for-byte what the quote covers,
  4. reduces terms to the public schema (app.agents.terms.public_terms), signs
     those terms and returns them, so stored/returned terms match the quote.

Limits must be finite numbers with 0 < limit <= MAX_DEAL_AMOUNT — the same
bound DealCreate enforces at the API edge.

No other code may pass a deal price to sign_result(); a static test
(tests/test_price_limits.py::test_only_sign_deal_may_call_sign_result_with_a_deal)
enforces the call-site allowlist.

Refusals raise DealRefused carrying a generic reason code. Logs record only
the deal id and that code: never the limits, the refused price, or agent
reasoning. Clients only ever see DEAL_REFUSED_REASON.
"""
import logging

from app.agents.terms import public_terms
from app.picreds.constraints import is_finite_number
from app.tee.attestation import sign_result

logger = logging.getLogger(__name__)

# Generic reason codes — safe to log, reveal nothing about limits or sides.
REASON_PRICE_INVALID = "price_invalid"
REASON_PRICE_OUT_OF_LIMITS = "price_out_of_limits"
REASON_AGENT_PRICE_INVALID = "agent_price_invalid"

# The only refusal text a client ever sees, for every path and every cause.
DEAL_REFUSED_REASON = (
    "Deal refused: the negotiated price failed validation. No attestation was issued."
)

# Largest budget / floor (and so price) accepted anywhere. Shared with
# app.api.schemas.DealCreate.
MAX_DEAL_AMOUNT = 1e12

_RESERVED_KEYS = frozenset({"final_price", "terms"})


class DealRefused(Exception):
    """Raised when a deal price must not be signed. `code` is a REASON_* constant."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def log_refusal(deal_id: str | None, code: str) -> None:
    logger.warning(f"Deal {deal_id or '-'}: refused ({code}) — no attestation")


def is_valid_limit(value) -> bool:
    """A budget or floor: finite number, 0 < value <= MAX_DEAL_AMOUNT. No conversion."""
    return is_finite_number(value) and 0 < value <= MAX_DEAL_AMOUNT


def validate_deal_price(price, buyer_budget, floor_price) -> float:
    """
    Convert `price` once and check it against the limits. Returns the float
    that must be signed; raises DealRefused otherwise.
    """
    if not is_finite_number(price):
        raise DealRefused(REASON_PRICE_INVALID)
    value = float(price)
    if not (is_valid_limit(buyer_budget) and is_valid_limit(floor_price)):
        raise DealRefused(REASON_PRICE_OUT_OF_LIMITS)
    if not (floor_price <= value <= buyer_budget):
        raise DealRefused(REASON_PRICE_OUT_OF_LIMITS)
    return value


async def sign_deal(
    price,
    terms: dict,
    *,
    buyer_budget: float,
    floor_price: float,
    data_hash: str | None = None,
    memory_hash: str = "",
    evidence: dict | None = None,
    deal_id: str | None = None,
) -> tuple[float, dict, str]:
    """
    Validate and sign a deal. Returns (signed_price, signed_terms, quote).

    Payload shape (unchanged from before this function existed):
      {final_price, terms}
      + {data_hash, data_verified: True}      when data_hash is given
      + evidence fields                        (Step A: memory/πCreds/audit/quality hashes)
    memory_hash is forwarded to sign_result(), which adds it when non-empty.
    """
    if evidence and _RESERVED_KEYS & evidence.keys():
        raise ValueError("evidence may not override final_price or terms")
    try:
        value = validate_deal_price(price, buyer_budget, floor_price)
    except DealRefused as exc:
        log_refusal(deal_id, exc.code)
        raise

    signed_terms = public_terms(terms)
    payload: dict = {"final_price": value, "terms": signed_terms}
    if data_hash is not None:
        payload["data_hash"] = data_hash
        payload["data_verified"] = True
    if evidence:
        payload.update(evidence)
    quote = await sign_result(payload, memory_hash=memory_hash)
    return value, signed_terms, quote
