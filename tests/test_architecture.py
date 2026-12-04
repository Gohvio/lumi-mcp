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


# Hulk, 4 Dec 2026 (lumi-mcp safety scan): the mirror is copied byte for byte,
# so an email address or UUID in a private-repo comment would reach this public
# repo on the next sync. gitleaks catches keys, not personal data. This checks
# emails and dashed UUIDs only; it does not catch names, phone numbers or CRM
# record IDs.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@((?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,})")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_PLACEHOLDER_DOMAINS = {"domain.tld"}  # a format example in a docstring, not an address


def _safe_domain(dom: str) -> bool:
    return (dom == "gohvio.io" or dom.endswith((".gohvio.io", ".example", ".test"))
            or dom in _PLACEHOLDER_DOMAINS)


def _published_files():
    """Every file under the mirror, the demo and evidence that git would ship:
    tracked files plus untracked ones not ignored, so a new file is checked
    before it is committed."""
    import subprocess
    dirs = ["src/gohvio_core", "demo", "evidence"]
    try:
        out = subprocess.run(["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", *dirs],
                             cwd=ROOT, capture_output=True, text=True, check=True).stdout
        return [ROOT / f for f in out.splitlines() if (ROOT / f).is_file()]
    except (OSError, subprocess.CalledProcessError):  # not a git checkout (e.g. an sdist)
        return [p for d in dirs if (ROOT / d).exists() for p in (ROOT / d).rglob("*") if p.is_file()]


def _personal_data_problems(files):
    """File and line of each hit, never the match: it may be personal data, and
    CI logs on a public repo are public. Kept out of the test function so that
    `pytest -l` (show locals) has no match or file text to print."""
    problems = []
    for p in files:
        try:
            text = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue  # binary; the published folders hold text files today
        rel = p.relative_to(ROOT)
        for m in _EMAIL.finditer(text):
            if not _safe_domain(m.group(1).lower()):
                problems.append(f"{rel}:{text.count(chr(10), 0, m.start()) + 1}: email outside .example/.test/gohvio.io")
        for m in _UUID.finditer(text):
            problems.append(f"{rel}:{text.count(chr(10), 0, m.start()) + 1}: UUID")
    return problems


def test_safe_domains_are_exact():
    assert _safe_domain("gohvio.io") and _safe_domain("app.gohvio.io") and _safe_domain("acme.example")
    assert not _safe_domain("notgohvio.io") and not _safe_domain("evilgohvio.io")
    assert not _safe_domain("acme.examples.com")


def test_no_real_email_or_uuid_in_mirrored_or_demo_files():
    files = _published_files()
    assert any("gohvio_core" in str(p) for p in files), "found no mirrored files to check"
    problems = _personal_data_problems(files)
    assert not problems, "; ".join(problems)
