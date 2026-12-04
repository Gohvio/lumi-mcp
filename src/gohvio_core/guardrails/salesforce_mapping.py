"""
Salesforce → Gohvio field mapping loader.

Reads catalog-salesforce-v1.yaml and makes the existing CRM catalog
(catalog-v1.yaml) work on Salesforce data.

WHY THIS EXISTS
---------------
Salesforce is CRM. The hygiene questions catalog-v1.yaml asks are the same
questions for Salesforce; only the field names differ. So rather than a second
rules catalog that will drift from the first, this module extends
catalog_evaluator.COLUMN_ALIASES so every existing GR-XXX rule resolves against
Salesforce column headers unchanged.

Three entry points:

    apply_salesforce_aliases()   - extend COLUMN_ALIASES in place (idempotent)
    looks_like_salesforce(df)    - is this workbook a Salesforce export?
    salesforce_only_rules()      - the SF-XXX rules with no HubSpot equivalent
    not_applicable_rule_ids()    - HubSpot rules that CANNOT fail in Salesforce

DESIGN CONSTRAINT - ADDITIVE ONLY
---------------------------------
apply_salesforce_aliases() only ever APPENDS spellings to COLUMN_ALIASES. It
never removes or reorders an existing alias. HubSpot exports must score exactly
the same before and after this module is imported. resolve_col() returns the
first alias that matches an actual column, so appending cannot change the answer
for a workbook that already resolved.

Author: Gohvio (Emily, with Kian)
Version: salesforce_mapping v1.0 - 2026-08-29 (ships with v33.0)
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set

import yaml

DEFAULT_MAPPING_PATH = Path(__file__).resolve().parent / "catalog-salesforce-v1.yaml"

# Logical names that must NEVER receive a Salesforce alias, because the name
# collides with a different Salesforce concept. See catalog-salesforce-v1.yaml
# object_map → RecordType. Mapping RecordTypeId onto `record_type` would make
# split_by_record_type() shred the per-object split.
BLOCKED_LOGICAL_NAMES: Set[str] = {"record_type"}

_cache: Optional[Dict[str, Any]] = None


def load_mapping(path: str | Path | None = None) -> Dict[str, Any]:
    """Load and cache catalog-salesforce-v1.yaml."""
    global _cache
    if _cache is not None and path is None:
        return _cache
    p = Path(path) if path else DEFAULT_MAPPING_PATH
    with open(p) as f:
        data = yaml.safe_load(f)
    if path is None:
        _cache = data
    return data


# ─── Aliases ─────────────────────────────────────────────────────────────────

def salesforce_aliases(path: str | Path | None = None) -> Dict[str, List[str]]:
    """Return {logical_name: [salesforce spellings]}.

    Includes both API names (Email, HasOptedOutOfEmail) and report-export
    labels ("Email Opt Out"), because a customer uploading a file has the
    labels and a customer connecting the API has the API names.

    Relationship paths (Account.Name, Owner.IsActive) are registered twice -
    once as written, once flattened ("Account: Name" is how the Salesforce
    report export writes it, and "Account.Name" is how SOQL does).
    """
    data = load_mapping(path)
    out: Dict[str, List[str]] = {}

    for entry in data.get("field_map", []):
        logical = entry.get("logical")
        if not logical or logical in BLOCKED_LOGICAL_NAMES:
            continue

        spellings: List[str] = []
        for api_name in entry.get("salesforce") or []:
            spellings.append(api_name)
            if "." in api_name:
                parent, child = api_name.split(".", 1)
                spellings.append(f"{parent}: {child}")
                spellings.append(child)
        for label in entry.get("export_label") or []:
            spellings.append(label)

        # Custom-field candidates are registered too. If the customer happens to
        # use one of the common names, the rule evaluates instead of returning
        # NOT_APPLICABLE. If they use a name we have never seen, the rule is
        # NOT_APPLICABLE - which is correct, and better than guessing.
        for candidate in entry.get("custom_field_candidates") or []:
            spellings.append(candidate)

        seen: Set[str] = set()
        deduped = [s for s in spellings if not (s in seen or seen.add(s))]
        if deduped:
            out[logical] = deduped

    return out


def apply_salesforce_aliases(path: str | Path | None = None) -> Dict[str, int]:
    """Append Salesforce spellings to catalog_evaluator.COLUMN_ALIASES.

    Idempotent and additive - safe to call more than once, and does not change
    how any HubSpot workbook resolves. Returns {logical_name: n_added} so the
    caller can log what happened.
    """
    from . import catalog_evaluator  # local import; avoids a circular import at module load

    added: Dict[str, int] = {}
    for logical, spellings in salesforce_aliases(path).items():
        existing = catalog_evaluator.COLUMN_ALIASES.setdefault(logical, [logical])
        n = 0
        for s in spellings:
            if s not in existing:
                existing.append(s)   # APPEND - never insert, never reorder
                n += 1
        if n:
            added[logical] = n
    return added


# ─── Detection ───────────────────────────────────────────────────────────────
#
# utils/source_detector.py already classifies Salesforce exports as `crm`, which
# is correct - they route to catalog-v1.yaml. This is a narrower question: is
# this particular CRM file Salesforce-shaped, so we should apply the aliases and
# surface the SF-XXX rules?

# v61.54 - Salesforce API names ONLY. This set used to include report labels
# ("Forecast category", "Last Activity Date", "Lead Source", "Record type"...)
# that HubSpot exports carry too, so an ordinary HubSpot deal export tripped
# two of them and was read as Salesforce - its columns resolved through the
# Salesforce aliases and fifteen SF rules appeared on a HubSpot report (Prof
# Xavier, v61.53 review). Now that detection DECIDES which rules run, a false
# positive is no longer free, whatever the docstring below used to say. Only
# spellings no other CRM writes count: the camel-case API names, and any
# "...Id" API name (AccountId, OwnerId, ConvertedOpportunityId).
_SF_STRONG_SIGNALS = {
    "isconverted",
    "convertedopportunityid",
    "stagename",
    "hasoptedoutofemail",
    "ownerid",
    "forecastcategoryname",
    "lastactivitydate",
    "billingcountry",
    "mailingcountry",
    "leadsource",
    "recordtypeid",
    "isdeleted",
    "isclosed",
    "currencyisocode",
}

# CamelCase ending in "Id" with no space: AccountId, OwnerId, ParentId. A
# HubSpot header is "Record ID" / "hubspot_owner_id" - spaced or snake-cased.
_SF_ID_API_NAME = re.compile(r"^[A-Z][A-Za-z]*[a-z]Id$")

# Any column ending __c is a Salesforce custom field. Nothing else uses that
# suffix, so a single one is worth more than several weak signals.
_SF_CUSTOM_SUFFIX = "__c"


def looks_like_salesforce(columns: Iterable[str], min_signals: int = 2) -> bool:
    """True if these column headers look like a Salesforce export.

    Both errors cost something now (v61.54). A false NEGATIVE scores a
    Salesforce file against HubSpot field names only - the failure documented
    in 02 Product/QA/2026-05-18-multitab-and-source-detection-bug-report.md. A
    false POSITIVE puts Salesforce rules on a HubSpot report. So only
    Salesforce-only API names count, matched case-sensitively for the "...Id"
    shape, and a report export that carries labels alone is not detected -
    the honest miss, not the confident wrong answer.
    """
    raw = [str(c).strip() for c in columns]
    lowered = [c.lower() for c in raw]
    if any(c.endswith(_SF_CUSTOM_SUFFIX) for c in lowered):
        return True
    hits = {c for c in lowered if c in _SF_STRONG_SIGNALS}
    hits |= {c.lower() for c in raw if _SF_ID_API_NAME.match(c)}
    return len(hits) >= min_signals


# ─── Rule access ─────────────────────────────────────────────────────────────

def salesforce_only_rules(path: str | Path | None = None) -> List[Dict[str, Any]]:
    """The SF-XXX templates - problems that can only exist in Salesforce."""
    return list(load_mapping(path).get("templates", []))


def not_applicable_rules(path: str | Path | None = None) -> List[Dict[str, Any]]:
    """HubSpot rules that CANNOT fail in Salesforce, with the reason why.

    These must be excluded from the denominator, not scored as passes. A rule
    that can only ever return green teaches the customer that green means
    nothing.
    """
    return list(load_mapping(path).get("not_applicable", []))


def connector_flag_crossref(path: str | Path | None = None) -> Dict[str, Optional[str]]:
    """{SF rule id: matching flag id in salesforce-analyze/index.ts}.

    The uploaded-file path (this catalog) and the live connector path (the edge
    function) must not tell a customer two different stories about the same org.
    This is the map that lets a test assert they agree.
    """
    return {
        r["id"]: r.get("connector_flag_id")
        for r in salesforce_only_rules(path)
    }


def value_map(group: str, path: str | Path | None = None) -> Dict[str, List[str]]:
    """Picklist normalisation for one group, e.g. 'opportunity_stage'.

    Returns {normalised_key: [salesforce values]}. The `note` key is stripped -
    it is documentation for humans, not a bucket.
    """
    group_map = load_mapping(path).get("value_map", {}).get(group, {})
    return {k: v for k, v in group_map.items() if k != "note" and isinstance(v, list)}


__all__ = [
    "load_mapping",
    "salesforce_aliases",
    "apply_salesforce_aliases",
    "looks_like_salesforce",
    "salesforce_only_rules",
    "not_applicable_rules",
    "connector_flag_crossref",
    "value_map",
    "DEFAULT_MAPPING_PATH",
]
