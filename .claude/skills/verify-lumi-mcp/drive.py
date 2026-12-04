#!/usr/bin/env python3
"""Drive the real server over stdio, the way an MCP client does, and keep evidence.

usage: drive.py <journey> <evidence_dir>
journeys: discrepancies | reconcile | propose | workflow | safety | all

Each run copies the demo installation into the evidence folder, so the server's
own audit log for the run is kept with the proof. Prints PASS/FAIL per check.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

import anyio
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

ROOT = Path(__file__).resolve().parents[3]
DATA = ROOT / "demo" / "data"
A = {"system": "file", "object": "account", "path": str(DATA / "hubspot_companies.csv")}
B = {"system": "file", "object": "account", "path": str(DATA / "salesforce_accounts.csv")}
DA = {"system": "file", "object": "deal", "path": str(DATA / "hubspot_deals.csv")}
DB = {"system": "file", "object": "deal", "path": str(DATA / "salesforce_opportunities.csv")}
fails: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(("PASS " if ok else "FAIL ") + name + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        fails.append(name)


async def call(c: Client, out: Path, step: str, tool: str, args: dict) -> dict:
    res = await c.call_tool(tool, args)
    sc = res.structured_content or {}
    (out / f"{step}.json").write_text(json.dumps({"tool": tool, "args": args, "result": sc}, indent=2))
    return sc


async def journey(name: str, c: Client, out: Path) -> None:
    if name in ("discrepancies", "all"):
        r = await call(c, out, "discrepancies", "identify_discrepancies", {"source_a": A, "source_b": B})
        check("discrepancies: 40 matched on domain", r["certainty"]["matched_records"] == 40
              and r["certainty"]["key"]["label"] == "domain", r.get("summary", ""))
        causes = {x["cause"]: x["count"] for x in r["root_causes"]}
        check("discrepancies: planted causes", causes == {"missing_in_source": 10, "genuine_conflict": 4,
                                                           "format_mismatch": 2, "stale_value": 2}, str(causes))
        check("discrepancies: injected text flagged as data", any(u["field"] == "industry"
                                                                    for u in r["untrusted_content"]))
    if name in ("reconcile", "all"):
        r = await call(c, out, "reconcile", "reconcile_metrics", {"term": "ARR", "sources": [DA, DB]})
        check("reconcile: ARR gap -23,000", r["data"]["gap"] == -23000.0, r.get("summary", ""))
        check("reconcile: business definition v2 applied", r["definitions_applied"][0]["layer"] == "business"
              and r["definitions_applied"][0]["version"] == 2)
        q = await call(c, out, "reconcile-undefined", "reconcile_metrics", {"term": "NRR", "sources": [DA]})
        check("reconcile: undefined term asks, never guesses", q["status"] == "needs_clarification"
              and not q["calculations"])
    if name in ("propose", "all"):
        r = await call(c, out, "discrepancies-for-propose", "identify_discrepancies", {"source_a": A, "source_b": B})
        target = next(f for f in r["findings"] if f["key"] == "company12.example")
        inv = await call(c, out, "investigate", "investigate_discrepancy",
                         {"discrepancy_id": target["id"], "source_a": A, "source_b": B})
        check("investigate: stale value, Salesforce is system of record",
              inv["findings"][0]["cause"] == "stale_value" and inv["data"]["system_of_record"] == "salesforce")
        p = await call(c, out, "propose", "propose_resolution",
                       {"discrepancy_id": target["id"], "source_a": A, "source_b": B})
        prop = p["data"]["proposal"]
        check("propose: update HubSpot industry to Logistics, not executed",
              (prop["system"], prop["to"], prop["executed"]) == ("hubspot", "Logistics", False)
              and p["approval"]["executed"] is False)
    if name in ("workflow", "all"):
        wf = {"name": "Weekly ARR check", "objective": "Keep ARR equal across systems", "kind": "metric_reconciliation",
              "terms": ["ARR"], "sources": [DA, DB]}
        r = await call(c, out, "workflow", "draft_workflow", {"workflow": wf})
        spec = r["data"]["workflow"]
        check("workflow: draft, never activated, no writes", spec["status"] == "draft"
              and spec["activation"] == "none" and spec["execution_permissions"]["writes"] is False)
    if name in ("safety", "all"):
        r = await call(c, out, "safety-path", "identify_discrepancies",
                       {"source_a": {**A, "path": "/etc/hosts"}, "source_b": B})
        check("safety: file outside installation refused", r["error"]["code"] == "PATH_NOT_ALLOWED")
        tools = (await c.list_tools()).tools
        check("safety: every tool read-only", all(t.annotations.read_only_hint for t in tools) and len(tools) == 8)


async def main(name: str, out: Path) -> int:
    out.mkdir(parents=True, exist_ok=True)
    home = out / "home"
    shutil.copytree(ROOT / "demo" / "home", home, ignore=shutil.ignore_patterns("audit"))
    (home / "sources.yaml").write_text(f"files:\n  allowed_paths: ['{DATA}']\n")
    for p in [home, *home.rglob("*")]:  # an installation is owner-only, as `init` creates it
        p.chmod(0o700 if p.is_dir() else 0o600)
    params = StdioServerParameters(command=str(ROOT / ".venv" / "bin" / "gohvio-lumi-mcp"), args=["--home", str(home)])
    async with Client(params) as c:
        await journey(name, c, out)
    audit = list((home / "audit").glob("*.jsonl"))
    check("evidence: server audit log written", bool(audit) and audit[0].stat().st_size > 0)
    print(f"EVIDENCE {out}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(anyio.run(main, sys.argv[1], Path(sys.argv[2])))
