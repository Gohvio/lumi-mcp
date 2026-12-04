"""Client 1: the official MCP Python SDK client, over a real stdio subprocess.
(Client 2, the MCP Inspector CLI on the TypeScript SDK, runs in
scripts/check_inspector.sh and the verify-lumi-mcp skill.)"""
import sys
from pathlib import Path

import anyio
from mcp.client import Client
from mcp.client.stdio import StdioServerParameters

from conftest import DATA


def _params(home: Path) -> StdioServerParameters:
    return StdioServerParameters(command=sys.executable, args=["-m", "gohvio_mcp", "--home", str(home)])


def test_discovery_and_a_full_investigation_over_stdio(home):
    async def go():
        async with Client(_params(home)) as c:
            tools = {t.name for t in (await c.list_tools()).tools}
            assert tools == {"get_business_context", "get_data_dictionary", "get_connected_sources",
                             "identify_discrepancies", "reconcile_metrics", "investigate_discrepancy",
                             "propose_resolution", "draft_workflow"}
            assert len((await c.list_prompts()).prompts) == 8
            uris = {str(r.uri) for r in (await c.list_resources()).resources}
            assert {"gohvio://safety", "gohvio://definitions", "gohvio://guardrails"} <= uris
            a = {"system": "file", "object": "account", "path": str(DATA / "hubspot_companies.csv")}
            b = {"system": "file", "object": "account", "path": str(DATA / "salesforce_accounts.csv")}
            found = (await c.call_tool("identify_discrepancies", {"source_a": a, "source_b": b})).structured_content
            assert found["status"] == "ok" and found["certainty"]["matched_records"] == 40
            target = next(f for f in found["findings"] if f["key"] == "company12.example")
            prop = (await c.call_tool("propose_resolution",
                                      {"discrepancy_id": target["id"], "source_a": a, "source_b": b})).structured_content
            assert prop["data"]["proposal"]["executed"] is False and prop["approval"]["executed"] is False
            text = (await c.read_resource("gohvio://safety")).contents[0].text
            assert "Read and propose only" in text
            bad = (await c.call_tool("identify_discrepancies",
                                     {"source_a": {**a, "path": "/etc/hosts"}, "source_b": b})).structured_content
            assert bad["error"]["code"] == "PATH_NOT_ALLOWED"
    anyio.run(go)


def test_invalid_input_is_rejected_by_schema(home):
    async def go():
        async with Client(_params(home)) as c:
            r = await c.call_tool("identify_discrepancies",
                                  {"source_a": {"system": "oracle", "object": "account"},
                                   "source_b": {"system": "file", "object": "account"}})
            assert r.is_error
    anyio.run(go)
