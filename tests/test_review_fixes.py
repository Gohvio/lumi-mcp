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
    d = yaml.safe_load((home / "business/definitions.yaml").read_text())
    d["terms"].append({"term": "ARR", "definition": "Another ARR"})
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
