"""
The public deal-terms schema.

terms is model output, so it is never trusted as-is. public_terms() is the only
shape of terms that may reach the other agent, the signed TDX payload, API
responses, storage, logs or memory:

  access_scope   one of ACCESS_SCOPES (fixed choice — no free text)
  duration_days  int, 1..MAX_DURATION_DAYS (bool, float and str refused)

Every other key, every nested object or list, and every value that fails its
rule is dropped. Nothing is coerced. These are the only two fields the code and
demos use (demo.py prints both; the agent prompts ask for both).
"""

ACCESS_SCOPES = ("full", "subset", "sample")
MAX_DURATION_DAYS = 3650  # the buyer/seller prompts ask for "<int 1-3650>"


def public_terms(raw) -> dict:
    """Return a new dict holding only the schema fields of `raw` that pass."""
    if not isinstance(raw, dict):
        return {}
    out: dict = {}
    scope = raw.get("access_scope")
    if isinstance(scope, str) and scope in ACCESS_SCOPES:
        out["access_scope"] = scope
    days = raw.get("duration_days")
    if isinstance(days, int) and not isinstance(days, bool) and 1 <= days <= MAX_DURATION_DAYS:
        out["duration_days"] = days
    return out
