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
# The record's own ID column, by object, best first. An export often carries
# other objects' IDs too (an opportunity export has Account ID): those stay as
# ordinary fields, never as this record's lineage.
ID_COLUMNS: Dict[str, List[str]] = {
    "deal": ["opportunity_id", "deal_id", "record_id", "hs_object_id", "id"],
    "account": ["account_id", "company_id", "record_id", "hs_object_id", "id"],
    "contact": ["contact_id", "lead_id", "record_id", "hs_object_id", "id"],
}
# Signals that a file holds the object it was given as (at least one header).
OBJECT_SIGNALS: Dict[str, set] = {
    "account": {"company_name", "domain", "industry"},
    "deal": {"deal_name", "amount", "stage", "close_date"},
    "contact": {"email", "first_name", "last_name"},
}
ALIASES: Dict[str, str] = {
    # lineage (the record's own ID is chosen per object in canonicalise)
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


def canonicalise(df: pd.DataFrame, system: str, obj: str, name: str, notes: List[str],
                 system_is_file: bool = False) -> Table:
    if len(df) > MAX_RECORDS:
        raise ConnectorError("TOO_MANY_ROWS", f"{name} has more than {MAX_RECORDS:,} rows.",
                             "Split the file (for example by quarter).")
    if len(df) == 0:
        raise ConnectorError("NO_DATA", f"{name} has 0 records.", "Check the export or filter, then try again.")
    heads = {norm_header(c): c for c in df.columns}
    id_col = next((heads[h] for h in ID_COLUMNS.get(obj, []) if h in heads), None)
    other_ids = {h for o, hs in ID_COLUMNS.items() if o != obj for h in hs[:2]}
    if id_col is not None:
        # The record's own ID is lineage AND a match key: two exports from the same
        # system match on it; IDs from different systems never overlap, so the
        # matcher's overlap rule passes over it (discrepancies._comparable).
        df = df.assign(_own_id=df[id_col])
    renamed: Dict[str, str] = {"_own_id": "record_id"} if id_col is not None else {}
    for col in df.columns:
        if col == "_own_id":
            continue
        n = norm_header(col)
        # Another object's ID (an opportunity's Account ID) is context, never this record's key.
        canon = "source_id" if col == id_col else f"related_{n}" if n in other_ids else ALIASES.get(n, n)
        if not canon:
            continue
        if canon in renamed.values():
            kept = next(k for k, v in renamed.items() if v == canon)
            notes.append(f"Column '{col}' was not used: '{kept}' already provides {canon}.")
            continue
        renamed[col] = canon
    df = df[list(renamed)].rename(columns=renamed)
    if not (set(df.columns) & OBJECT_SIGNALS.get(obj, set())):
        notes.append(f"This file has none of the usual {obj} fields ({', '.join(sorted(OBJECT_SIGNALS[obj]))}). "
                     f"Check it really holds {obj} records.")
    df = df.apply(lambda s: s.map(lambda v: v[:MAX_CELL_CHARS] if isinstance(v, str) else v))
    if "domain" in df.columns:
        df["domain"] = df["domain"].map(lambda v: domain_from_website(v) or None if isinstance(v, str) else None)
    if "owner" in df.columns:
        df["owner"] = df["owner"].map(lambda v: v.strip().lower() if isinstance(v, str) else v)
    df = df.reset_index(drop=True)
    meta = pd.DataFrame({c: (df[c] if c in df.columns else None) for c in META_COLUMNS}, index=df.index)
    frame = df.drop(columns=[c for c in META_COLUMNS if c in df.columns])
    if system_is_file:
        frame.attrs["sheet_row_offset"] = 2  # header on row 1, so index 0 is spreadsheet row 2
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
    roots = [Path(r).expanduser().resolve() for r in allowed_roots]
    raw = Path(path_str).expanduser()
    if raw.is_absolute():
        p = raw.resolve()
    else:
        # A relative path means "inside an allowed folder", never the server's working folder.
        tails = [Path(*raw.parts[i:]) for i in range(len(raw.parts))]
        cands = [(r / t).resolve() for t in tails for r in roots] + [(r.parent / raw).resolve() for r in roots]
        p = next((c for c in cands if c.is_file() and _inside(c, roots)), cands[0] if cands else raw.resolve())
    if not _inside(p, roots):
        raise ConnectorError("PATH_NOT_ALLOWED", "That file is outside the folders this installation may read.",
                             "Allowed folders: " + "; ".join(str(r) for r in roots)
                             + ". Move the file there, or add its folder to files.allowed_paths in sources.yaml.")
    if p.suffix.lower() not in (".csv", ".xlsx"):
        raise ConnectorError("INVALID_INPUT", "Only .csv and .xlsx files are supported.", "Export as CSV or XLSX.")
    if not p.is_file():
        raise ConnectorError("NOT_FOUND", f"No file named {raw.name} in the allowed folders.",
                             "Allowed folders: " + "; ".join(str(r) for r in roots) + ". Check the file name.")
    if p.stat().st_size > MAX_FILE_BYTES:
        raise ConnectorError("TOO_MANY_ROWS", "File is larger than 50 MB.", "Split the file.")
    df = pd.read_csv(p, dtype=str, keep_default_na=False) if p.suffix.lower() == ".csv" \
        else pd.read_excel(p, dtype=str).fillna("")
    df = df.replace({"": None})
    system = detect_system(df, label)
    return canonicalise(df, system, obj, f"{system} ({p.name})", [], system_is_file=True)


def from_records(records: List[Dict[str, Any]], obj: str, label: str) -> Table:
    if not records:
        raise ConnectorError("NO_DATA", "No records were provided.", "Pass at least one record.")
    clean = []
    for r in records:
        if not isinstance(r, dict):
            raise ConnectorError("INVALID_INPUT", "Each record must be an object of field: value.",
                                     "Pass records as a list of objects, e.g. [{\"Domain\": \"acme.example\"}].")
        clean.append({str(k)[:120]: (v if v is None or isinstance(v, (str, int, float, bool)) else str(v))
                      for k, v in r.items()})
    df = pd.DataFrame(clean)
    system = detect_system(df, label)
    return canonicalise(df, system, obj, f"{system} (records)", [])
