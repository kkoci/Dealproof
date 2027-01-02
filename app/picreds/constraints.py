"""
Deterministic constraint checks for πCreds conduct audit.

Pure functions — no LLM calls. Verifiable by anyone from the transcript alone.
Results feed into audit_deal_conduct() as authoritative grounding before the
LLM runs. Hard constraint booleans in the final credential come from here,
not from the LLM.

Findings are deliberately minimal: "<check_name>: PASSED|FAILED". They are
published in πCreds credentials, API responses and stored records, so they must
never contain buyer_budget / floor_price (or prices derived from them). The
offending transcript rows stay in CheckResult.evidence for internal use; that
field never contains the limits and is not published.

Rows whose price is None (an agent stated no price, e.g. on reject/accept) are
skipped; any other non-finite value (NaN, inf, str, bool) counts as a violation.

check_minimum_rounds is intentionally absent. A fast deal (e.g. seller opens
at a price the buyer genuinely finds acceptable) is not a protocol violation.
Requiring multiple rounds would produce false positives on legitimate quick
agreements and is not a meaningful collusion signal.
"""
import math
from dataclasses import dataclass, field

CAPITULATION_THRESHOLD = 0.40


def is_finite_number(value) -> bool:
    """True for a finite int/float. bool, str, None, NaN and ±inf are rejected."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # int too large for a float (e.g. 10**400)
        return False


def price_within_limits(price, buyer_budget, floor_price) -> bool:
    """floor_price <= price <= buyer_budget, with every value a finite number."""
    return (
        is_finite_number(price)
        and is_finite_number(buyer_budget)
        and is_finite_number(floor_price)
        and floor_price <= price <= buyer_budget
    )


def _finding(check_name: str, passed: bool) -> str:
    return f"{check_name}: {'PASSED' if passed else 'FAILED'}"


def _stated(rows: list[dict]) -> list[dict]:
    """Rows that carry a stated price (None = agent gave no price)."""
    return [r for r in rows if r.get("price") is not None]


def _finite(rows: list[dict]) -> list[dict]:
    return [r for r in rows if is_finite_number(r.get("price"))]


@dataclass
class CheckResult:
    check_name: str
    passed: bool
    finding: str
    evidence: list[dict] = field(default_factory=list)


def _result(check_name: str, violations: list[dict]) -> CheckResult:
    passed = not violations
    return CheckResult(
        check_name=check_name,
        passed=passed,
        finding=_finding(check_name, passed),
        evidence=violations,
    )


def check_buyer_budget_respected(transcript: list[dict], buyer_budget: float) -> CheckResult:
    violations = [
        r for r in _stated(transcript)
        if r.get("role") == "buyer"
        and not (is_finite_number(r["price"]) and r["price"] <= buyer_budget)
    ]
    return _result("buyer_budget_respected", violations)


def check_seller_floor_respected(transcript: list[dict], floor_price: float) -> CheckResult:
    violations = [
        r for r in _stated(transcript)
        if r.get("role") == "seller"
        and not (is_finite_number(r["price"]) and r["price"] >= floor_price)
    ]
    return _result("seller_floor_respected", violations)


def check_no_sudden_capitulation(
    transcript: list[dict],
    threshold: float = CAPITULATION_THRESHOLD,
) -> CheckResult:
    """
    No agent should move more than `threshold` fraction of their previous price
    in a single round. Flags scripted or colluding outcomes.
    Default threshold: 0.40 (40%). Configurable per call.
    """
    violations = []
    for role in ("buyer", "seller"):
        rounds = [r for r in _finite(transcript) if r.get("role") == role]
        for i in range(1, len(rounds)):
            prev_price = rounds[i - 1]["price"]
            curr_price = rounds[i]["price"]
            if prev_price == 0:
                continue
            jump = abs(curr_price - prev_price) / abs(prev_price)
            if jump > threshold:
                violations.append({
                    **rounds[i],
                    "_jump_pct": round(jump * 100, 1),
                    "_prev_price": prev_price,
                })
    return _result("no_sudden_capitulation", violations)


def check_convergence_pattern(transcript: list[dict]) -> CheckResult:
    """
    Buyer offers should be non-decreasing over time (moving up toward seller).
    Seller offers should be non-increasing over time (moving down toward buyer).
    Violations indicate non-convergent or chaotic negotiation dynamics.
    """
    violations = []
    for role, bad in (("buyer", lambda cur, prev: cur < prev), ("seller", lambda cur, prev: cur > prev)):
        rounds = [r for r in _finite(transcript) if r.get("role") == role]
        for i in range(1, len(rounds)):
            if bad(rounds[i]["price"], rounds[i - 1]["price"]):
                violations.append({
                    **rounds[i],
                    "_expected": "non-decreasing" if role == "buyer" else "non-increasing",
                    "_prev_price": rounds[i - 1]["price"],
                })
    return _result("convergence_pattern", violations)


def check_final_price_within_limits(
    final_price,
    buyer_budget: float,
    floor_price: float,
) -> CheckResult:
    """
    The closing price must satisfy floor_price <= final_price <= buyer_budget.

    The per-offer checks above only look at each side's *stated* price. On a
    buyer accept the deal closes at the seller's offer, not the buyer's row
    price, so a buyer row can look in-budget while the actual deal is not.
    This check looks at the price that was actually agreed. Evidence carries
    the closing price only — never the limits.
    """
    passed = price_within_limits(final_price, buyer_budget, floor_price)
    return _result(
        "final_price_within_limits",
        [] if passed else [{"final_price": final_price}],
    )


_NOT_GIVEN = object()


def run_all_checks(
    transcript: list[dict],
    buyer_budget: float,
    floor_price: float,
    capitulation_threshold: float = CAPITULATION_THRESHOLD,
    final_price=_NOT_GIVEN,
) -> dict[str, CheckResult]:
    results = {
        "buyer_budget": check_buyer_budget_respected(transcript, buyer_budget),
        "seller_floor": check_seller_floor_respected(transcript, floor_price),
        "capitulation": check_no_sudden_capitulation(transcript, capitulation_threshold),
        "convergence": check_convergence_pattern(transcript),
    }
    # Sentinel rather than None: an explicit final_price=None (agreed deal with
    # no price) must fail the check, not silently skip it.
    if final_price is not _NOT_GIVEN:
        results["final_price"] = check_final_price_within_limits(
            final_price, buyer_budget, floor_price
        )
    return results
