"""
Public view of a stored DealResult.

public_record() runs on every record read back from SQLite before it is
returned (GET /api/deals/{id}/status). It reduces the record to what current
code would publish, so records written by older code cannot leak through:

  every record
    - transcript rows: {round, role, action, price, terms} only (no reasoning)
    - terms (deal + each round): public schema only (app.agents.terms)
    - failure_reason: the generic DEAL_REFUSED_REASON, never detail
    - audit_error: the generic AUDIT_UNAVAILABLE, never exception text
    - conduct credential: the authoritative booleans plus findings that match
      "<check>: PASSED|FAILED"; LLM free text (llm_findings, assessment) and
      any other key are dropped
    - audit_report: {genuine_negotiation, round_count, final_price, summary,
      credential_hash} only
    - unknown top-level keys: dropped (DealResult ignores them)

  legacy records (no record_format == 2) — written before the limits were
  sealed out of the LLM inputs
    - policy credentials: audit_result -> {"withheld": True}, code_hash -> "".
      Their text came from the unsealed prompt, and their code_hash is a hash
      of it — brute-forceable for a low-entropy budget / floor.
    - audit_report.summary -> None: the old Auditor was shown the limits.
    - record_format -> 1

Withholding legacy credential fields means picreds_hash no longer recomputes
from the returned credentials for those records; the quote itself is unchanged.
"""
import re

from app.agents.signing import DEAL_REFUSED_REASON
from app.agents.terms import public_terms
from app.api.schemas import RECORD_FORMAT

AUDIT_UNAVAILABLE = "Auditor unavailable: no compliance report was produced for this deal."

LEGACY_RECORD_FORMAT = 1

_ROUND_KEYS = ("round", "role", "action", "price", "terms")
_CONDUCT_BOOL_KEYS = (
    "buyer_budget_respected",
    "seller_floor_respected",
    "no_sudden_capitulation",
    "convergence_pattern_valid",
    "final_price_within_limits",
    "no_collusion_detected",
    "genuine_negotiation",
)
_FINDING = re.compile(r"^[a-z_]+: (PASSED|FAILED)$")
_POLICY_KEYS = ("claims", "hard_constraints", "guidelines", "assessment")
_AUDIT_REPORT_KEYS = ("genuine_negotiation", "round_count", "final_price", "summary", "credential_hash")


def _conduct(audit_result: dict) -> dict:
    out = {k: audit_result[k] for k in _CONDUCT_BOOL_KEYS if isinstance(audit_result.get(k), bool)}
    findings = audit_result.get("hard_constraint_findings")
    out["hard_constraint_findings"] = [
        f for f in (findings if isinstance(findings, list) else [])
        if isinstance(f, str) and _FINDING.match(f)
    ]
    return out


def _policy(audit_result: dict) -> dict:
    return {k: audit_result[k] for k in _POLICY_KEYS if k in audit_result}


def public_record(raw: dict) -> dict:
    """Return a sanitised copy of a stored DealResult dict (see module docstring)."""
    rec = dict(raw)
    legacy = rec.get("record_format") != RECORD_FORMAT

    if rec.get("terms") is not None:
        rec["terms"] = public_terms(rec["terms"])
    rec["transcript"] = [
        {**{k: row.get(k) for k in _ROUND_KEYS}, "terms": public_terms(row.get("terms"))}
        for row in (rec.get("transcript") or [])
        if isinstance(row, dict)
    ]
    if rec.get("failure_reason") is not None:
        rec["failure_reason"] = DEAL_REFUSED_REASON
    if rec.get("audit_error") is not None:
        rec["audit_error"] = AUDIT_UNAVAILABLE

    creds = []
    for cred in rec.get("picreds") or []:
        if not isinstance(cred, dict):
            continue
        cred = dict(cred)
        result = cred.get("audit_result") if isinstance(cred.get("audit_result"), dict) else {}
        if cred.get("credential_type") == "conduct":
            cred["audit_result"] = _conduct(result)
        elif legacy:
            cred["audit_result"] = {"withheld": True}
            cred["code_hash"] = ""
        else:
            cred["audit_result"] = _policy(result)
        creds.append(cred)
    if rec.get("picreds") is not None:
        rec["picreds"] = creds

    report = rec.get("audit_report")
    if isinstance(report, dict):
        report = {k: report.get(k) for k in _AUDIT_REPORT_KEYS}
        if legacy:
            report["summary"] = None
        rec["audit_report"] = report

    rec["record_format"] = LEGACY_RECORD_FORMAT if legacy else RECORD_FORMAT
    return rec
