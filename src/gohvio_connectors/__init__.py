"""Connectors: turn a business system's records into canonical, read-only tables.

To add a CRM or ERP: implement `pull(obj) -> Table` and `ping()` using
`base.ReadOnlyHttp`, map its fields onto the canonical columns, and add tests
with a recorded transport. See CONTRIBUTING.md.
"""
from .base import CANONICAL_OBJECTS, ConnectorError, Table, WriteBlocked  # noqa: F401
