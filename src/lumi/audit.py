"""Append-only audit of every tool call. Records what was asked (as a hash), what
came back (status and counts) and which versions of the shared playbooks and the
business rules were used, so a conclusion can be reproduced later. Never records
credentials, tokens or record values."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict


def _redact_input(args: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in args.items():
        if isinstance(v, dict):
            out[k] = _redact_input(v)
        elif isinstance(v, list) and k == "records":
            body = json.dumps(v, sort_keys=True, default=str).encode()
            out[k] = {"count": len(v), "sha256": hashlib.sha256(body).hexdigest()}
        elif isinstance(v, list):
            out[k] = [_redact_input(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    return out


def write(home: Path, tool: str, args: Dict[str, Any], result: Dict[str, Any], duration_ms: int) -> str:
    now = datetime.now(timezone.utc)
    safe_args = _redact_input(args)
    input_hash = hashlib.sha256(json.dumps(safe_args, sort_keys=True, default=str).encode()).hexdigest()
    audit_id = "a_" + hashlib.sha256(f"{now.isoformat()}|{tool}|{input_hash}".encode()).hexdigest()[:14]
    entry = {
        "ts": now.isoformat(timespec="milliseconds"), "audit_id": audit_id, "tool": tool,
        "input_sha256": input_hash, "input_shape": {k: (type(v).__name__) for k, v in safe_args.items()},
        "status": result.get("status"), "findings": len(result.get("findings") or []),
        "sources": [s.get("name") for s in result.get("sources") or []],
        "definitions": [(d.get("term"), d.get("version"), d.get("layer")) for d in result.get("definitions_applied") or []],
        "versions": result.get("versions"), "error": (result.get("error") or {}).get("code"),
        "duration_ms": duration_ms,
    }
    d = home / "audit"
    if not d.exists():
        d.mkdir(mode=0o700, parents=True)
        os.chmod(d, 0o700)
    # Fails closed: if the audit line cannot be written, the tool call fails too.
    path = d / f"audit-{now:%Y-%m}.jsonl"
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as f:
        f.write(json.dumps(entry, default=str) + "\n")
    return audit_id
