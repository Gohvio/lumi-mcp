"""Credentials: read from an environment variable or the OS keychain, never from files.

The installation's sources.yaml names WHERE a credential lives (an env var name,
or "keyring"), never the credential itself. Values are returned to the connector
and nowhere else: not logged, not audited, not returned by any tool.
"""
from __future__ import annotations

import os
from typing import Dict, Optional

KEYRING_SERVICE = "gohvio-lumi-mcp"


def _keyring_get(instance: str, account: str) -> Optional[str]:
    try:
        import keyring  # optional backend; absent or locked keychain -> None
        return keyring.get_password(f"{KEYRING_SERVICE}:{instance}", account)
    except Exception:
        return None


def resolve(spec: Optional[Dict[str, str]], instance: str, account: str) -> Optional[str]:
    """spec: {"env": "VAR_NAME"} or {"keyring": "<account>"}; None if not found."""
    if not spec:
        return None
    if "env" in spec:
        v = os.environ.get(spec["env"], "").strip()
        return v or None
    if "keyring" in spec:
        return _keyring_get(instance, spec.get("keyring") or account)
    return None


def describe(spec: Optional[Dict[str, str]]) -> str:
    """Where the credential is expected, safe to show (never the value)."""
    if not spec:
        return "not configured"
    if "env" in spec:
        return f"environment variable {spec['env']}"
    if "keyring" in spec:
        return "OS keychain"
    return "unsupported location"
