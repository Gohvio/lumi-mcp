"""Files (CSV/XLSX exports from any system) and records handed in by the AI client.

Door 2 and door 3 of "connect any CRM or ERP": anything that can export a file,
or that the client can read through its own MCP server, becomes a canonical table
here without a dedicated connector.

Paths are confined to the installation's allowed folders. Headers from common
HubSpot and Salesforce exports are mapped to canonical names; anything else keeps
its own header (and is still compared when both sides share it).
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Sequence

import pandas as pd

from .base import ConnectorError, MAX_RECORDS, Table, domain_from_website

MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_CELL_CHARS = 2000

# normalised header -> canonical column
ALIASES: Dict[str, str] = {
    # lineage
    "record_id": "source_id", "hs_object_id": "source_id", "id": "source_id",
    "account_id": "source_id", "opportunity_id": "source_id", "contact_id": "source_id",
    "last_modified_date": "last_modified", "last_modified": "last_modified",
    "hs_lastmodifieddate": "last_modified", "lastmodifieddate": "last_modified",
    # accounts
    "company_name": "company_name", "name": "company_name", "account_name": "company_name",
    "company_domain_name": "domain", "domain": "domain", "website": "domain",
    "industry": "industry", "company_owner": "owner", "account_owner": "owner",
    "account_owner_email": "owner", "owner_email": "owner", "owner": "owner",
    "annual_revenue": "annual_revenue", "billing_country": "country", "country": "country",
    "country_region": "country", "lifecycle_stage": "lifecycle_stage",
    # deals
    "deal_name": "deal_name", "opportunity_name": "deal_name", "amount": "amount",
    "deal_stage": "stage", "stage": "stage", "close_date": "close_date",
    "deal_owner": "owner", "opportunity_owner": "owner", "type": "type",
    "currency": "currency", "opportunity_currency": "currency",
    # contacts
    "email": "email", "email_address": "email", "first_name": "first_name",
    "last_name": "last_name", "contact_owner": "owner",
}
META_COLUMNS = ("source_id", "last_modified", "url")


def norm_header(h: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(h).strip().lower()).strip("_")


def canonicalise(df: pd.DataFrame, system: str, obj: str, name: str, notes: List[str]) -> Table:
    if len(df) > MAX_RECORDS:
        raise ConnectorError("TOO_MANY_ROWS", f"{name} has more than {MAX_RECORDS:,} rows.",
                             "Split the file (for example by quarter).")
    renamed: Dict[str, str] = {}
    for col in df.columns:
        canon = ALIASES.get(norm_header(col), norm_header(col))
        if canon and canon not in renamed.values():
            renamed[col] = canon
    df = df[list(renamed)].rename(columns=renamed)
    df = df.apply(lambda s: s.map(lambda v: v[:MAX_CELL_CHARS] if isinstance(v, str) else v))
    if "domain" in df.columns:
        df["domain"] = df["domain"].map(lambda v: domain_from_website(v) or None if isinstance(v, str) else None)
    if "owner" in df.columns:
        df["owner"] = df["owner"].map(lambda v: v.strip().lower() if isinstance(v, str) else v)
    df = df.reset_index(drop=True)
    meta = pd.DataFrame({c: (df[c] if c in df.columns else None) for c in META_COLUMNS}, index=df.index)
    frame = df.drop(columns=[c for c in META_COLUMNS if c in df.columns])
    return Table(system=system, object=obj, name=name, frame=frame, meta=meta,
                 pulled_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), notes=notes)


KNOWN_SYSTEMS = ("hubspot", "salesforce")


def detect_system(df: pd.DataFrame, label: str = "") -> str:
    """Which system an export came from: the caller's label first, else its headers.
    Salesforce detection is Gohvio's own (salesforce_mapping.looks_like_salesforce)."""
    lab = re.sub(r"[^a-z0-9_-]", "", (label or "").lower())[:40]
    if lab:
        return lab
    from gohvio_core.guardrails import salesforce_mapping as sfm
    try:
        if sfm.looks_like_salesforce(df):
            return "salesforce"
    except Exception:
        pass
    heads = {norm_header(c) for c in df.columns}
    if heads & {"account_id", "opportunity_id", "opportunity_name", "account_owner_email", "stagename",
                "billing_country", "opportunity_owner"}:
        return "salesforce"
    if heads & {"record_id", "hs_object_id", "company_domain_name", "deal_stage", "hubspot_owner_id"}:
        return "hubspot"
    return "file"


def _inside(path: Path, roots: Sequence[Path]) -> bool:
    return any(path == r or r in path.parents for r in roots)


def read_file(path_str: str, obj: str, allowed_roots: Sequence[Path], label: str = "") -> Table:
    p = Path(path_str).expanduser().resolve()
    roots = [Path(r).expanduser().resolve() for r in allowed_roots]
    if not _inside(p, roots):
        raise ConnectorError("PATH_NOT_ALLOWED", "That file is outside the folders this installation may read.",
                             "Move it into an allowed folder, or add the folder to files.allowed_paths in sources.yaml.")
    if p.suffix.lower() not in (".csv", ".xlsx"):
        raise ConnectorError("INVALID_INPUT", "Only .csv and .xlsx files are supported.", "Export as CSV or XLSX.")
    if not p.is_file():
        raise ConnectorError("NOT_FOUND", f"No file named {p.name} in that folder.", "Check the path.")
    if p.stat().st_size > MAX_FILE_BYTES:
        raise ConnectorError("TOO_MANY_ROWS", "File is larger than 50 MB.", "Split the file.")
    df = pd.read_csv(p, dtype=str, keep_default_na=False) if p.suffix.lower() == ".csv" \
        else pd.read_excel(p, dtype=str).fillna("")
    df = df.replace({"": None})
    system = detect_system(df, label)
    return canonicalise(df, system, obj, f"{system}:{obj} ({p.name})", [])


def from_records(records: List[Dict[str, Any]], obj: str, label: str) -> Table:
    if not records:
        raise ConnectorError("NO_DATA", "No records were provided.", "Pass at least one record.")
    clean = []
    for r in records:
        if not isinstance(r, dict):
            raise ConnectorError("INVALID_INPUT", "Each record must be an object of field: value.", "")
        clean.append({str(k)[:120]: (v if v is None or isinstance(v, (str, int, float, bool)) else str(v))
                      for k, v in r.items()})
    df = pd.DataFrame(clean)
    system = detect_system(df, label)
    return canonicalise(df, system, obj, f"{system}:{obj} (records)", [])
