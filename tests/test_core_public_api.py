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
CORE = ROOT / "src" / "gohvio_core"
CALLER_DIRS = ("src/lumi", "src/gohvio_mcp", "src/gohvio_connectors", "tests", "scripts")
THIS = Path(__file__).resolve()

# The eight helpers lumi-mcp used to call. They no longer exist in the engine,
# so any use of them is a regression wherever it appears.
RETIRED = {"_norm_value", "_to_number", "_keys", "_index_by_key", "_sheet_row",
           "_date_format", "_to_date", "_date_series"}


def _top_level_names(pred):
    """Names defined at the top of any mirrored engine module."""
    out = set()
    for p in CORE.rglob("*.py"):
        for n in ast.parse(p.read_text(encoding="utf-8")).body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                names = [n.name]
            elif isinstance(n, ast.Assign):
                names = [t.id for t in n.targets if isinstance(t, ast.Name)]
            elif isinstance(n, ast.AnnAssign) and isinstance(n.target, ast.Name):
                names = [n.target.id]
            else:
                names = []
            out.update(x for x in names if pred(x))
    return out


PRIVATE = _top_level_names(lambda x: x.startswith("_") and not x.startswith("__")) | RETIRED


def _callers():
    return [p for d in CALLER_DIRS for p in (ROOT / d).rglob("*.py") if p.resolve() != THIS]


def _engine_handles(trees):
    """Every name any caller binds to something from gohvio_core ("xf",
    "dict_core", ...). A handle reached another way (disc.xf, or
    `from lumi.discrepancies import xf`) keeps its name, so it is still seen."""
    names = set()
    for tree in trees:
        for n in ast.walk(tree):
            if isinstance(n, ast.Import):
                names.update(a.asname or a.name.split(".")[0] for a in n.names if a.name.startswith("gohvio_core"))
            elif isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("gohvio_core"):
                names.update(a.asname or a.name for a in n.names)
    return names


def _through_engine(node, handles):
    """True when an expression is, or reaches through, an engine handle."""
    while isinstance(node, (ast.Attribute, ast.Call, ast.Subscript)):
        if isinstance(node, ast.Attribute) and node.attr in handles:
            return True
        node = node.func if isinstance(node, ast.Call) else node.value
    return isinstance(node, ast.Name) and node.id in handles


def private_access(tree, handles):
    """[(line, name)] for every private engine name a module reaches."""
    hits = []
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module and n.module.startswith("gohvio_core"):
            hits += [(n.lineno, a.name) for a in n.names if a.name.startswith("_") and not a.name.startswith("__")]
        elif isinstance(n, ast.Attribute):
            if n.attr in RETIRED or (n.attr in PRIVATE and _through_engine(n.value, handles)):
                hits.append((n.lineno, n.attr))
        elif (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("getattr", "hasattr")
              and len(n.args) >= 2 and isinstance(n.args[1], ast.Constant)
              and n.args[1].value in PRIVATE and _through_engine(n.args[0], handles)):
            hits.append((n.lineno, n.args[1].value))
    return hits


def engine_writes(tree, handles):
    """[(line, name)] for every assignment to an engine module attribute."""
    hits = []

    def targets(t):
        if isinstance(t, (ast.Tuple, ast.List)):
            for e in t.elts:
                yield from targets(e)
        elif isinstance(t, ast.Starred):
            yield from targets(t.value)
        else:
            yield t

    for n in ast.walk(tree):
        if isinstance(n, ast.Assign):
            ts = [x for t in n.targets for x in targets(t)]
        elif isinstance(n, (ast.AugAssign, ast.AnnAssign)):
            ts = list(targets(n.target))
        elif isinstance(n, ast.Delete):
            ts = [x for t in n.targets for x in targets(t)]
        else:
            ts = []
        hits += [(n.lineno, t.attr) for t in ts
                 if isinstance(t, ast.Attribute) and _through_engine(t.value, handles)]
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in ("setattr", "delattr")
                and n.args and _through_engine(n.args[0], handles)):
            hits.append((n.lineno, "setattr"))
    return hits


def _parsed():
    files = _callers()
    trees = {p: ast.parse(p.read_text(encoding="utf-8")) for p in files}
    return trees, _engine_handles(trees.values())


def test_the_guards_catch_what_they_are_for():
    """Each pattern below once existed or is an easy way back. If a guard
    misses one, it is a false pass (Prof Xavier, 4 Dec 2026)."""
    handles = {"xf"}
    caught = {
        "norm = disc.xf._norm_value": private_access,
        "from lumi.discrepancies import xf\nxf._to_number(1)": private_access,
        "getattr(xf, '_canonical_fields')": private_access,
        "xf._display(1)": private_access,
        "disc.xf._display(1)": private_access,
        "disc.xf.SAMPLE_ROWS = 5": engine_writes,
        "a, xf.SAMPLE_ROWS = 1, 2": engine_writes,
        "setattr(xf, 'SAMPLE_ROWS', 5)": engine_writes,
        "xf.SAMPLE_ROWS += 1": engine_writes,
    }
    for src, guard in caught.items():
        assert guard(ast.parse(src), handles), f"{guard.__name__} missed: {src!r}"
    # Not engine access: lumi's own private attributes, and public engine names.
    for src in ("self._cache = {}", "x = self._cache", "xf.norm_value(1)", "n = xf.MAX_SAMPLE_ROWS"):
        tree = ast.parse(src)
        assert not private_access(tree, handles) and not engine_writes(tree, handles), src


def test_no_caller_reaches_into_the_engine_privately():
    trees, handles = _parsed()
    assert "xf" in handles, "found no engine handles to check"
    problems = [f"{p.relative_to(ROOT)}:{line} uses {name}"
                for p, t in trees.items() for line, name in private_access(t, handles)]
    assert not problems, "private engine access: " + "; ".join(problems)


def test_no_caller_overwrites_engine_state():
    """Setting an attribute on the engine (the old SAMPLE_ROWS lock) is shared
    mutable state across requests. Pass arguments instead."""
    trees, handles = _parsed()
    problems = [f"{p.relative_to(ROOT)}:{line} sets {name}"
                for p, t in trees.items() if p.parent.name != "tests"  # tests may monkeypatch on purpose
                for line, name in engine_writes(t, handles)]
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
