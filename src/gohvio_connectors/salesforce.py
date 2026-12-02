"""Salesforce, read-only, with the installing business's own access token.

Only GET requests (SOQL query and version discovery). Salesforce OAuth has no
read-only scope, so least privilege must be set at Salesforce: connect as an
integration user whose profile/permission set grants Read only on Account,
Contact and Opportunity. This connector additionally cannot send anything
but GET.

API version: discovered from GET /services/data/, falling back to 59.0, the same
approach as Gohvio's salesforce-analyze.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from .base import ConnectorError, MAX_RECORDS, ReadOnlyHttp, Table, build_table, domain_from_website

FALLBACK_API_VERSION = "59.0"
OBJECTS = {"account": "Account", "contact": "Contact", "deal": "Opportunity"}

# canonical column -> SOQL field (relationship fields flattened below)
FIELDS: Dict[str, Dict[str, str]] = {
    "Account": {"company_name": "Name", "domain": "Website", "industry": "Industry",
                "owner": "Owner.Email", "annual_revenue": "AnnualRevenue", "country": "BillingCountry"},
    "Contact": {"email": "Email", "first_name": "FirstName", "last_name": "LastName",
                "company_name": "Account.Name", "owner": "Owner.Email"},
    "Opportunity": {"deal_name": "Name", "amount": "Amount", "stage": "StageName",
                    "close_date": "CloseDate", "owner": "Owner.Email", "type": "Type"},
}


def _get_path(rec: Dict[str, Any], dotted: str) -> Any:
    cur: Any = rec
    for part in dotted.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


class Salesforce:
    system = "salesforce"

    def __init__(self, token: str, instance_url: str, transport: Optional[httpx.BaseTransport] = None):
        if not instance_url.startswith("https://"):
            raise ConnectorError("INVALID_CONFIG", "Salesforce instance_url must start with https://.",
                                 "Set it to your My Domain URL, e.g. https://yourco.my.salesforce.com.")
        self._base = instance_url.rstrip("/")
        self._http = ReadOnlyHttp(self._base, token, post_allow=(), transport=transport)
        self._version: Optional[str] = None

    def _api(self) -> str:
        if self._version is None:
            try:
                versions = self._http.get("/services/data/")
                self._version = str(versions[-1]["version"]) if versions else FALLBACK_API_VERSION
            except (ConnectorError, KeyError, IndexError, TypeError):
                self._version = FALLBACK_API_VERSION
        return f"/services/data/v{self._version}"

    def _query(self, soql: str) -> List[Dict[str, Any]]:
        data = self._http.get(f"{self._api()}/query", {"q": soql})
        out = list(data.get("records") or [])
        while not data.get("done", True) and data.get("nextRecordsUrl"):
            if len(out) > MAX_RECORDS:
                break
            data = self._http.get(data["nextRecordsUrl"])
            out.extend(data.get("records") or [])
        if len(out) > MAX_RECORDS:
            raise ConnectorError("TOO_MANY_ROWS",
                                 f"Salesforce returned more than {MAX_RECORDS:,} records; refusing a partial pull.",
                                 "Export a filtered report and use it as a file source.")
        return out

    def pull(self, obj: str) -> Table:
        if obj not in OBJECTS:
            raise ConnectorError("INVALID_INPUT", f"Unknown object '{obj}'.", "Use account, contact or deal.")
        sf_obj = OBJECTS[obj]
        fields = FIELDS[sf_obj]
        soql = (f"SELECT Id, LastModifiedDate, {', '.join(fields.values())} FROM {sf_obj} "
                f"ORDER BY Id LIMIT {MAX_RECORDS + 1}")
        rows, meta = [], []
        for rec in self._query(soql):
            row = {col: _get_path(rec, f) for col, f in fields.items()}
            if sf_obj == "Account":
                row["domain"] = domain_from_website(row.get("domain")) or None
            if isinstance(row.get("owner"), str):
                row["owner"] = row["owner"].lower()
            rows.append(row)
            meta.append({"source_id": rec.get("Id"), "last_modified": rec.get("LastModifiedDate"),
                         "url": f"{self._base}/{rec.get('Id')}"})
        return build_table("salesforce", obj, f"salesforce:{obj}", rows, meta,
                           datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def ping(self) -> bool:
        self._query("SELECT Id FROM Account LIMIT 1")
        return True

    def close(self) -> None:
        self._http.close()
