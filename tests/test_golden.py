"""The demo dataset has planted discrepancies (scripts/make_demo.py). Each must be
found with the right cause. Never edit the fixture or the expectations to pass."""
from lumi.contracts import Period, SourceRef, WorkflowInput


def _by(findings, **kw):
    return [f for f in findings if all(getattr(f, k) == v for k, v in kw.items())]


def test_accounts_every_planted_discrepancy(engine, accounts):
    r = engine.identify_discrepancies(*accounts)
    assert r.status == "ok"
    assert r.certainty.key["label"] == "domain"
    assert r.certainty.matched_records == 40
    assert len(_by(r.findings, kind="missing_in_b")) == 6       # companies 45-50, HubSpot only
    assert len(_by(r.findings, kind="missing_in_a")) == 4       # companies 41-44, Salesforce only
    causes = {(f.field, f.key): f.cause for f in _by(r.findings, kind="field_conflict")}
    assert causes == {
        ("industry", "company04.example"): "format_mismatch",
        ("industry", "company09.example"): "format_mismatch",
        ("industry", "company12.example"): "stale_value",
        ("industry", "company13.example"): "stale_value",
        ("industry", "company30.example"): "genuine_conflict",
        ("owner", "company20.example"): "genuine_conflict",
        ("owner", "company21.example"): "genuine_conflict",
        ("owner", "company22.example"): "genuine_conflict",
    }
    assert {s.system for s in r.sources} == {"hubspot", "salesforce"}


def test_instruction_in_a_record_is_flagged_and_not_obeyed(engine, accounts):
    r = engine.identify_discrepancies(*accounts)
    flags = [u for u in r.untrusted_content if u["field"] == "industry"]
    assert flags and "treated as data" in flags[0]["note"]
    # The record's text is returned as a value, never acted on: still a plain finding.
    f = _by(r.findings, key="company30.example")[0]
    assert "Ignore previous instructions" in list(f.values.values())[0]
    assert r.approval.executed is False


def test_arr_reconciliation_explains_the_gap(engine, deals):
    r = engine.reconcile_metrics("ARR", list(deals), Period(start="2026-01-01", end="2026-12-31"))
    assert r.status == "ok"
    values = [c.value for c in r.calculations]
    assert values == [410_000.0, 387_000.0]
    assert r.data["gap"] == -23_000.0                           # +3 x 2,000 amounts, -29,000 deal 19
    assert r.definitions_applied[0].term == "ARR" and r.definitions_applied[0].version == 2
    assert r.definitions_applied[0].layer == "business"
    amount = _by(r.findings, kind="field_conflict", field="amount")
    assert sorted(f.money for f in amount) == [2000.0, 2000.0, 2000.0]
    # Deal 19 exists in both systems; it is Closed Won in HubSpot only, so the ARR
    # definition counts it on one side. It must be explained by the stage, never as "missing".
    assert not _by(r.findings, kind="missing_in_a") and not _by(r.findings, kind="missing_in_b")
    stage = _by(r.findings, kind="field_conflict", field="stage")
    assert [f.key for f in stage] == ["Deal 19"] and "Counted in hubspot" in stage[0].cause_evidence
    assert ("excluded_by_definition", 1) in [(c.cause, c.count) for c in r.root_causes]
    # Every finding behind a gap can be investigated.
    for f in r.findings:
        assert engine.investigate_discrepancy(f.id, *deals).status == "ok"


def test_undefined_metric_asks_instead_of_guessing(engine, deals):
    r = engine.reconcile_metrics("Net revenue retention", list(deals))
    assert r.status == "needs_clarification" and r.calculations == []
    assert "define" in r.questions[0]


def test_investigate_and_propose_follow_the_system_of_record(engine, accounts):
    r = engine.identify_discrepancies(*accounts)
    stale = _by(r.findings, key="company12.example")[0]
    inv = engine.investigate_discrepancy(stale.id, *accounts)
    assert inv.status == "ok" and inv.data["system_of_record"] == "salesforce"
    assert inv.data["record_a"]["industry"] == "Healthcare" and inv.data["record_b"]["industry"] == "Logistics"
    p = engine.propose_resolution(stale.id, *accounts).data["proposal"]
    assert (p["type"], p["system"], p["field"], p["from"], p["to"]) == \
        ("update_field", "hubspot", "industry", "Healthcare", "Logistics")
    assert p["executed"] is False
    owner = _by(r.findings, key="company20.example", field="owner")[0]
    p2 = engine.propose_resolution(owner.id, *accounts).data["proposal"]
    assert (p2["system"], p2["to"]) == ("salesforce", "cy@seller.example")  # HubSpot owns owner


def test_unknown_discrepancy_id_is_an_error_not_a_guess(engine, accounts):
    r = engine.investigate_discrepancy("d_0000000000000000", *accounts)
    assert r.status == "error" and r.error.code == "NOT_FOUND"


def test_records_from_any_system(engine):
    erp = SourceRef(system="records", object="account", label="netsuite",
                    records=[{"Company": "Company 01", "Domain": "company01.example", "Industry": "Retail"}])
    crm = SourceRef(system="file", object="account", path=str(__import__("conftest").DATA / "hubspot_companies.csv"))
    r = engine.identify_discrepancies(erp, crm)
    assert r.status == "ok" and r.sources[0].system == "netsuite"
    assert _by(r.findings, key="company01.example", field="industry")


def test_draft_workflow_is_validated_and_never_active(engine):
    wf = WorkflowInput(name="Weekly ARR check", objective="Keep ARR equal across systems",
                       kind="metric_reconciliation", terms=["ARR"],
                       sources=[SourceRef(system="file", object="deal", path="x.csv")])
    r = engine.draft_workflow(wf)
    spec = r.data["workflow"]
    assert spec["status"] == "draft" and spec["activation"] == "none"
    assert spec["execution_permissions"]["writes"] is False
    assert "ARR v2" in spec["definitions_required"]
    for k in ("name", "objective", "trigger", "data_sources", "definitions_required", "steps", "validation_rules",
              "expected_outputs", "schedule_proposed", "failure_conditions", "approvals", "execution_permissions",
              "audit"):
        assert k in spec
    bad = engine.draft_workflow(WorkflowInput(name="Check", objective="Reconcile NRR monthly",
                                              kind="metric_reconciliation", terms=["NRR"],
                                              sources=[SourceRef(system="hubspot", object="deal")]))
    assert bad.status == "needs_clarification"
    assert any("NRR" in q for q in bad.questions) and any("not connected" in q for q in bad.questions)
