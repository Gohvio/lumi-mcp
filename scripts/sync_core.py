#!/usr/bin/env python3
"""Mirror Gohvio's deterministic engine into src/gohvio_core/.

Gohvio's private application stays the single source of truth for this code.
This script copies an explicit list of files from a checkout of it at one
commit, rewrites the top-level imports so the files live under one package
(`gohvio_core.`), and records both hashes in CORE_SOURCE.lock.
`tests/test_core_mirror.py` fails if a mirrored file is edited by hand.

Usage:
    python scripts/sync_core.py --source /path/to/gohvio-checkout/backend --commit <sha>

Nothing in here is customer data. The list is explicit on purpose: copying whole
folders could pull in modules that call paid services (for example a Jev/TypeSafe
classifier), which the open-source build must never contain.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEST = ROOT / "src" / "gohvio_core"
LOCK = ROOT / "CORE_SOURCE.lock"

# Explicit, reviewed list. Adding a file here is a code-review decision.
FILES = [
    "guardrails/__init__.py",
    "guardrails/rules_engine.py",
    "guardrails/safe_regex.py",
    "guardrails/risk_score.py",
    "guardrails/currency.py",
    "guardrails/cross_file.py",
    "guardrails/catalog_evaluator.py",
    "guardrails/salesforce_mapping.py",
    "guardrails/list_diagnostics.py",
    "guardrails/ownership.py",
    "guardrails/department_playbooks.py",
    "guardrails/catalog-v1.yaml",
    "guardrails/catalog-salesforce-v1.yaml",
    "guardrails/catalog-companies-v1.yaml",
    "dictionary/__init__.py",
    "dictionary/core.py",
    "dictionary/glossary.py",
    "knowledge/__init__.py",
    "knowledge/ops_knowledge.yaml",
]

PACKAGES = ("guardrails", "dictionary", "knowledge")
_IMPORT = re.compile(r"^(\s*)(from|import)\s+(" + "|".join(PACKAGES) + r")\b", re.M)


def transform(text: str) -> str:
    """The only change made to a mirrored Python file: its package prefix."""
    return _IMPORT.sub(lambda m: f"{m.group(1)}{m.group(2)} gohvio_core.{m.group(3)}", text)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--source", required=True, type=Path, help="the private repo's backend/ folder")
    ap.add_argument("--commit", required=True, help="commit the source checkout is at")
    args = ap.parse_args()

    missing = [f for f in FILES if not (args.source / f).is_file()]
    if missing:
        print("missing in source: " + ", ".join(missing), file=sys.stderr)
        return 1

    if DEST.exists():
        shutil.rmtree(DEST)
    entries = []
    for rel in FILES:
        raw = (args.source / rel).read_bytes()
        out = transform(raw.decode("utf-8")).encode("utf-8") if rel.endswith(".py") else raw
        target = DEST / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(out)
        entries.append({"path": rel, "source_sha256": sha256(raw), "mirror_sha256": sha256(out)})
    (DEST / "__init__.py").write_text(
        '"""Mirror of Gohvio\'s deterministic engine. Do not edit: run scripts/sync_core.py."""\n'
    )
    (DEST / "SOURCE_COMMIT").write_text(args.commit + "\n")
    LOCK.write_text(json.dumps({"source_repo": "Gohvio/-mvp (private)", "source_commit": args.commit,
                                "transform": "package prefix gohvio_core. on guardrails|dictionary|knowledge imports",
                                "files": entries}, indent=2) + "\n")
    print(f"mirrored {len(entries)} files from {args.commit[:12]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
