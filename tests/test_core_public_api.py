"""lumi-mcp uses only the mirrored engine's public API.

The engine (src/gohvio_core/, mirrored from Gohvio's app) names its public
functions in the PUBLIC API section of guardrails/cross_file.py. Underscore
names are internal and may change on any sync. Before v117.03 lumi-mcp called
eight of them and overwrote cross_file.SAMPLE_ROWS under a lock to see every
disagreement; that override silently stopped working when the engine took
sample_rows as an argument. These tests keep both from coming back.
"""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CALLERS = [p for d in ("src/lumi", "src/gohvio_mcp", "src/gohvio_connectors", "tests", "scripts")
           for p in (ROOT / d).rglob("*.py")]


def _core_aliases(tree: ast.AST):
    """Names in this file bound to a gohvio_core module or object."""
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            for a in n.names:
                if a.name.startswith("gohvio_core"):
                    names.add(a.asname or a.name.split(".")[0])
        elif isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("gohvio_core"):
            for a in n.names:
                names.add(a.asname or a.name)
    return names


def test_no_caller_reaches_into_the_engine_privately():
    problems = []
    for p in CALLERS:
        tree = ast.parse(p.read_text(encoding="utf-8"))
        aliases = _core_aliases(tree)
        for n in ast.walk(tree):
            if isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("gohvio_core"):
                problems += [f"{p.name}:{n.lineno} imports {a.name}" for a in n.names if a.name.startswith("_")]
            if isinstance(n, ast.Attribute) and n.attr.startswith("_") and not n.attr.startswith("__"):
                base = n.value
                while isinstance(base, ast.Attribute):  # disc.xf._x
                    if base.attr in aliases:
                        break
                    base = base.value
                hit = (isinstance(base, ast.Name) and base.id in aliases) or \
                      (isinstance(base, ast.Attribute) and base.attr in aliases)
                if hit:
                    problems.append(f"{p.name}:{n.lineno} uses .{n.attr}")
    assert not problems, "private engine access: " + "; ".join(problems)


def test_no_caller_overwrites_engine_state():
    """Setting a module attribute on the engine (the old SAMPLE_ROWS lock) is
    shared mutable state across requests. Pass arguments instead."""
    problems = []
    for p in CALLERS:
        if p.parent.name == "tests":
            continue  # tests may monkeypatch on purpose
        tree = ast.parse(p.read_text(encoding="utf-8"))
        aliases = _core_aliases(tree)
        for n in ast.walk(tree):
            targets = n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, (ast.AugAssign, ast.AnnAssign)) else []
            for t in targets:
                if isinstance(t, ast.Attribute) and isinstance(t.value, ast.Name) and t.value.id in aliases:
                    problems.append(f"{p.name}:{n.lineno} sets {t.value.id}.{t.attr}")
    assert not problems, "; ".join(problems)


def test_the_limit_is_the_engines_own():
    from gohvio_core.guardrails import cross_file as xf
    from lumi import discrepancies as disc
    assert disc.MAX_DISCREPANCIES == xf.MAX_SAMPLE_ROWS


def test_more_than_twenty_disagreements_are_all_listed(engine):
    """The engine's default lists 20 examples. lumi-mcp must ask for every one:
    30 accounts whose industry disagrees give 30 discrepancies, not 20."""
    from lumi.contracts import SourceRef
    n = 30
    a = SourceRef(system="records", object="account", label="erp",
                  records=[{"Company": f"Company {i:02d}", "Domain": f"c{i:02d}.example", "Industry": "Retail"}
                           for i in range(n)])
    b = SourceRef(system="records", object="account", label="crm",
                  records=[{"Company": f"Company {i:02d}", "Domain": f"c{i:02d}.example", "Industry": "Banking"}
                           for i in range(n)])
    r = engine.identify_discrepancies(a, b)
    assert r.status == "ok", r
    industry = [f for f in r.findings if f.field == "industry"]
    assert r.data["total_discrepancies"] >= n
    assert len(industry) == n, len(industry)
    assert len({f.key for f in industry}) == n
