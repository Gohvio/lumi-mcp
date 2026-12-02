"""One installation = one business. Its home folder holds everything that is theirs:

<home>/instance.yaml          who this installation belongs to
<home>/sources.yaml           which systems are connected and WHERE credentials live
<home>/business/              layer 2: definitions.yaml, guardrails.yaml, playbooks/
<home>/audit/                 append-only audit log (no secrets, no record values)

Nothing is shared between installations: no global files, no shared database,
no shared credential store. The home is created owner-only (0700).
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Literal, Optional, Tuple

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from gohvio_connectors import credentials
from gohvio_connectors.base import ConnectorError, Table
from gohvio_connectors.files import from_records, read_file
from gohvio_connectors.hubspot import HubSpot
from gohvio_connectors.salesforce import Salesforce

from .contracts import SourceRef

CACHE_TTL_S = 600


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CredentialRef(_Strict):
    """Where a credential lives. There is deliberately no field for the value."""
    env: Optional[str] = None
    keyring: Optional[str] = None

    @field_validator("env")
    @classmethod
    def _env_name(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and not re.fullmatch(r"[A-Z][A-Z0-9_]{2,63}", v):
            raise ValueError("must be an environment variable NAME (e.g. GOHVIO_HUBSPOT_TOKEN), not a token")
        return v


class HubSpotCfg(_Strict):
    enabled: bool = False
    credential: Optional[CredentialRef] = None


class SalesforceCfg(_Strict):
    enabled: bool = False
    instance_url: Optional[str] = Field(None, pattern=r"^https://[A-Za-z0-9.-]+$")
    credential: Optional[CredentialRef] = None


class FilesCfg(_Strict):
    allowed_paths: List[str] = Field(default_factory=lambda: ["data"])


class SourcesCfg(_Strict):
    hubspot: HubSpotCfg = HubSpotCfg()
    salesforce: SalesforceCfg = SalesforceCfg()
    files: FilesCfg = FilesCfg()


class InstanceCfg(_Strict):
    instance_id: str = Field(..., pattern=r"^[a-z0-9][a-z0-9-]{1,62}$")
    business_name: str = Field("", max_length=120)


class InstanceError(Exception):
    def __init__(self, message: str, next_step: str = ""):
        super().__init__(message)
        self.message, self.next_step = message, next_step


def _yaml(path: Path) -> Dict[str, Any]:
    return (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}


class Instance:
    def __init__(self, home: Path, connector_factory: Optional[Callable[[str], Any]] = None):
        self.home = home.expanduser().resolve()
        if not (self.home / "instance.yaml").exists():
            raise InstanceError(f"No installation at {self.home}.",
                                "Run: gohvio-lumi-mcp init --home <folder> --id <your-business-id>")
        try:
            self.cfg = InstanceCfg.model_validate(_yaml(self.home / "instance.yaml"))
            self.sources = SourcesCfg.model_validate(_yaml(self.home / "sources.yaml"))
        except ValidationError as e:
            err = e.errors()[0]
            raise InstanceError(f"Config is not valid: {'.'.join(map(str, err['loc']))}: {err['msg']}",
                                "Fix instance.yaml / sources.yaml. Credentials never go in these files.") from None
        self._factory = connector_factory
        self._cache: Dict[Tuple[str, str], Tuple[float, Table]] = {}

    @property
    def tenant(self) -> Dict[str, str]:
        return {"mode": "local", "instance": self.cfg.instance_id, "business": self.cfg.business_name}

    def allowed_roots(self) -> List[Path]:
        return [(self.home / p) if not os.path.isabs(p) else Path(p) for p in self.sources.files.allowed_paths]

    # ---- connectors ----
    def _connector(self, system: str) -> Any:
        if self._factory:
            return self._factory(system)
        if system == "hubspot":
            c = self.sources.hubspot
            token = credentials.resolve(c.credential.model_dump(exclude_none=True) if c.credential else None,
                                        self.cfg.instance_id, "hubspot") if c.enabled else None
            if not token:
                raise ConnectorError("NOT_CONNECTED", "HubSpot is not connected in this installation.",
                                     "Set hubspot.enabled and a read-only private-app token (env var or keychain).")
            return HubSpot(token)
        if system == "salesforce":
            c = self.sources.salesforce
            token = credentials.resolve(c.credential.model_dump(exclude_none=True) if c.credential else None,
                                        self.cfg.instance_id, "salesforce") if c.enabled else None
            if not token or not c.instance_url:
                raise ConnectorError("NOT_CONNECTED", "Salesforce is not connected in this installation.",
                                     "Set salesforce.enabled, instance_url and a read-only token location.")
            return Salesforce(token, c.instance_url)
        raise ConnectorError("INVALID_INPUT", f"Unknown system {system}.", "")

    def load(self, ref: SourceRef) -> Table:
        if ref.system in ("hubspot", "salesforce"):
            key = (ref.system, ref.object)
            hit = self._cache.get(key)
            if hit and time.monotonic() - hit[0] < CACHE_TTL_S:
                return hit[1]
            conn = self._connector(ref.system)
            try:
                table = conn.pull(ref.object)
            finally:
                conn.close()
            self._cache[key] = (time.monotonic(), table)
            return table
        if ref.system == "file":
            if not ref.path:
                raise ConnectorError("INVALID_INPUT", "A file source needs a path.", "")
            return read_file(ref.path, ref.object, self.allowed_roots(), ref.label or "")
        if ref.system == "records":
            return from_records(ref.records or [], ref.object, ref.label or "records")
        raise ConnectorError("INVALID_INPUT", f"Unknown system {ref.system}.", "")

    def connected(self) -> List[Dict[str, Any]]:
        out = []
        for system, c in (("hubspot", self.sources.hubspot), ("salesforce", self.sources.salesforce)):
            spec = c.credential.model_dump(exclude_none=True) if c.credential else None
            found = bool(credentials.resolve(spec, self.cfg.instance_id, system)) if c.enabled else False
            out.append({"system": system, "enabled": c.enabled, "credential_location": credentials.describe(spec),
                        "credential_found": found, "objects": ["account", "contact", "deal"],
                        "access": "read only (enforced in code: GET requests only)",
                        "crm_side_permissions": "not verified by this server: use a read-only credential",
                        "last_pulled": {o: self._cache[(system, o)][1].pulled_at
                                        for (s, o) in self._cache if s == system}})
        out.append({"system": "file", "enabled": True, "allowed_paths": [str(p) for p in self.allowed_roots()],
                    "access": "read only"})
        out.append({"system": "records", "enabled": True,
                    "access": "read only: records passed in by the client from any other system"})
        return out


TEMPLATE_SOURCES = """# Which systems this installation reads. Credentials are NEVER written here:
# name an environment variable, or use the OS keychain.
hubspot:
  enabled: false
  credential: {env: GOHVIO_HUBSPOT_TOKEN}      # private app, read-only scopes only
salesforce:
  enabled: false
  instance_url: https://yourcompany.my.salesforce.com
  credential: {env: GOHVIO_SALESFORCE_TOKEN}   # integration user with read-only permissions
files:
  allowed_paths: [data]                        # folders (relative to this home) files may be read from
"""


def init_home(home: Path, instance_id: str, business_name: str = "") -> Path:
    home = home.expanduser().resolve()
    if (home / "instance.yaml").exists():
        raise InstanceError(f"{home} is already an installation.", "Use a different --home.")
    for d in (home, home / "business" / "playbooks", home / "audit", home / "data"):
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o700)
    InstanceCfg(instance_id=instance_id, business_name=business_name)  # validate
    (home / "instance.yaml").write_text(yaml.safe_dump({"instance_id": instance_id, "business_name": business_name}))
    (home / "sources.yaml").write_text(TEMPLATE_SOURCES)
    (home / "business" / "definitions.yaml").write_text("version: 1\nterms: []\n")
    (home / "business" / "guardrails.yaml").write_text("version: 1\nrules: []\n")
    for f in home.rglob("*"):
        if f.is_file():
            os.chmod(f, 0o600)
    return home
