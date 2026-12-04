#!/usr/bin/env bash
# verify-lumi-mcp: launch | doctor | drive <journey> | inspector | cleanup
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/../../.." && pwd)"
SKILL="$ROOT/.claude/skills/verify-lumi-mcp"
PY="$ROOT/.venv/bin/python"
EVID="$ROOT/evidence"
STAMP="$(date +%Y%m%d-%H%M%S)"

case "${1:-}" in
  launch)
    # A stdio server has no long-lived process: launch = build once. Each drive
    # starts its own server process and stops it when the client disconnects.
    if [ ! -x "$PY" ]; then
      PYBIN="$(command -v python3.14 || command -v python3.13 || command -v python3.12 || command -v python3.11 || command -v python3.10 || true)"
      [ -n "$PYBIN" ] || { echo "FAIL launch: need Python >= 3.10"; exit 1; }
      "$PYBIN" -m venv "$ROOT/.venv"
    fi
    "$PY" -m pip install -q -e "$ROOT[dev]"
    "$PY" "$ROOT/scripts/make_demo.py"
    echo "READY: $("$ROOT/.venv/bin/gohvio-lumi-mcp" --help | head -1)"
    ;;
  doctor)
    "$PY" - "$ROOT" <<'EOF'
import sys, anyio
from pathlib import Path
root = Path(sys.argv[1])
from lumi.engine import VERSION
from gohvio_mcp.server import build
srv = build(root / "demo" / "home")
tools = anyio.run(srv.list_tools)
core = (root / "src/gohvio_core/SOURCE_COMMIT").read_text().strip()[:12]
ok = len(tools) == 8 and all(t.annotations.read_only_hint for t in tools)
print(f"{'OK' if ok else 'NOT OK'} lumi-mcp {VERSION}, core {core}, {len(tools)} tools, all read-only: {ok}")
sys.exit(0 if ok else 1)
EOF
    ;;
  drive)
    J="${2:-all}"; OUT="$EVID/$STAMP-$J"
    "$PY" "$SKILL/drive.py" "$J" "$OUT"
    ;;
  inspector)
    "$ROOT/scripts/check_inspector.sh" "$EVID/$STAMP-inspector"
    ;;
  cleanup)
    # Nothing long-lived to stop: each drive's server exits with its client. Only stray
    # servers started from THIS checkout's venv are stopped. Evidence is never removed.
    pids="$(pgrep -f "$ROOT/.venv/bin/gohvio-lumi-mcp" || true)"
    [ -n "$pids" ] && kill $pids && echo "stopped: $pids" || echo "nothing running"
    echo "evidence kept in $EVID"
    ;;
  *) echo "usage: verify.sh launch | doctor | drive <discrepancies|reconcile|propose|workflow|safety|all> | inspector | cleanup"; exit 2;;
esac
