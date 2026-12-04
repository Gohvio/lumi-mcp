---
name: verify-lumi-mcp
description: Drive the Gohvio Lumi MCP server (stdio) the way an MCP client does, with the demo installation, and keep the evidence. Use before saying a change to tools, resources, prompts, connectors or the engine works. Covers two independent clients (MCP Python SDK, MCP Inspector CLI on the TypeScript SDK).
---

# verify-lumi-mcp

Proof comes from driving the real server over stdio, not from reading the diff. This skill follows pstack's `create-verification-skill` method (Lauren Tan, MIT, github.com/cursor/plugins).

```bash
.claude/skills/verify-lumi-mcp/verify.sh launch          # build once: venv, install, demo data
.claude/skills/verify-lumi-mcp/verify.sh doctor          # worth driving? version, core commit, 8 read-only tools
.claude/skills/verify-lumi-mcp/verify.sh drive all       # every journey; PASS/FAIL per check; prints EVIDENCE folder
.claude/skills/verify-lumi-mcp/verify.sh drive propose   # one journey
.claude/skills/verify-lumi-mcp/verify.sh inspector       # client 2: MCP Inspector CLI (needs npx)
.claude/skills/verify-lumi-mcp/verify.sh cleanup         # stops stray servers from this checkout; evidence kept
```

## Launch

There is no long-lived server: an MCP stdio server lives as long as its client.
- `launch` builds the venv with Python ≥ 3.10, installs the package, and regenerates `demo/data`.
- Ready means `gohvio-lumi-mcp --help` answers.
- No credentials are needed: the demo installation reads files only.

## Doctor

Read-only. It loads the server in process and checks:
- the version;
- the mirrored core commit;
- exactly 8 tools, all `readOnlyHint`.

Run it first whenever anything looks off.

## Drive

`drive.py` is a real MCP client (the official Python SDK) that spawns `gohvio-lumi-mcp --home <copy>` over stdio.
- Each run copies `demo/home` into its evidence folder, so two runs never share state and the server's audit log is kept with the proof.
- Journeys are keyed to the feature map in `features/`.
- The expected numbers come from `scripts/make_demo.py`.
- **Never edit the fixture, the expected numbers or a check to make a run pass.** A failing check is reported as failed.

## Evidence

Evidence goes to `evidence/<timestamp>-<journey>/`, which git ignores. It holds:
- one JSON file per tool call (tool, arguments, structured result);
- `home/audit/*.jsonl`, the server's own audit lines with versions used.

Proof standards:
- Exercise the real user path: an MCP client over stdio, not engine calls.
- Capture the request and the result.
- Verify side effects: an audit line is written, and nothing else is.
- No mocks on the MCP path. Connector tests use recorded transports because live CRMs are a production boundary. Say "live CRM not checked" when that matters.

## Cleanup

`cleanup` stops only servers started from this checkout's venv (`pgrep -f <this .venv>`), never by bare process name. It removes no evidence.

## Proof levels

1. Said so.
2. Pointed at `file:line`.
3. Walked the code.
4. `pytest` passes.
5. Driven over stdio by a real client (this skill).

A claim about what a client sees needs level 5.
