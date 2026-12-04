# Architecture, v0.1

## 1. Current architecture inventory (what was reused)

The full audit of Gohvio's private application is in Gohvio's internal notes. What this repository reuses:

| Gohvio capability (exists) | How it is reused here |
|---|---|
| Record matching and field comparison (`guardrails/cross_file.py`) | Unchanged. It powers `identify_discrepancies` and `reconcile_metrics`. The 20-row sample limit is raised per call only |
| Rules engine with Gohvio's condition semantics (`guardrails/rules_engine.py`) | Unchanged. It validates business guardrails, filters metric definitions, and finds related guardrail failures |
| Money and number coercion, money-column detection (`risk_score.py`, `currency.py`) | Unchanged |
| Salesforce export detection (`salesforce_mapping.py`) | Unchanged |
| Data Dictionary model and validation (`dictionary/core.py`) | Term keys, field limits and text validation for `business/definitions.yaml` |
| Department starter playbooks (`department_playbooks.py`) | Community starter playbooks, and community *default* terms used only where a business has none |
| Sourced ops knowledge base (`knowledge/`) | The `gohvio://knowledge` resource |
| HubSpot and Salesforce integrations (Supabase edge functions) | They can't run locally (Deno, Supabase-stored tokens), so their **logic** is ported, not the code: default fields, the 10,000-record refuse-don't-truncate cap, Salesforce API version discovery with the 59.0 fallback, and `domainFromWebsite` |
| Lumi persona and in-app task prompts | **Not shipped.** They stay private. The open prompts carry the method (evidence first, ask before assuming, never invent), not the product's prompt text |

Mirroring: `scripts/sync_core.py` copies an explicit file list at a pinned commit and rewrites only the package prefix. `CORE_SOURCE.lock` records source and mirror hashes, and `tests/test_architecture.py` fails if a mirrored file is edited. Gohvio's application remains the single source of truth.

## 2. v0.1 architecture

```
transport      MCP stdio (official Python SDK, protocol 2025-11-25 and 2026-07-28)
interface      src/gohvio_mcp      tools, resources, prompts; no business logic
intelligence   src/lumi            knowledge layers, precedence, the eight operations, audit
engine         src/gohvio_core     Gohvio's deterministic engine (mirror)
connectors     src/gohvio_connectors  HubSpot, Salesforce, files, handed-in records (read only)
installation   <home>/             one per business: instance, sources, business rules, audit
```

Tests enforce the boundaries: `lumi`, `gohvio_connectors` and `gohvio_core` never import the MCP SDK or any AI vendor SDK. Remote transport later means adding an entry point that serves the same `build()` over Streamable HTTP. That needs auth (OAuth) and per-tenant homes, which v0.1 deliberately does not build.

## 3. Security threat assessment

See [SECURITY.md](../SECURITY.md) and [RESPONSIBILITIES.md](../RESPONSIBILITIES.md).

## 4. Knowledge and contribution architecture

- **Layer 1 · Community** (`src/lumi/community`, plus starter playbooks and knowledge from the mirror): methods, starter playbooks, catalogs. Released and versioned (`manifest.yaml`), adopted by upgrading.
- **Layer 2 · Business** (`<home>/business`): definitions with `compute`, `system_of_record`, mappings, owner, version and approval; guardrails in Gohvio's rule format; playbooks. Unknown keys are refused.
- **Layer 3 · Runtime** (`lumi.knowledge.Knowledge`): `term()` resolves core safety rules > approved business definitions (active and `approved_by` set) > a labelled community default. `precedence_conflicts()` lists every conflict with the layer that won (`winner` is null between equals, which become questions via `conflicts()`). Unapproved definitions are never applied, and are never used as a system of record.
- **Reproducibility:** every result carries `versions`. The same versions return the same answer (`tests/test_determinism.py`).
- **Contributions:** see [CONTRIBUTING.md](../CONTRIBUTING.md).

## 5. MCP specifications

**Tools.** All are annotated `readOnlyHint: true`, `destructiveHint: false`, `idempotentHint: true`, and all return the `Result` envelope as structured content (JSON Schema in `outputSchema`).

| Tool | Input | Notes |
|---|---|---|
| `get_business_context` | `topic?` | Definitions, guardrails, methods, precedence, safety rules, open questions |
| `get_data_dictionary` | `term?` | Business terms plus labelled community defaults |
| `get_connected_sources` | — | Credential *presence* and location, never value |
| `identify_discrepancies` | `source_a`, `source_b`, `offset?` | Up to 200 findings per page. Stable IDs. Cause classified in code |
| `reconcile_metrics` | `term`, `sources[]`, `period?` | Needs a business definition with `compute`; otherwise `needs_clarification` |
| `investigate_discrepancy` | `discrepancy_id`, `source_a`, `source_b` | Stateless: recomputes, then finds the ID |
| `propose_resolution` | same | Follows `system_of_record`; otherwise asks. `executed: false` always |
| `draft_workflow` | `workflow` (name, objective, kind, sources, terms, trigger, schedule, notify) | Returns a `WorkflowSpec` with `status: draft`, `activation: none`, plus validation findings |

**SourceRef:** `{system: hubspot|salesforce|file|records, object: account|contact|deal, path?, records?, label?}`.

**Result envelope** (`src/lumi/contracts.py`): status, tool, tenant, summary, sources, period, definitions_applied, findings (with evidence and record refs), calculations, root_causes, certainty (measured: key, matches, not covered), recommended_actions, approval (`executed` is always false), questions, data, truncated, untrusted_content, data_notice, versions, audit_id, error.

**Resources:**
- `gohvio://safety`
- `gohvio://definitions`, `gohvio://definitions/{term}`
- `gohvio://guardrails`
- `gohvio://playbooks/business/{name}`, `gohvio://playbooks/starter/{department}`
- `gohvio://methods/{id}`, `gohvio://methodology/reconciliation`
- `gohvio://knowledge`
- `gohvio://mappings/{system}`

Stored findings are not a resource in v0.1. The server is stateless, so findings are recomputed from current data.

**Prompts:**
- `arr_reconciliation`
- `customer_reconciliation`
- `pipeline_analysis`
- `bookings_validation`
- `mql_sql_validation`
- `sf_vs_hs_discrepancy`
- `finance_vs_sales_metric`
- `workflow_design`

Each tells the client to fetch the business's definition first and never substitute a generic one.

## 6. Implementation sequence (done in v0.1)

1. Mirror of the engine, with lock and drift test.
2. Connectors: read-only HTTP, HubSpot, Salesforce, files, records.
3. Knowledge layers and precedence.
4. The eight operations with the Result contract and audit.
5. MCP interface.
6. Demo data with planted discrepancies.
7. Tests and two-client checks.
8. Docs.

**Next:**
- Live verification against HubSpot and Salesforce developer sandboxes.
- More clients (Claude Desktop, ChatGPT developer mode).
- `run_guardrails` and `get_findings` tools.
- A remote transport with auth.

## 7. Testing and verification

- `pytest` (54 tests) covers:
  - golden planted results;
  - determinism over three runs;
  - connector requests being GET only;
  - tokens absent from errors;
  - refusal over the record cap;
  - security (no credential values in config, path confinement, owner-only homes, an audit log without values, layer precedence, conflicts as questions);
  - architecture (mirror lock, no paid services, SDK independence, read-only tool surface);
  - community method rules;
  - a full stdio session with the Python SDK client.
- `scripts/check_inspector.sh` drives the same server with the MCP Inspector CLI (TypeScript SDK).
- `.claude/skills/verify-lumi-mcp/` is the pstack-style verification skill: launch, doctor, drive, evidence, cleanup.

## 8. Risks, open questions, dependencies

- **CRM-side read-only cannot be verified by the server.** The design relies on the business granting read-only credentials. `get_connected_sources` says this plainly.
- **Live CRM behaviour is unverified.** Connector tests use recorded responses. A sandbox run is the next proof.
- **The engine is borrowed through private helpers.** `discrepancies.py` raises `cross_file.SAMPLE_ROWS` under a lock and calls `_index_by_key`, `_norm_value`, `_to_number`, `_date_series`. Upstream follow-up: add a `sample_rows` parameter and public helpers in Gohvio's engine, then re-sync.
- **The mirror is a copy.** It must be re-synced when Gohvio's engine changes. The lock makes drift visible but does not prevent it. Long-term, extract the engine into a package both repos depend on.
- **Personal data:** contact records include names and emails, and they flow to the user's own AI client. That is the business's choice, but it should be stated in their own privacy notices.
- **Prompt injection** is flagged and contained (no actions exist), not eliminated. A client that also holds write tools for other systems needs its own controls.
- **Dependencies:** `mcp>=2.3,<3`, pandas<3 (same bound as Gohvio), Python ≥ 3.10.
