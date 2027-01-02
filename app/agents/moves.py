"""
Shared helpers for agent moves.

parse_price()  — strict: accepts only finite JSON numbers (int/float). Strings,
                 booleans, null, NaN, +/-inf, lists and objects yield None.
                 Nothing is ever coerced (no float("750"), no `or 0`).
public_move()  — the ONLY view of a move that may cross to another agent (or be
                 replayed to the same agent): {action, price, terms}. Reasoning
                 is private to the agent that wrote it and is never forwarded.
                 terms is reduced to the public schema (app.agents.terms).
"""
from app.agents.terms import public_terms
from app.picreds.constraints import is_finite_number

PUBLIC_MOVE_KEYS = ("action", "price", "terms")


def parse_price(raw) -> float | None:
    if not is_finite_number(raw):
        return None
    return float(raw)


def public_move(move: dict) -> dict:
    return {
        "action": move.get("action"),
        "price": move.get("price"),
        "terms": public_terms(move.get("terms")),
    }
