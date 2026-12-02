#!/usr/bin/env bash
# Client 2: drive the server with the MCP Inspector CLI (TypeScript SDK), a different
# implementation from the Python SDK used in tests/test_mcp_stdio.py.
# Usage: scripts/check_inspector.sh [evidence_dir]
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
OUT="${1:-$ROOT/evidence/inspector}"
mkdir -p "$OUT"
INSPECTOR="@modelcontextprotocol/inspector@2.17.0"   # pinned; bump deliberately
SERVER="$ROOT/.venv/bin/gohvio-lumi-mcp"
HOME_DIR="$ROOT/demo/home"
DATA="$ROOT/demo/data"
run() { npx -y "$INSPECTOR" --cli "$SERVER" --home "$HOME_DIR" "$@" 2>>"$OUT/stderr.log"; }

run --method tools/list > "$OUT/tools.json"
run --method resources/list > "$OUT/resources.json"
run --method prompts/list > "$OUT/prompts.json"
run --method tools/call --tool-name identify_discrepancies \
  --tool-arg "source_a={\"system\":\"file\",\"object\":\"account\",\"path\":\"$DATA/hubspot_companies.csv\"}" \
  --tool-arg "source_b={\"system\":\"file\",\"object\":\"account\",\"path\":\"$DATA/salesforce_accounts.csv\"}" \
  > "$OUT/identify.json"
run --method tools/call --tool-name reconcile_metrics --tool-arg term=ARR \
  --tool-arg "sources=[{\"system\":\"file\",\"object\":\"deal\",\"path\":\"$DATA/hubspot_deals.csv\"},{\"system\":\"file\",\"object\":\"deal\",\"path\":\"$DATA/salesforce_opportunities.csv\"}]" \
  > "$OUT/reconcile.json"

"$ROOT/.venv/bin/python" - "$OUT" <<'EOF'
import json, sys
from pathlib import Path
out = Path(sys.argv[1])
tools = json.loads((out / "tools.json").read_text())["tools"]
assert len(tools) == 8 and all(t["annotations"]["readOnlyHint"] for t in tools), "tools"
assert len(json.loads((out / "prompts.json").read_text())["prompts"]) == 8, "prompts"
ident = json.loads((out / "identify.json").read_text())["structuredContent"]
assert ident["status"] == "ok" and ident["certainty"]["matched_records"] == 40, ident["summary"]
rec = json.loads((out / "reconcile.json").read_text())["structuredContent"]
assert rec["data"]["gap"] == -23000.0, rec["summary"]
print("PASS inspector:", ident["summary"])
print("PASS inspector:", rec["summary"])
EOF
