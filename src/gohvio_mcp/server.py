"""MCP interface only: registers standard tools, resources and prompts and calls
the Lumi engine. No business logic lives here, and nothing here is specific to
one AI client."""
from __future__ import annotations

import functools
import json
from pathlib import Path
from typing import Any, Callable, List, Optional

import anyio
from mcp.server.mcpserver import MCPServer
from mcp_types import ToolAnnotations

from gohvio_core import knowledge as ops_knowledge
from gohvio_connectors import files as file_conn, hubspot as hs_conn, salesforce as sf_conn
from lumi.contracts import Period, Result, SourceRef, WorkflowInput
from lumi.engine import VERSION, LumiEngine
from lumi.knowledge import KnowledgeError
from lumi.safety import SAFETY_RULES

TOOL_TIMEOUT_S = 120
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"

INSTRUCTIONS = (
    "Gohvio Lumi gives you this business's own definitions, guardrails and Gohvio's shared methods, and "
    "deterministic checks over its CRM and file data. Rules: " + " ".join(SAFETY_RULES)
)

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
READ_ONLY_EXTERNAL = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True,
                                     open_world_hint=True)


def build(home: Path, connector_factory: Optional[Callable[[str], Any]] = None) -> MCPServer:
    engine = LumiEngine(home, connector_factory)
    mcp = MCPServer(name="gohvio-lumi", title="Gohvio Lumi", version=VERSION, instructions=INSTRUCTIONS,
                    website_url="https://gohvio.io")

    async def run(fn: Callable[[], Result]) -> Result:
        with anyio.fail_after(TOOL_TIMEOUT_S):
            return await anyio.to_thread.run_sync(fn)

    # ------------------------------ tools ------------------------------
    @mcp.tool(annotations=READ_ONLY)
    async def get_business_context(topic: Optional[str] = None) -> Result:
        """This business's approved definitions and guardrails (optionally about one topic, e.g. "ARR"), Gohvio's
        shared methods, the precedence between them, the safety rules, and any conflicts the business must resolve."""
        return await run(lambda: engine.get_business_context(topic))

    @mcp.tool(annotations=READ_ONLY)
    async def get_data_dictionary(term: Optional[str] = None) -> Result:
        """KPI and business definitions with calculations, owners, source field mappings, version and approval
        status. Business definitions first; community defaults only where the business has none (labelled)."""
        return await run(lambda: engine.get_data_dictionary(term))

    @mcp.tool(annotations=READ_ONLY)
    async def get_connected_sources() -> Result:
        """Which business systems this installation can read (HubSpot, Salesforce, files, records you pass in),
        whether a credential is present (never its value), and the access level (read only)."""
        return await run(engine.get_connected_sources)

    @mcp.tool(annotations=READ_ONLY_EXTERNAL)
    async def identify_discrepancies(source_a: SourceRef, source_b: SourceRef, offset: int = 0) -> Result:
        """Compare two sources of the same object (e.g. HubSpot vs Salesforce accounts) record by record: records
        missing on either side and field conflicts, each with a stable ID, evidence and a code-classified cause.
        Sources: {"system": "hubspot"|"salesforce", "object": ...}, {"system": "file", "path": ...}, or
        {"system": "records", "records": [...], "label": "netsuite"} for data read from any other system."""
        return await run(lambda: engine.identify_discrepancies(source_a, source_b, max(0, offset)))

    @mcp.tool(annotations=READ_ONLY_EXTERNAL)
    async def reconcile_metrics(term: str, sources: List[SourceRef], period: Optional[Period] = None) -> Result:
        """Compute one business metric (e.g. ARR) in each source with the business's own approved definition,
        and explain the gap with the records behind it. Asks instead of guessing when the definition is missing."""
        return await run(lambda: engine.reconcile_metrics(term, sources[:4], period))

    @mcp.tool(annotations=READ_ONLY_EXTERNAL)
    async def investigate_discrepancy(discrepancy_id: str, source_a: SourceRef, source_b: SourceRef) -> Result:
        """Evidence for one discrepancy from identify_discrepancies: both records, the likely cause and why, the
        system of record, related guardrail failures, governing definitions and the investigation method."""
        return await run(lambda: engine.investigate_discrepancy(discrepancy_id, source_a, source_b))

    @mcp.tool(annotations=READ_ONLY_EXTERNAL)
    async def propose_resolution(discrepancy_id: str, source_a: SourceRef, source_b: SourceRef) -> Result:
        """A proposed fix for one discrepancy, decided by the business's system of record, with the approver.
        Never executed: nothing is changed in any system."""
        return await run(lambda: engine.propose_resolution(discrepancy_id, source_a, source_b))

    @mcp.tool(annotations=READ_ONLY)
    async def draft_workflow(workflow: WorkflowInput) -> Result:
        """Turn a business objective into a structured workflow specification (trigger, sources, definitions,
        steps, validation, outputs, schedule, failure conditions, approvals, permissions, audit) and validate it
        against the business's definitions and connections. Draft only: never scheduled or activated."""
        return await run(lambda: engine.draft_workflow(workflow))

    # ---------------------------- resources ----------------------------
    def js(obj: Any) -> str:
        return json.dumps(obj, indent=2, default=str)

    def readable(fn: Callable[..., str]) -> Callable[..., str]:
        """A resource that needs the business rules says what to fix if they are invalid."""
        @functools.wraps(fn)
        def wrapper(*a: Any, **kw: Any) -> str:
            try:
                return fn(*a, **kw)
            except KnowledgeError as e:
                return f"The business rules could not be loaded: {e.message} {e.next_step}"
        return wrapper

    @mcp.resource("gohvio://safety", mime_type="text/plain", title="Core safety rules")
    def safety() -> str:
        return "\n".join(f"- {r}" for r in SAFETY_RULES)

    @mcp.resource("gohvio://definitions", mime_type="application/json", title="Business definitions")
    def definitions() -> str:
        return js(engine.get_data_dictionary().data)

    @mcp.resource("gohvio://definitions/{term}", mime_type="application/json", title="One business definition")
    def definition(term: str) -> str:
        r = engine.get_data_dictionary(term)
        return js(r.data or {"status": r.status, "summary": r.summary})

    @mcp.resource("gohvio://guardrails", mime_type="application/json", title="Business guardrails")
    @readable
    def guardrails() -> str:
        return js([r.model_dump(exclude_none=True) for r in engine.kn.guardrails.rules])

    @mcp.resource("gohvio://playbooks/business/{name}", mime_type="text/markdown", title="Business playbook")
    @readable
    def business_playbook(name: str) -> str:
        return engine.kn.playbooks.get(name, f"No business playbook named {name}.")

    @mcp.resource("gohvio://playbooks/starter/{department}", mime_type="application/json",
                  title="Gohvio starter playbook (community)")
    @readable
    def starter_playbook(department: str) -> str:
        return js(engine.kn.community["playbooks"].get(department.lower(), []))

    @mcp.resource("gohvio://methods/{method_id}", mime_type="application/json", title="Gohvio method (community)")
    @readable
    def method(method_id: str) -> str:
        return js(engine.kn.community["methods"].get(method_id, {"error": f"No method {method_id}."}))

    @mcp.resource("gohvio://methodology/reconciliation", mime_type="application/json",
                  title="Reconciliation methodology")
    @readable
    def reconciliation_method() -> str:
        return js(engine.kn.community["methods"]["reconciliation"])

    @mcp.resource("gohvio://knowledge", mime_type="application/json", title="Sourced RevOps knowledge (community)")
    def knowledge() -> str:
        data = ops_knowledge.load()
        return js({"version": data.get("version"), "entries": data.get("entries", [])})

    @mcp.resource("gohvio://mappings/{system}", mime_type="application/json", title="Source field mappings")
    def mappings(system: str) -> str:
        table = {"hubspot": hs_conn.PROPS, "salesforce": sf_conn.FIELDS,
                 "file": {"header_aliases": file_conn.ALIASES}}.get(system.lower())
        return js(table if table is not None else {"error": f"No mapping for {system}."})

    # ----------------------------- prompts -----------------------------
    def prompt_text(name: str, **args: str) -> str:
        body = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
        for k, v in args.items():
            body = body.replace("{" + k + "}", (v or "").strip()[:200] or "(not given)")
        return body

    @mcp.prompt(title="ARR reconciliation")
    def arr_reconciliation(source_a: str = "hubspot", source_b: str = "salesforce", period: str = "") -> str:
        """Reconcile ARR between two sources using the business's own ARR definition."""
        return prompt_text("arr_reconciliation", source_a=source_a, source_b=source_b, period=period)

    @mcp.prompt(title="Customer reconciliation")
    def customer_reconciliation(source_a: str = "hubspot", source_b: str = "salesforce") -> str:
        """Find customers (accounts) that disagree or are missing between two sources."""
        return prompt_text("customer_reconciliation", source_a=source_a, source_b=source_b)

    @mcp.prompt(title="Pipeline analysis")
    def pipeline_analysis(source: str = "hubspot", period: str = "") -> str:
        """Analyse pipeline and coverage with the business's definition of qualified pipeline."""
        return prompt_text("pipeline_analysis", source=source, period=period)

    @mcp.prompt(title="Bookings validation")
    def bookings_validation(source: str = "salesforce", period: str = "") -> str:
        """Validate bookings against the business's definition and guardrails."""
        return prompt_text("bookings_validation", source=source, period=period)

    @mcp.prompt(title="MQL and SQL validation")
    def mql_sql_validation(source: str = "hubspot", period: str = "") -> str:
        """Check MQL and SQL records against the business's lifecycle definitions."""
        return prompt_text("mql_sql_validation", source=source, period=period)

    @mcp.prompt(title="Salesforce vs HubSpot discrepancy investigation")
    def sf_vs_hs_discrepancy(object: str = "account") -> str:
        """Find, investigate and propose fixes for Salesforce vs HubSpot discrepancies."""
        return prompt_text("sf_vs_hs_discrepancy", object=object)

    @mcp.prompt(title="Finance vs Sales metric reconciliation")
    def finance_vs_sales_metric(metric: str = "ARR", finance_source: str = "", sales_source: str = "") -> str:
        """Reconcile a metric reported by Finance with the same metric in the sales system."""
        return prompt_text("finance_vs_sales_metric", metric=metric, finance_source=finance_source,
                           sales_source=sales_source)

    @mcp.prompt(title="Automated workflow design")
    def workflow_design(objective: str = "") -> str:
        """Design a recurring check as a validated draft workflow (never activated)."""
        return prompt_text("workflow_design", objective=objective)

    return mcp
