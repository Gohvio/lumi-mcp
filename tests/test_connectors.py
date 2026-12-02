"""HubSpot and Salesforce connectors against recorded transports: what they send
(GET only), what they map, and that tokens never leak into errors."""
import json

import httpx
import pytest

from gohvio_connectors.base import ConnectorError, ReadOnlyHttp, WriteBlocked
from gohvio_connectors.hubspot import HubSpot
from gohvio_connectors.salesforce import Salesforce

TOKEN = "pat-na1-TEST-ONLY-not-a-real-token"


class Recorder:
    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.seen.append((request.method, request.url.path, dict(request.url.params)))
        for prefix, body in self.routes:
            if request.url.path.startswith(prefix):
                return httpx.Response(200, json=body(request) if callable(body) else body)
        return httpx.Response(404, json={"message": f"echo {TOKEN}"})


def hubspot_routes():
    def companies(req):
        if req.url.params.get("after") == "2":
            return {"results": [{"id": "3", "updatedAt": "2026-11-01T00:00:00Z",
                                 "properties": {"name": "C3", "domain": "c3.example", "hubspot_owner_id": "77"}}]}
        return {"results": [{"id": "1", "updatedAt": "2026-11-01T00:00:00Z",
                             "properties": {"name": "C1", "domain": "c1.example", "hubspot_owner_id": "77"}},
                            {"id": "2", "updatedAt": "2026-11-01T00:00:00Z",
                             "properties": {"name": "C2", "domain": "c2.example", "hubspot_owner_id": None}}],
                "paging": {"next": {"after": "2"}}}
    return [("/crm/v3/objects/companies", companies),
            ("/crm/v3/owners", {"results": [{"id": "77", "email": "Ana@Seller.example"}]}),
            ("/account-info/v3/details", {"portalId": 123})]


def test_hubspot_pull_pages_maps_owners_and_only_gets():
    rec = Recorder(hubspot_routes())
    t = HubSpot(TOKEN, transport=httpx.MockTransport(rec)).pull("account")
    assert list(t.frame["company_name"]) == ["C1", "C2", "C3"]
    assert t.frame.loc[0, "owner"] == "ana@seller.example"
    assert t.meta.loc[0, "url"] == "https://app.hubspot.com/contacts/123/record/0-2/1"
    assert {m for m, _, _ in rec.seen} == {"GET"}


def test_salesforce_discovers_version_follows_pages_and_normalises_domain():
    def query(req):
        if "next" in req.url.path:
            return {"done": True, "records": [{"Id": "001B", "Name": "B", "Website": "b.example",
                                               "Owner": {"Email": "X@Y.example"}}]}
        return {"done": False, "nextRecordsUrl": "/services/data/v62.0/query/next-1",
                "records": [{"Id": "001A", "Name": "A", "Website": "https://www.a.example/about",
                             "Owner": {"Email": "Ana@Seller.example"}, "LastModifiedDate": "2026-11-01T00:00:00.000+0000"}]}
    rec = Recorder([("/services/data/v62.0/query", query), ("/services/data/", [{"version": "61.0"}, {"version": "62.0"}])])
    t = Salesforce(TOKEN, "https://demo.my.salesforce.com", transport=httpx.MockTransport(rec)).pull("account")
    assert list(t.frame["domain"]) == ["a.example", "b.example"]
    assert t.frame.loc[0, "owner"] == "ana@seller.example"
    assert t.meta.loc[0, "url"] == "https://demo.my.salesforce.com/001A"
    assert {m for m, _, _ in rec.seen} == {"GET"}
    soql = rec.seen[1][2]["q"]
    assert soql.startswith("SELECT Id, LastModifiedDate, Name, Website") and "FROM Account" in soql


def test_salesforce_falls_back_to_59():
    rec = Recorder([("/services/data/v59.0/query", {"done": True, "records": []})])
    Salesforce(TOKEN, "https://demo.my.salesforce.com", transport=httpx.MockTransport(rec)).pull("deal")
    assert any(p.startswith("/services/data/v59.0/query") for _, p, _ in rec.seen)


def test_read_only_client_refuses_writes_before_any_network():
    rec = Recorder([])
    http = ReadOnlyHttp("https://api.hubapi.com", TOKEN, transport=httpx.MockTransport(rec))
    with pytest.raises(WriteBlocked):
        http.post_read("/crm/v3/objects/companies", {"properties": {}})
    with pytest.raises(WriteBlocked):
        http._send("PATCH", "/crm/v3/objects/companies/1")
    with pytest.raises(WriteBlocked):
        http._send("DELETE", "/crm/v3/objects/companies/1")
    assert rec.seen == []


def test_errors_never_contain_the_token():
    rec = Recorder([])
    with pytest.raises(ConnectorError) as e:
        HubSpot(TOKEN, transport=httpx.MockTransport(rec)).pull("account")
    assert TOKEN not in str(e.value) and TOKEN not in e.value.next_step


def test_refuses_partial_pulls_over_the_cap(monkeypatch):
    import gohvio_connectors.hubspot as hs
    monkeypatch.setattr(hs, "MAX_RECORDS", 2)
    with pytest.raises(ConnectorError) as e:
        HubSpot(TOKEN, transport=httpx.MockTransport(Recorder(hubspot_routes()))).pull("account")
    assert e.value.code == "TOO_MANY_ROWS"
