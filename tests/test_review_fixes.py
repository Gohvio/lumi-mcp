"""One test per blocker and HIGH finding from the first review round (Prof X,
Hulk, Dr Strange, 2 Dec 2026). Each failed on 69e829d."""
import csv
from pathlib import Path

import yaml

from lumi.contracts import Period, SourceRef

from conftest import DATA


def _write(path: Path, rows):
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader(); w.writerows(rows)
    return path


def _home_reading(home: Path, folder: Path):
    (home / "sources.yaml").write_text(f"files:\n  allowed_paths: ['{folder}', '{DATA}']\n")


def test_close_date_with_a_time_on_the_last_day_is_in_the_period(home, tmp_path):
    _home_reading(home, tmp_path)
    a = _write(tmp_path / "a.csv", [{"Deal Name": "D1", "Amount": "100", "Deal Stage": "Closed Won",
                                      "Close Date": "2026-03-31 17:00"}, {"Deal Name": "D2", "Amount": "50",
                                      "Deal Stage": "Closed Won", "Close Date": "2026-03-10T00:00:00Z"}])
    from lumi.engine import LumiEngine
    r = LumiEngine(home).reconcile_metrics("ARR", [SourceRef(system="file", object="deal", path=str(a), label="hubspot")],
                                           Period(start="2026-03-01", end="2026-03-31"))
    assert r.status == "ok" and r.calculations[0].value == 150.0


def test_the_record_id_is_the_objects_own_id(home, tmp_path):
    _home_reading(home, tmp_path)
    f = _write(tmp_path / "opps.csv", [{"Account ID": "001X", "Opportunity ID": "006Y", "Opportunity Name": "D1",
                                         "Amount": "10", "Stage": "Closed Won", "Owner": "a@x.example",
                                         "Opportunity Owner": "b@x.example"}])
    from lumi.instance import Instance
    t = Instance(home).load(SourceRef(system="file", object="deal", path=str(f)))
    assert t.meta.loc[0, "source_id"] == "006Y"
    assert any("Opportunity Owner" in n for n in t.notes)  # a dropped duplicate column is said, not silent


def test_same_file_name_on_both_sides_keeps_both_values(home, tmp_path):
    (tmp_path / "x").mkdir(); (tmp_path / "y").mkdir()
    _home_reading(home, tmp_path)
    a = _write(tmp_path / "x" / "acc.csv", [{"Company name": "C1", "Domain": "c1.example", "Segment": "Tech"}])
    b = _write(tmp_path / "y" / "acc.csv", [{"Company name": "C1", "Domain": "c1.example", "Segment": "Retail"}])
    from lumi.engine import LumiEngine
    e = LumiEngine(home)
    sa, sb = (SourceRef(system="file", object="account", path=str(p)) for p in (a, b))
    f = e.identify_discrepancies(sa, sb).findings[0]
    assert sorted(f.values.values()) == ["Retail", "Tech"]
    opts = e.propose_resolution(f.id, sa, sb).data["proposal"]["options"]
    assert sorted(o["value"] for o in opts) == ["Retail", "Tech"]


def test_stale_cause_does_not_depend_on_which_source_is_a(home, tmp_path):
    _home_reading(home, tmp_path)
    a = _write(tmp_path / "a.csv", [{"Company name": "C1", "Domain": "c1.example", "Industry": "Retail",
                                      "Last Modified Date": "2026-11-01"}])
    b = _write(tmp_path / "b.csv", [{"Company name": "C1", "Domain": "c1.example", "Industry": "Software",
                                      "Last Modified Date": "2026-11-02T23:00:00Z"}])
    from lumi.engine import LumiEngine
    e = LumiEngine(home)
    sa, sb = (SourceRef(system="file", object="account", path=str(p)) for p in (a, b))
    ab = e.identify_discrepancies(sa, sb).findings[0].cause
    ba = e.identify_discrepancies(sb, sa).findings[0].cause
    assert ab == ba == "stale_value"  # mixed date-only and zoned timestamps, no crash


def test_relative_paths_resolve_inside_the_allowed_folders(engine):
    r = engine.identify_discrepancies(SourceRef(system="file", object="account", path="hubspot_companies.csv"),
                                      SourceRef(system="file", object="account", path="data/salesforce_accounts.csv"))
    assert r.status == "ok", r.error


def test_a_duplicate_definition_blocks_the_metric(home, deals):
    # Two approved definitions are equals: neither is applied. (An unapproved duplicate
    # loses to the approved one instead; see test_rules_precedence.py.)
    d = yaml.safe_load((home / "business/definitions.yaml").read_text())
    d["terms"].append({"term": "ARR", "definition": "Another ARR", "approved_by": "CRO"})
    (home / "business/definitions.yaml").write_text(yaml.safe_dump(d))
    from lumi.engine import LumiEngine
    r = LumiEngine(home).reconcile_metrics("ARR", list(deals))
    assert r.status == "needs_clarification" and r.calculations == [] and "more than once" in r.questions[0]


def test_mixed_currencies_give_no_total(home, tmp_path):
    _home_reading(home, tmp_path)
    f = _write(tmp_path / "d.csv", [{"Deal Name": "D1", "Amount": "100", "Deal Stage": "Closed Won",
                                      "Close Date": "2026-03-01", "Currency": "USD"},
                                     {"Deal Name": "D2", "Amount": "100", "Deal Stage": "Closed Won",
                                      "Close Date": "2026-03-02", "Currency": "EUR"}])
    from lumi.engine import LumiEngine
    r = LumiEngine(home).reconcile_metrics("ARR", [SourceRef(system="file", object="deal", path=str(f))])
    assert r.calculations[0].value is None and r.status == "needs_clarification"


def test_typo_in_a_term_suggests_the_right_one(engine, deals):
    r = engine.reconcile_metrics("AAR", list(deals))
    assert r.status == "needs_clarification" and '"ARR"' in r.questions[0] and r.definitions_applied == []


def test_empty_file_says_it_is_empty(home, tmp_path):
    _home_reading(home, tmp_path)
    (tmp_path / "empty.csv").write_text("Company name,Domain\n")
    from lumi.engine import LumiEngine
    r = LumiEngine(home).identify_discrepancies(SourceRef(system="file", object="account", path=str(tmp_path / "empty.csv")),
                                                SourceRef(system="file", object="account",
                                                          path=str(DATA / "hubspot_companies.csv")))
    assert r.error.code == "NO_DATA" and "0 records" in r.error.message


def test_unexpected_errors_are_audited_not_crashed(home, tmp_path):
    _home_reading(home, tmp_path)
    (tmp_path / "bad.csv").write_bytes(b"\xff\xfe\x00bad")
    from lumi.engine import LumiEngine
    r = LumiEngine(home).identify_discrepancies(SourceRef(system="file", object="account", path=str(tmp_path / "bad.csv")),
                                                SourceRef(system="file", object="account",
                                                          path=str(DATA / "hubspot_companies.csv")))
    assert r.status == "error" and r.audit_id


# ---- round 2 (Prof X R1-R3, Hulk scheme, Dr Strange paths) ----

def test_deals_never_pair_on_another_objects_id(home, tmp_path):
    _home_reading(home, tmp_path)
    one = _write(tmp_path / "opps_1.csv", [
        {"Opportunity ID": "O1", "Account ID": "A1", "Opportunity Name": "Deal x", "Amount": "100"},
        {"Opportunity ID": "O2", "Account ID": "A2", "Opportunity Name": "Deal y", "Amount": "200"}])
    two = _write(tmp_path / "opps_2.csv", [
        {"Opportunity ID": "O1", "Account ID": "A1", "Opportunity Name": "Deal x", "Amount": "100"},
        {"Opportunity ID": "O9", "Account ID": "A2", "Opportunity Name": "Deal q", "Amount": "999"}])
    from lumi.engine import LumiEngine
    r = LumiEngine(home).identify_discrepancies(SourceRef(system="file", object="deal", path=str(one)),
                                                SourceRef(system="file", object="deal", path=str(two)))
    assert r.certainty.key["column_a"] == "record_id"
    assert sorted((f.kind, f.key) for f in r.findings) == [("missing_in_a", "O9"), ("missing_in_b", "O2")]


def test_cross_system_ids_are_not_compared_as_fields(engine, accounts):
    r = engine.identify_discrepancies(*accounts)
    assert not [f for f in r.findings if f.field in ("record_id",) or (f.field or "").startswith("related_")]


def test_gap_explanation_names_only_the_filter_that_excluded(home, tmp_path):
    _home_reading(home, tmp_path)
    a = _write(tmp_path / "a.csv", [{"Deal Name": "D3", "Amount": "10", "Deal Stage": "Closed Won",
                                      "Close Date": "2026-03-02"}])
    b = _write(tmp_path / "b.csv", [{"Deal Name": "D3", "Amount": "10", "Deal Stage": "Closed Lost",
                                      "Close Date": "2026-04-09"}])
    from lumi.engine import LumiEngine
    r = LumiEngine(home).reconcile_metrics("ARR", [SourceRef(system="file", object="deal", path=str(a), label="hubspot"),
                                                   SourceRef(system="file", object="deal", path=str(b), label="salesforce")])
    assert [f.field for f in r.findings] == ["stage"]  # no period: the close date excluded nothing


def test_file_findings_carry_the_spreadsheet_row(engine, accounts):
    r = engine.identify_discrepancies(*accounts)
    f = next(x for x in r.findings if x.key == "company12.example")
    assert [rec.row for rec in f.records] == [13, 13]  # company 12 is on row 13 of both exports


def test_paging_link_on_the_same_host_over_http_is_refused():
    import httpx, pytest
    from gohvio_connectors.base import ConnectorError, ReadOnlyHttp
    http = ReadOnlyHttp("https://demo.my.salesforce.com", "T", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={})))
    with pytest.raises(ConnectorError):
        http.get("http://demo.my.salesforce.com/services/data/v62.0/query/next")


def test_repo_relative_paths_find_the_file_in_allowed_folders(engine):
    r = engine.identify_discrepancies(SourceRef(system="file", object="account", path="demo/data/hubspot_companies.csv"),
                                      SourceRef(system="file", object="account", path="salesforce_accounts.csv"))
    assert r.status == "ok", r.error
