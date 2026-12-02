"""HubSpot, read-only, with the installing business's own private-app token.

Field choices follow Gohvio's hubspot-records defaults
(supabase/functions/_shared/hubspot-records.ts). Only GET requests: this
connector needs no POST at all, so its POST allowlist is empty.

Least privilege at HubSpot: create a private app with only
crm.objects.{companies,contacts,deals}.read and crm.objects.owners.read.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from .base import ConnectorError, MAX_RECORDS, ReadOnlyHttp, Table, build_table

BASE = "https://api.hubapi.com"
OBJECTS = {"account": "companies", "contact": "contacts", "deal": "deals"}
OBJECT_TYPE_IDS = {"companies": "0-2", "contacts": "0-1", "deals": "0-3"}

# canonical column -> HubSpot property
PROPS: Dict[str, Dict[str, str]] = {
    "companies": {"company_name": "name", "domain": "domain", "industry": "industry",
                  "lifecycle_stage": "lifecyclestage", "owner": "hubspot_owner_id",
                  "annual_revenue": "annualrevenue", "country": "country"},
    "contacts": {"email": "email", "first_name": "firstname", "last_name": "lastname",
                 "company_name": "company", "lifecycle_stage": "lifecyclestage", "owner": "hubspot_owner_id"},
    "deals": {"deal_name": "dealname", "amount": "amount", "currency": "deal_currency_code",
              "stage": "dealstage", "close_date": "closedate", "owner": "hubspot_owner_id",
              "pipeline": "pipeline"},
}


class HubSpot:
    system = "hubspot"

    def __init__(self, token: str, transport: Optional[httpx.BaseTransport] = None):
        self._http = ReadOnlyHttp(BASE, token, post_allow=(), transport=transport)

    def _paged(self, path: str, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        out: List[Dict[str, Any]] = []
        after: Optional[str] = None
        while True:
            p = dict(params, limit=100)
            if after:
                p["after"] = after
            data = self._http.get(path, p)
            out.extend(data.get("results") or [])
            if len(out) > MAX_RECORDS:
                raise ConnectorError("TOO_MANY_ROWS",
                                     f"HubSpot {path} has more than {MAX_RECORDS:,} records; refusing a partial pull.",
                                     "Export a filtered file and use it as a file source.")
            after = ((data.get("paging") or {}).get("next") or {}).get("after")
            if not after:
                return out

    def _owner_emails(self) -> Dict[str, str]:
        try:
            return {str(o["id"]): (o.get("email") or "").lower()
                    for o in self._paged("/crm/v3/owners", {}) if o.get("id")}
        except ConnectorError as e:
            if e.code == "PERMISSION_DENIED":
                return {}  # owner scope not granted: owners stay as IDs, noted below
            raise

    def _stage_labels(self) -> Dict[str, str]:
        data = self._http.get("/crm/v3/pipelines/deals")
        return {str(s["id"]): s.get("label") or str(s["id"])
                for p in data.get("results") or [] for s in p.get("stages") or []}

    def _portal_id(self) -> Optional[str]:
        try:
            return str(self._http.get("/account-info/v3/details").get("portalId") or "") or None
        except ConnectorError:
            return None

    def pull(self, obj: str) -> Table:
        if obj not in OBJECTS:
            raise ConnectorError("INVALID_INPUT", f"Unknown object '{obj}'.", "Use account, contact or deal.")
        hs_obj = OBJECTS[obj]
        props = PROPS[hs_obj]
        records = self._paged(f"/crm/v3/objects/{hs_obj}", {"properties": ",".join(props.values())})
        owners = self._owner_emails()
        stages = self._stage_labels() if hs_obj == "deals" else {}
        portal = self._portal_id()
        rows, meta = [], []
        for r in records:
            p = r.get("properties") or {}
            row = {col: p.get(prop) for col, prop in props.items()}
            if row.get("owner") and owners:
                row["owner"] = owners.get(str(row["owner"]), row["owner"])
            if hs_obj == "deals" and row.get("stage"):
                row["stage"] = stages.get(str(row["stage"]), row["stage"])
            if row.get("close_date"):
                row["close_date"] = str(row["close_date"])[:10]
            rows.append(row)
            rid = str(r.get("id"))
            meta.append({"source_id": rid, "last_modified": r.get("updatedAt"),
                         "url": (f"https://app.hubspot.com/contacts/{portal}/record/{OBJECT_TYPE_IDS[hs_obj]}/{rid}"
                                 if portal else None)})
        t = build_table("hubspot", obj, f"hubspot:{obj}", rows, meta,
                        datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if not owners:
            t.notes.append("Owner names unavailable (owners scope not granted); owners shown as HubSpot IDs.")
        return t

    def ping(self) -> bool:
        self._http.get("/crm/v3/objects/companies", {"limit": 1})
        return True

    def close(self) -> None:
        self._http.close()
