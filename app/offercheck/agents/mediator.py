"""
Enclave mediator — Phase 2A agentic negotiation (see offercheck_phase2_spec.md).

Drives CandidateAgent + EmployerAgent through the SAME state machine
(app.offercheck.negotiation.apply_move) used by human-driven sessions, so an
agentic session gets identical turn-order, max-rounds-auto-expire, and
attestation/credential guarantees as a human one — the only thing that
changes is who decides each move.

The one deliberate difference from the human flow's privacy contract: within
this loop, each agent IS told the opposing side's current offer amount each
round (not just gap_pct) — that's this mode's own contract, spelled out in
offercheck_phase2_spec.md: "the offer number per round crosses the boundary,
nothing else." What never crosses, here or anywhere else in this vertical:
either side's sealed parameter (floor / band / authority limit), and either
agent's reasoning — each agent's own `history` list carries its own past
turns in full, but the opposing agent's turns stripped to {action, value}.

This "mediator" runs in the same FastAPI process as everything else in this
vertical — the same "the whole process already runs inside the TDX CVM in
production" reasoning documented in CLAUDE.md for Phase 2 attestation
applies here too. There is no separate enclave process to move this into.

`_bound_checked()` closes a gap found in this module specifically: an
'accept' decision was honored unconditionally, with no check that the price
being accepted actually respects the accepting side's own sealed floor/band
— unlike 'counter', which CandidateAgent/EmployerAgent already hard-clamp in
code regardless of what the LLM returns. See that function's own docstring.
"""
import logging

from app.offercheck import demo_auth, negotiation
from app.offercheck.agents.candidate_agent import CandidateAgent
from app.offercheck.agents.employer_agent import EmployerAgent
from app.offercheck.store import Session

logger = logging.getLogger(__name__)


class AgenticNotReady(Exception):
    """Raised when a session is missing the sealed inputs agentic mode needs."""


def _own_entry(role: str, decision: dict) -> dict:
    return {"role": role, "content": {"action": decision["action"], "value": decision["value"], "reasoning": decision.get("reasoning", "")}}


def _crossing_entry(role: str, decision: dict) -> dict:
    """What actually crosses the boundary: action + value. Never reasoning."""
    return {"role": role, "content": {"action": decision["action"], "value": decision["value"]}}


def _bound_checked(actor: str, decision: dict, session: Session,
                    candidate_agent: CandidateAgent, employer_agent: EmployerAgent) -> dict:
    """
    Hard bound check for 'accept' -- the one move CandidateAgent/EmployerAgent's
    own hard clamp (see those classes' _parse_response) never covered. Both
    classes already guarantee a 'counter' value can't cross the sealed
    floor/band regardless of what the LLM returns ("the prompt asks nicely,
    this guarantees it") -- but negotiation.apply_move() has no notion of
    floor/band at all (it's a generic state machine shared with the
    human-driven flow, where a human freely accepting any price is correct,
    intentional behavior, not a gap). So an agent that hallucinates 'accept'
    on a price that actually violates its own sealed bound was previously
    honored unconditionally: apply_move() just sets agreed_price to whatever
    the counterparty's current value is, with no check against the accepting
    side's floor/band.

    Mirrors the agents' own clamp-to-boundary behavior rather than raising:
    an out-of-bounds 'accept' is overridden to a 'counter' at the boundary
    value, so the agent's own history/transcript reflect what actually
    happened (a correction, not a phantom accept) -- applied BEFORE the
    decision is used to build history entries or passed to apply_move().
    """
    if decision["action"] != "accept":
        return decision
    if actor == "employer":
        price = session.candidate_ask
        if price > employer_agent.band_max:
            logger.warning(
                f"session {session.id}: employer agent tried to accept {price} above its own "
                f"band_max {employer_agent.band_max} -- overriding to counter at band_max"
            )
            return {"action": "counter", "value": employer_agent.band_max, "reasoning": decision.get("reasoning", "")}
    else:
        price = session.employer_current_offer
        if price < candidate_agent.floor:
            logger.warning(
                f"session {session.id}: candidate agent tried to accept {price} below its own "
                f"floor {candidate_agent.floor} -- overriding to counter at floor"
            )
            return {"action": "counter", "value": candidate_agent.floor, "reasoning": decision.get("reasoning", "")}
    return decision


def build_agents(session: Session) -> tuple[CandidateAgent, EmployerAgent]:
    """
    Checks the session has both sides' sealed inputs, then constructs the
    two agents. Split out from run_agentic_negotiation() so callers (and
    tests) can construct agents, patch their `.client.messages.create`
    directly — the same pattern app/agents/negotiation.py's tests use for
    BuyerAgent/SellerAgent — then drive the loop separately.
    """
    if session.candidate_floor is None:
        raise AgenticNotReady("candidate has not sealed a floor for this session")
    if not session.band_set or session.employer_authority_limit is None:
        raise AgenticNotReady("employer has not sealed a band/authority limit for this session")

    candidate_agent = CandidateAgent(
        opening_ask=session.candidate_ask,
        floor=session.candidate_floor,
        priorities=session.candidate_priorities or "",
        competing_offer_summary=f"{session.competing_offer.company} {session.competing_offer.role}",
    )
    employer_agent = EmployerAgent(
        band_min=session.band_min,
        band_mid=session.band_mid,
        band_max=min(session.band_max, session.employer_authority_limit),
        priorities=session.employer_priorities or "",
    )
    return candidate_agent, employer_agent


async def run_agentic_negotiation(session: Session, candidate_agent: CandidateAgent, employer_agent: EmployerAgent) -> list[dict]:
    """
    Runs CandidateAgent vs EmployerAgent to completion (ACCEPT/WALK, PENDING_APPROVAL,
    or max_rounds auto-expiry). Mutates `session` in place via the real state machine.
    Returns a transcript safe to hand back to the API caller:
    [{"round": int, "actor": "candidate"|"employer", "move": str, "value": float|None}, ...]
    — amounts included (this mode's contract), reasoning is not.

    Deliberately stops at PENDING_APPROVAL rather than looping through it — an "accept"
    is never the agents' decision to finalize. The human touchpoint in this vertical is
    exactly one decision per negotiation cycle, made after the agents reach an outcome,
    never per round: see negotiation.apply_approval_vote() and routes.py's
    .../candidate/approval and .../employer/approval endpoints. If the humans vote to
    reopen (request_more_rounds), a fresh call to this function (via a new
    POST .../start-agentic) resumes agent-driven rounds — this function itself never
    loops back into PENDING_APPROVAL a second time in the same call.
    """
    session.agentic_mode = True
    if session.agentic_mode_started_round is None:
        # A session can pick up agentic mode after some human-driven rounds already happened
        # (see routes.py's enable-agentic PATCH endpoints — sealed inputs can be added any time
        # before terminal, not just at creation). Only rounds from here forward are safe to
        # expose a value for in SessionView — a round decided by a human before this point was
        # made under the human-flow's gap%-only privacy contract and must stay that way even
        # after agentic mode later starts. round_number + 1 is the first round this call will add.
        session.agentic_mode_started_round = session.round_number + 1

    candidate_history: list[dict] = []
    employer_history: list[dict] = []
    transcript: list[dict] = []

    while session.state not in negotiation.TERMINAL_STATES and session.state != "PENDING_APPROVAL":
        turn = negotiation.current_turn(session)
        round_number = session.round_number + 1

        # Spend cap is a backstop independent of how the caller authenticated
        # (see demo_auth.py) — checked before every actual Claude call.
        demo_auth.record_and_check_spend(session.id)

        if turn == "employer":
            decision = await employer_agent.decide(session.candidate_ask, employer_history)
            decision = _bound_checked("employer", decision, session, candidate_agent, employer_agent)
            employer_history.append(_own_entry("employer", decision))
            candidate_history.append(_crossing_entry("employer", decision))
            negotiation.apply_move(session, actor="employer", move=decision["action"], value=decision.get("value"))
            actor = "employer"
        else:
            decision = await candidate_agent.decide(session.employer_current_offer, candidate_history)
            decision = _bound_checked("candidate", decision, session, candidate_agent, employer_agent)
            candidate_history.append(_own_entry("candidate", decision))
            employer_history.append(_crossing_entry("candidate", decision))
            negotiation.apply_move(session, actor="candidate", move=decision["action"], value=decision.get("value"))
            actor = "candidate"

        logger.info(f"session {session.id} agentic round {round_number}: {actor} {decision['action']}")
        transcript.append({
            "round": round_number,
            "actor": actor,
            "move": decision["action"],
            "value": decision.get("value") if decision["action"] == "counter" else None,
        })

    return transcript
