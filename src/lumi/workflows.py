"""Draft a workflow specification and validate it. A draft is a proposal: it is
never scheduled, activated or executed by this server (there is no scheduler)."""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

from .contracts import Finding, WorkflowInput, WorkflowSpec
from .knowledge import Knowledge

STEP_TEMPLATES: Dict[str, List[Dict[str, Any]]] = {
    "discrepancy_check": [
        {"do": "identify_discrepancies", "why": "Match records across the two sources and list disagreements"},
        {"do": "investigate_discrepancy", "why": "Attach evidence and the code-classified cause to each new one"},
        {"do": "report", "why": "Send new and still-open discrepancies to the named owner"},
    ],
    "metric_reconciliation": [
        {"do": "get_data_dictionary", "why": "Load the approved definition and its version"},
        {"do": "reconcile_metrics", "why": "Compute the metric in each source with that definition"},
        {"do": "report", "why": "Report each value, the gap and the records behind it"},
    ],
    "guardrail_check": [
        {"do": "get_business_context", "why": "Load the business's active guardrails"},
        {"do": "run_guardrails", "why": "Evaluate them on each source (planned tool; not in v0.1)"},
        {"do": "report", "why": "Report failing records to the rule owner"},
    ],
}


def draft(wf: WorkflowInput, kn: Knowledge, connected: List[Dict[str, Any]]) -> Tuple[WorkflowSpec, List[Finding]]:
    checks: List[Finding] = []

    def fail(code: str, text: str) -> None:
        checks.append(Finding(id=f"v_{code}_{len(checks)}", kind="validation", title=text, cause=code))

    defs: List[str] = []
    for name in wf.terms:
        r = kn.term(name)
        if r is None:
            fail("NO_DEFINITION", f'"{name}" is not in the business definitions.')
        elif r.layer != "business":
            fail("COMMUNITY_DEFAULT", f'"{name}" only has a community default; the business has not defined it.')
        elif not r.term.approved:
            why = "has no approver" if r.term.status == "active" else f"is {r.term.status}"
            fail("NOT_APPROVED", f'"{name}" {why}, so it is not approved.')
        elif conflict := kn.term_conflict(name):
            fail("CONFLICT", conflict)
        else:
            defs.append(f"{r.term.term} v{r.term.version}")
            for q in kn.term_questions(name):  # e.g. a losing unapproved rival: flagged, not blocking
                checks.append(Finding(id=f"v_NOTE_{len(checks)}", kind="validation", title=q, cause="CONFLICT_NOTE"))
            if wf.kind == "metric_reconciliation" and r.term.compute is None:
                fail("NO_COMPUTE", f'"{name}" has no compute block, so code cannot calculate it.')
    if wf.kind == "metric_reconciliation" and not wf.terms:
        fail("NO_DEFINITION", "A metric reconciliation needs the term it reconciles.")
    if wf.kind == "discrepancy_check" and (len(wf.sources) != 2 or wf.sources[0].object != wf.sources[1].object):
        fail("SOURCES", "A discrepancy check needs exactly two sources of the same object.")
    status = {c["system"]: c for c in connected}
    for s in wf.sources:
        c = status.get(s.system, {})
        if s.system in ("hubspot", "salesforce") and not (c.get("enabled") and c.get("credential_found")):
            fail("NOT_CONNECTED", f"{s.system} is not connected in this installation.")
        if s.system == "records":
            fail("RECORDS_SOURCE", "A recurring workflow cannot depend on records pasted in once; "
                                   "use a connected system or a file location.")
    rule_ids = sorted({rid for name in wf.terms if (r := kn.term(name)) and r.layer == "business" and r.term.approved
                       for rid in r.term.rule_ids})
    spec = WorkflowSpec(
        name=wf.name, objective=wf.objective,
        trigger={"type": wf.trigger, "detail": wf.schedule or "manual"},
        data_sources=[{"system": s.system, "object": s.object, "access_needed": "read_only"} for s in wf.sources],
        definitions_required=defs or list(wf.terms),
        steps=[{"n": i + 1, **st} for i, st in enumerate(STEP_TEMPLATES[wf.kind])],
        validation_rules=[f"guardrail:{r}" for r in rule_ids] + [f"definition approved: {d}" for d in defs],
        expected_outputs=[{"type": "report", "to": wf.notify or "the workflow owner (to be named)"}],
        schedule_proposed=wf.schedule if wf.trigger == "schedule" else None,
        failure_conditions=["a source is not connected or refuses the credential",
                            "a required definition is missing, changed or not approved",
                            "no shared key between sources (discrepancy check)",
                            "a source exceeds 10,000 records (pull refused, never partial)"],
        approvals=[{"step": "activate this workflow", "who": "the business owner of each definition used"},
                   {"step": "any change to a source system", "who": "two people (not available in v0.1)"}],
        execution_permissions={"level": "L2 propose", "writes": False, "sends": False,
                               "note": "v0.1 cannot run, schedule or activate workflows."},
        audit={"log_every_run": True, "record_versions": ["community release", "business rules", "definitions"],
               "keep_evidence_days": 90},
    )
    return spec, checks
