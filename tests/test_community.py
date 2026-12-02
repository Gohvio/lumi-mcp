"""Community methods (layer 1) must be well-formed, carry examples, and never
define a business's own terms."""
from pathlib import Path

import yaml

METHODS = Path(__file__).resolve().parent.parent / "src" / "lumi" / "community" / "methods"
RESERVED = {"term", "terms", "definition", "definitions", "compute", "system_of_record"}


def test_every_method_is_versioned_and_has_steps():
    files = sorted(METHODS.glob("*.yaml"))
    assert len(files) >= 4
    for p in files:
        m = yaml.safe_load(p.read_text())
        assert m["id"] == p.stem and isinstance(m["version"], int) and m["title"] and m["summary"]
        assert m.get("steps") or m.get("causes"), p


def test_methods_never_define_business_terms():
    for p in METHODS.glob("*.yaml"):
        m = yaml.safe_load(p.read_text())
        assert not RESERVED & set(m), f"{p.name} tries to define a business term"


def test_method_examples_hold():
    cov = yaml.safe_load((METHODS / "pipeline_coverage.yaml").read_text())["examples"][0]
    assert cov["given"]["open_pipeline_in_period"] / cov["given"]["remaining_target"] == cov["expect"]["coverage"]
    m = yaml.safe_load((METHODS / "metric_reconciliation.yaml").read_text())["examples"][0]
    assert m["given"]["a_total"] - m["given"]["b_total"] == m["expect"]["gap"]


def test_reconciliation_method_matches_the_engine():
    from gohvio_core.guardrails import cross_file as xf
    text = (METHODS / "reconciliation.yaml").read_text()
    assert f"{int(xf.KEY_MIN_UNIQUE * 100)}%" in text and f"{int(xf.KEY_MIN_OVERLAP * 100)}%" in text
    assert str(xf.MONEY_TOLERANCE) in text
