"""Structural guarantees: the mirror is untouched, no paid-service code ships,
the engine is independent of the MCP SDK, and no tool can write."""
import ast
import hashlib
import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"


def test_core_mirror_matches_its_lock():
    lock = json.loads((ROOT / "CORE_SOURCE.lock").read_text())
    for e in lock["files"]:
        data = (SRC / "gohvio_core" / e["path"]).read_bytes()
        assert hashlib.sha256(data).hexdigest() == e["mirror_sha256"], f"{e['path']} was edited by hand"
    assert (SRC / "gohvio_core" / "SOURCE_COMMIT").read_text().strip() == lock["source_commit"]


def test_no_paid_gohvio_services_in_the_build():
    for p in SRC.rglob("*.py"):
        text = p.read_text(encoding="utf-8").lower()
        assert not re.search(r"\b(jev|typesafe)\b", text), f"{p} mentions a paid model service"
        assert "api.anthropic.com" not in text and "api.openai.com" not in text, f"{p} calls a model API"


def _imports(path: Path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            yield from (a.name for a in n.names)
        elif isinstance(n, ast.ImportFrom) and n.module:
            yield n.module


def test_intelligence_and_connectors_do_not_depend_on_the_mcp_sdk():
    for pkg in ("lumi", "gohvio_connectors", "gohvio_core"):
        for p in (SRC / pkg).rglob("*.py"):
            bad = [m for m in _imports(p) if m == "mcp" or m.startswith("mcp.") or m.startswith("mcp_types")]
            assert not bad, f"{p} imports {bad}"


def test_no_client_specific_sdk_in_the_core():
    for pkg in ("lumi", "gohvio_connectors"):
        for p in (SRC / pkg).rglob("*.py"):
            bad = [m for m in _imports(p) if m.split(".")[0] in ("anthropic", "openai")]
            assert not bad, f"{p} imports {bad}"


def test_every_tool_is_read_only_and_none_writes():
    import anyio
    from gohvio_mcp.server import build
    server = build(ROOT / "demo" / "home")
    tools = anyio.run(server.list_tools)
    assert len(tools) == 8
    for t in tools:
        assert t.annotations.read_only_hint is True and t.annotations.destructive_hint is False, t.name
        assert not re.search(r"(update|delete|send|execute|write|create|activate|apply)", t.name), t.name
        assert t.output_schema, f"{t.name} has no structured output schema"


def test_connectors_only_use_the_read_only_client():
    for p in (SRC / "gohvio_connectors").glob("*.py"):
        if p.name == "base.py":
            continue
        text = p.read_text(encoding="utf-8")
        assert "httpx.Client(" not in text and "requests." not in text, f"{p} bypasses ReadOnlyHttp"
        if "ReadOnlyHttp(" in text:
            assert "post_allow=()" in text, f"{p} allows POST"
