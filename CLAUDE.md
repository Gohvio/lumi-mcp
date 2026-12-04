# Gohvio Lumi MCP: how changes are made

This repo follows the same process as Gohvio's other repos (Emily, 3 Dec 2026).

1. **Branch and PR for every change.** Branch off `main` (never stacked). Nothing is pushed to `main` directly.
2. **Prove it before the PR (pstack).** Run `.claude/skills/verify-lumi-mcp/verify.sh launch`, then `doctor`, `drive all`, `inspector` and `cleanup`. Cite the EVIDENCE folder in the PR. Run `.venv/bin/python -m pytest -q` as well. A failing journey is a finding: never edit a fixture, expected number or check to make it pass.
3. **Agent round before `gh pr create`.** Hulk, Dr Strange and Prof Xavier review. Dr Strange drives a fresh clone of the head with verify-lumi-mcp and ends with the `DR-STRANGE-VERDICT` line. Hulk passes any change to `.github/`, `.claude/` or `scripts/`.
4. **CI must be green.** The `checks` workflow runs the secret scan, the tests, verify-lumi-mcp `drive all` and the second MCP client.
5. **Nick merges** through the merge gate: green checks, a formal reviewer approval and the dr-strange status on the exact head. Hand every PR to Nick when you open it.
6. **Three failed rounds on the same finding means stop**, and Nick takes it to Emily as one question.

## Rules for this codebase

- `src/gohvio_core/` is a byte-for-byte mirror of Gohvio's private engine. Never edit it here: change the private repo first, then run `scripts/sync_core.py`.
- No Jev, TypeSafe, model API calls or paid Gohvio keys anywhere in `src/` (D-20261201-01; enforced by tests).
- Read and propose only: no tool may write to, delete from or send to a source system.
- Every number comes from code over source records. Missing data is reported, never filled in.
- No customer data in the repo: the demo data is synthetic (`scripts/make_demo.py`).
