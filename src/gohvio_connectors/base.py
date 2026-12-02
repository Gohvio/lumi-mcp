"""The connector interface and the read-only HTTP client every CRM connector uses.

A connector turns one object in one system into a canonical table:
  - `frame`: the comparable columns (company_name, domain, email, amount, ...)
  - `meta`:  per-row lineage (source_id, url, last_modified), same index

Read-only is enforced twice:
  1. Here: ReadOnlyHttp can only send GET, plus POST to an explicit allowlist of
     read endpoints (HubSpot search). Anything else raises before any network.
  2. At the CRM: install with a read-only credential (see SECURITY.md). Code
     alone is never the only control.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Pattern

import httpx
import pandas as pd

CANONICAL_OBJECTS = ("account", "contact", "deal")
# Same cap and the same rule as Gohvio's hubspot-records: past it the pull is
# refused, never cut short, because a partial table makes a record that IS in
# the system read as "missing".
MAX_RECORDS = 10_000
HTTP_TIMEOUT_S = 30.0


class ConnectorError(Exception):
    """A failure the user can act on. `code` is one of the Result error codes."""

    def __init__(self, code: str, message: str, next_step: str = ""):
        super().__init__(message)
        self.code, self.message, self.next_step = code, message, next_step


class WriteBlocked(ConnectorError):
    def __init__(self, method: str, path: str):
        super().__init__("WRITE_BLOCKED", f"Refused {method} {path}: this server is read-only.",
                         "Nothing was sent. Gohvio Lumi MCP v0.1 never writes to source systems.")


@dataclass
class Table:
    system: str
    object: str
    name: str
    frame: pd.DataFrame
    meta: pd.DataFrame
    pulled_at: str
    notes: List[str] = field(default_factory=list)


def domain_from_website(v: Any) -> str:
    """Port of Gohvio's domainFromWebsite (supabase/functions/_shared/crm-links.ts)."""
    if not isinstance(v, str):
        return ""
    d = v.strip().lower()
    d = re.sub(r"^[a-z][a-z0-9+.-]*://", "", d)
    d = re.sub(r"^www\.", "", d)
    d = re.split(r"[/?#]", d)[0].split(":")[0].strip()
    return d if re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", d) else ""


class ReadOnlyHttp:
    """httpx wrapper that cannot write. Tokens live only in the Authorization header
    and are never logged, echoed in errors or returned."""

    def __init__(self, base_url: str, token: str, post_allow: Iterable[str] = (),
                 transport: Optional[httpx.BaseTransport] = None):
        self._post_allow: List[Pattern[str]] = [re.compile(p) for p in post_allow]
        self._client = httpx.Client(base_url=base_url, timeout=HTTP_TIMEOUT_S, transport=transport,
                                    headers={"Authorization": f"Bearer {token}",
                                             "Accept": "application/json",
                                             "User-Agent": "gohvio-lumi-mcp/0.1"})

    def get(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return self._send("GET", path, params=params)

    def post_read(self, path: str, body: Dict[str, Any]) -> Any:
        if not any(p.fullmatch(path) for p in self._post_allow):
            raise WriteBlocked("POST", path)
        return self._send("POST", path, json=body)

    def _send(self, method: str, path: str, **kw: Any) -> Any:
        if method not in ("GET", "POST"):
            raise WriteBlocked(method, path)
        # A paging URL returned by the API must stay on the configured host, or the
        # token in the Authorization header would be sent somewhere else.
        target = httpx.URL(path)
        base = self._client.base_url
        if target.is_absolute_url and (target.host != base.host or target.scheme != base.scheme):
            raise ConnectorError("SOURCE_ERROR", "The source returned a link to a different host; it was not followed.",
                                 "Report this: a paging link should never leave the source's own domain.")
        try:
            r = self._client.request(method, path, **kw)
        except httpx.TimeoutException:
            raise ConnectorError("SOURCE_TIMEOUT", f"The source did not answer within {HTTP_TIMEOUT_S:.0f}s.",
                                 "Try again, or narrow the request.") from None
        except httpx.HTTPError as e:
            raise ConnectorError("SOURCE_UNREACHABLE", f"Could not reach the source ({type(e).__name__}).",
                                 "Check your network connection.") from None
        if r.status_code in (401, 403):
            raise ConnectorError("PERMISSION_DENIED",
                                 f"The source refused the credential (HTTP {r.status_code}).",
                                 "Check the token is valid and has read access to this object.")
        if r.status_code == 429:
            raise ConnectorError("RATE_LIMITED", "The source is rate-limiting requests.", "Wait a minute and retry.")
        if r.status_code >= 400:
            # Status only: response bodies can echo request details.
            raise ConnectorError("SOURCE_ERROR", f"The source answered HTTP {r.status_code}.",
                                 "Check the object and field names exist in this account.")
        return r.json()

    def close(self) -> None:
        self._client.close()


def build_table(system: str, obj: str, name: str, rows: List[Dict[str, Any]],
                meta_rows: List[Dict[str, Any]], pulled_at: str) -> Table:
    if len(rows) > MAX_RECORDS:
        raise ConnectorError("TOO_MANY_ROWS",
                             f"{system} {obj} has more than {MAX_RECORDS:,} records; refusing a partial pull.",
                             "Narrow the request, or export a filtered file and use it as a file source.")
    frame = pd.DataFrame(rows)
    meta = pd.DataFrame(meta_rows, index=frame.index)
    return Table(system=system, object=obj, name=name, frame=frame, meta=meta, pulled_at=pulled_at)
