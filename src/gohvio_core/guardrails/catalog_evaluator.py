"""
Catalog evaluator for Gohvio Guardrails.

Reads a catalog YAML, evaluates each rule against a pandas DataFrame (or
split-by-record-type frames), and scores every EVALUATED rule through the
Business Risk Score:

    Business Risk Score = Business Impact x Financial Exposure
                          x Confidence x Blast Radius

Authoritative spec: "02 Product/Scoring Framework/gohvio-business-risk-score-v1.md".
Implementation:     backend/guardrails/risk_score.py.

RETIRED as of v38.0 (31 Aug 2026)
---------------------------------
The old weighted-rule percentage

    rule_score  = MAX(0, 1 - TOLERANCE_COEFFICIENT * violation_rate)
    final_score = SUM(earned) / SUM(weight)   ->  0-100%

and its bands (Trustworthy / Functional / At risk / Broken) are no longer a
score. Gohvio prioritises business impact, not record count, so a percentage
built out of violation rates cannot be the headline: it says "94% clean" about
a dataset with a $2.4M bookings hole in it.

The percentage survives ONLY as an internal violation-density signal, kept on
CatalogScoreResult so old callers do not explode mid-deploy. It must never be
rendered to a human as a score, a grade or a band. The customer-facing answer
is `CatalogScoreResult.risk` - a RiskAssessment carrying a severity, a dollar
figure and a per-finding risk score.

A rule's status is one of:
    EVALUATED       - applied to the data, produces a scored finding
    NOT_APPLICABLE  - required field absent from this dataset
    INCONCLUSIVE    - requires customer config, or carries no `risk:` metadata

A rule with no `risk:` block in the catalog is INCONCLUSIVE by design. A silent
default would let an unreviewed rule claim a severity nobody signed off on.

Author: Gohvio (Emily, with Kian)
Version: catalog_evaluator v2.0 - 2026-08-31 (Business Risk Score)
"""

from __future__ import annotations

import re
import json
import hashlib
import contextvars
import yaml
import pandas as pd
import numpy as np
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Callable, Optional, List, Dict, Any
from datetime import datetime, timedelta

try:                       # package import (backend runtime)
    from . import risk_score as rs
    from . import salesforce_mapping as sfm
except ImportError:        # direct script / CLI import
    import risk_score as rs  # type: ignore
    import salesforce_mapping as sfm  # type: ignore

# ─── RETIRED constants - internal density signal only, never a score ─────────
#
# Kept so that anything still importing them keeps importing. They feed the
# violation-density note on a finding. They do not decide severity any more.

TOLERANCE_COEFFICIENT = 8
SEVERITY_WEIGHTS = {"BLOCKER": 4, "HIGH": 3, "MEDIUM": 2, "LOW": 1}
BANDS = [(85, "Trustworthy"), (65, "Functional"), (40, "At risk"), (0, "Broken")]


def score_to_band(score: float) -> str:
    """RETIRED. Internal only - never show this to a human.

    See the module docstring. The customer-facing answer is a Business Risk
    Score severity, not a band.
    """
    for threshold, name in BANDS:
        if score >= threshold:
            return name
    return "Broken"


# ─── Rule risk metadata (from the catalog `risk:` block) ─────────────────────

def _risk_meta(template: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Pull and validate a rule's `risk:` block.

    Returns None when the rule cannot be scored. That makes it INCONCLUSIVE,
    which is the whole point: an unscoreable rule must not quietly inherit a
    default severity.
    """
    raw = template.get("risk")
    if not isinstance(raw, dict):
        return None
    try:
        impact = int(raw["business_impact"])
        base_conf = int(raw["base_confidence"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (1 <= impact <= 5 and 1 <= base_conf <= 5):
        return None

    conf_class = str(raw.get("confidence_class", "policy")).strip().lower()
    if conf_class not in ("deterministic", "policy", "heuristic"):
        conf_class = "policy"

    floor_class = raw.get("floor_class")
    if floor_class is not None and floor_class not in rs.VALID_FLOOR_CLASSES:
        floor_class = None

    return {
        "business_impact": impact,
        "base_confidence": base_conf,
        "confidence_class": conf_class,
        "exposure_kind": raw.get("exposure_kind"),
        "floor_class": floor_class,
        "customer_confirmed": bool(raw.get("customer_confirmed", False)),
        "affects_exec_reporting": bool(raw.get("affects_exec_reporting", False)),
    }


# Columns that identify a record, in preference order. Used to de-duplicate
# money at rollup time so one opportunity caught by three rules is counted once.
RECORD_ID_COLUMNS = ["record_id", "id", "ID", "Record ID", "opportunity_id",
                     "deal_id", "contact_id", "company_id", "account_id", "email"]


def _frame_token(frame) -> str:
    """A stable short name for a frame, used only to namespace positional keys.

    v40.0 - this used to be `id(frame)`, a memory address. CPython reuses those
    after garbage collection, so two frames that never coexisted could be handed
    the same token and have their rows silently merged during de-duplication.
    The shape and column names are derived from the data itself, so the token is
    stable for a given tab and different across tabs of the same workbook.
    """
    try:
        seed = f"{frame.shape}|{'|'.join(str(c) for c in frame.columns)}"
    except Exception:
        return "frame"
    return "frame" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:10]


def _record_ids_for(frame, rows) -> List[str]:
    """Stable per-record identifiers for the affected rows.

    Falls back to positional labels namespaced by a content-derived frame token,
    which is enough to de-duplicate within one frame but honest about not being
    a real key.
    """
    if frame is None or rows is None:
        return []
    try:
        sub = frame.loc[[r for r in rows if r in frame.index]]
    except Exception:
        return []
    if len(sub) == 0:
        return []
    for cand in RECORD_ID_COLUMNS:
        col = resolve_col(sub, cand) if cand in COLUMN_ALIASES else (
            cand if cand in sub.columns else None)
        if col is not None:
            vals = [str(v).strip() for v in sub[col].tolist()]
            if any(v and v.lower() not in ("nan", "none") for v in vals):
                return [f"{col}:{v}" for v in vals]
    return [f"{_frame_token(frame)}#{r}" for r in sub.index]


# ─── Column-alias resolver ────────────────────────────────────────────────────
#
# Catalog rules use HubSpot-style field names (e.g. "lifecyclestage",
# "hs_email_optout"). Real exports and QA workbooks use various spellings
# ("lifecycle_stage", "email_optout"). This map lets one rule evaluator
# work against multiple schemas.

COLUMN_ALIASES: Dict[str, List[str]] = {
    # NB: no bare "type". Salesforce exports carry an Opportunity.Type column
    # holding New Business / Existing Business, and once column matching went
    # case-insensitive in v56.04 that bound here and split the frame on it -
    # every opportunity rule then found no rows and stopped, while the score
    # went UP. A silent stop that reads as an improvement is the worst shape
    # of wrong this product can produce.
    "record_type":      ["record_type", "Record Type", "object_type"],
    "record_id":        ["record_id", "id", "ID", "Record ID"],
    "linked_record_id": ["linked_record_id", "associated_contact_id", "associated_contact"],
    "name":             ["name", "Name", "full_name", "contact_name"],
    "email":            ["email", "Email", "email_address", "primary_email"],
    "company":          ["company", "Company", "company_name"],
    "associated_company": ["associated_company", "company", "Company", "company_name"],
    "lifecyclestage":   ["lifecyclestage", "lifecycle_stage", "Lifecycle Stage"],
    "dealstage":        ["dealstage", "opportunity_stage", "Deal Stage", "stage"],
    "opportunity_stage": ["opportunity_stage", "dealstage", "stage"],
    "amount":           ["amount", "Amount", "deal_amount", "amount_tcv",
                         "Amount / TCV", "deal_value", "opportunity_amount"],
    "hubspot_owner_id": ["hubspot_owner_id", "owner", "Owner", "owner_id"],
    "hs_email_optout":  ["hs_email_optout", "email_optout", "opt_out", "Opt Out"],
    "marketing_status": ["marketing_status", "in_active_sequence", "Marketing Status"],
    "hs_last_sales_activity_date": [
        "hs_last_sales_activity_date", "last_activity_date", "Last Activity Date"
    ],
    "hs_lifecyclestage_marketingqualifiedlead_date": [
        "hs_lifecyclestage_marketingqualifiedlead_date", "mql_date", "MQL Date"
    ],
    # ── v43.0 timeframe rules ────────────────────────────────────────────────
    # SAL has no native HubSpot lifecycle stage, so it is nearly always a
    # custom property and the alias list has to be generous. SQL does have one.
    "sal_date": [
        "sal_date", "SAL Date", "hs_lifecyclestage_salesacceptedlead_date",
        "sales_accepted_date", "Sales Accepted Date", "sales_accepted_lead_date",
        "accepted_date", "Accepted Date",
    ],
    "sql_date": [
        "sql_date", "SQL Date", "hs_lifecyclestage_salesqualifiedlead_date",
        "sales_qualified_date", "Sales Qualified Date",
        "sales_qualified_lead_date", "qualified_date", "Qualified Date",
    ],
    "hs_lead_status":   ["hs_lead_status", "lead_status", "Lead Status"],
    "originated_team":  ["originated_team", "source_team", "Originated Team"],
    "closed_lost_reason": ["closed_lost_reason", "closedlost_reason", "Closed Lost Reason"],
    "mql_score":        ["mql_score", "lead_score", "score", "MQL Score"],
    "created_date":     ["created_date", "createdate", "Created Date"],
    "country":          ["country", "Country"],
    "hs_analytics_source": ["hs_analytics_source", "first_touch_source"],
    "csm_owner":        ["csm_owner", "CSM Owner"],
    "renewal_date":     ["renewal_date", "Renewal Date"],

    # ── GR-300 block: sales pipeline integrity (2026-08-30) ──────────────────
    "booked_arr":       ["booked_arr", "Booked ARR", "booked_arr_usd", "arr_booked"],
    "arr":              ["arr", "ARR", "arr_usd", "arr_amount", "annual_recurring_revenue"],
    "closedate":        ["closedate", "close_date", "Close Date", "CloseDate"],
    "stage_last_changed": [
        "stage_last_changed", "last_stage_change_date", "LastStageChangeDate",
        "Last Stage Change Date", "stage_changed_date",
    ],
    "contract_start_date": [
        "contract_start_date", "Contract Start Date", "contract_signed_date",
        "contract_start", "subscription_start_date",
    ],
    "associated_contacts": [
        "associated_contacts", "primary_contact", "Primary Contact",
        "linked_record_id", "associated_contact_id", "OpportunityContactRole",
    ],
    "next_step":        ["next_step", "Next Step", "next_steps", "NextStep"],
    # Only ever populated by the live Salesforce path, which reads
    # OpportunityHistory. A flat file export cannot contain it.
    "previous_stage":   ["previous_stage", "Previous Stage", "prior_stage"],
    "quote_sent_date":  ["quote_sent_date", "Quote Sent Date", "quote_date", "quote_id"],
    "proposal_date":    ["proposal_date", "Proposal Date", "proposal_sent_date"],
    "marketing_originated": [
        "marketing_originated", "Marketing Originated", "marketing_sourced",
        "is_marketing_originated",
    ],
    # Parked rules GR-311..GR-313 - no standard CRM field exists for either of
    # these, so they stay unmapped until per-org configuration ships.
    "parent_opportunity_id": [
        "parent_opportunity_id", "Parent Opportunity", "original_opportunity_id",
    ],
    "adjustment_type":  ["adjustment_type", "Adjustment Type", "amendment_reason"],
    # v62.56 - GR-315. Evidence that an SQL moved on to an opportunity.
    "opportunity_date": [
        "opportunity_date", "hs_lifecyclestage_opportunity_date",
        "Opportunity Date", "opportunity_created_date", "became_opportunity_date",
    ],
    "converted_date":   ["converted_date", "ConvertedDate", "Converted Date",
                         "conversion_date"],
}


def _norm_col_name(name: Any) -> str:
    """'Amount / TCV' -> 'amount_tcv'. Case, spacing and punctuation carry no
    meaning in a column header."""
    return re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")


# v61.54 - Salesforce spellings, in force ONLY while a Salesforce-shaped file
# is being evaluated. salesforce_mapping.apply_salesforce_aliases() was written
# to append them to COLUMN_ALIASES for the life of the process, and it was
# never called, so the 49 field mappings and 15 SF rules did nothing at all.
# Calling it would have been the other mistake: the resolver's normalised
# fallback below reaches every alias, so a HubSpot file carrying a "Lead
# Source" or "Owner ID" header would start resolving rules it did not resolve
# yesterday - a HubSpot customer's findings moving because a Salesforce
# customer uploaded first. A ContextVar keeps the spellings inside the one
# evaluation that asked for them, per request and per thread, appended after
# the existing aliases so an exact HubSpot spelling still wins.
_SCOPED_ALIASES: "contextvars.ContextVar[Optional[Dict[str, List[str]]]]" = (
    contextvars.ContextVar("gohvio_scoped_column_aliases", default=None)
)


def resolve_col(df: pd.DataFrame, logical_name: str) -> Optional[str]:
    """Return the actual column in df for a logical name, or None if absent.

    Exact spellings win, in alias order, so an explicit alias always beats a
    coincidence. Only then does the normalised form get a turn: a file whose
    header says `Stage` is the same file as one that says `stage`, and a
    customer should never have to rename a column to be scored. Matching on the
    exact string alone is how a 403-row pipeline export was told that nothing
    in it mapped to a rule Gohvio could score.
    """
    candidates = list(COLUMN_ALIASES.get(logical_name, [logical_name]))
    _extra = _SCOPED_ALIASES.get()
    if _extra:
        candidates += [c for c in _extra.get(logical_name, []) if c not in candidates]
    for c in candidates:
        if c in df.columns:
            return c
    wanted = {_norm_col_name(c) for c in candidates}
    for c in df.columns:
        if _norm_col_name(c) in wanted:
            return c
    return None


_MONEY_SYMBOLS = re.compile(r"[,\s\u00a0$£€¥]")


def _money_to_float(v: Any) -> float:
    """'$290,000' -> 290000.0, '($1,200)' -> -1200.0, anything else -> NaN.

    Only currency symbols, thousands separators and accounting parentheses are
    removed. What is left must parse as a number on its own, so '2026-04-10'
    stays NaN instead of becoming 20,260,410 - stripping every non-digit is how
    a date turns into money.
    """
    if isinstance(v, (int, float)):
        return float("nan") if pd.isna(v) else float(v)
    s = str(v).strip()
    if not s:
        return float("nan")
    negative = s.startswith("(") and s.endswith(")")
    if negative:
        s = s[1:-1]
    s = _MONEY_SYMBOLS.sub("", s)
    try:
        n = float(s)
    except ValueError:
        return float("nan")
    return -n if negative else n


def to_amounts(series) -> "pd.Series":
    """`pd.to_numeric(errors='coerce')` for a column that may hold money.

    A CSV exported from Excel or Numbers carries the *displayed* value, so an
    amount column arrives as '$290,000' and a zero arrives as '--'. Plain
    `to_numeric` reads every one of those as NaN, and the rule that depends on
    it reports "column holds no numeric values" about a column full of money.
    """
    coerced = pd.to_numeric(series, errors="coerce")
    if series is None:
        return coerced
    # Element-wise, never column-wide. Deciding for the whole column on whether
    # ANY value already parses means one rep typing a bare 0 into a $-formatted
    # Amount column sends every formatted value to NaN - and GR-020 then reports
    # the $120,000 deal beside it as having no amount. A fabricated finding
    # about a real number is worse than the missing score this helper exists to
    # fix. Only the cells plain to_numeric could not read get a second attempt.
    unresolved = coerced.isna() & series.notna()
    if unresolved.any():
        coerced = coerced.copy()
        coerced[unresolved] = series[unresolved].map(_money_to_float)
    return coerced


_OBJECT_VOCABULARY = {
    "contact", "company", "account", "deal", "opportunity", "lead", "ticket",
    "product", "quote", "campaign", "note", "task", "event",
}


def _looks_like_record_types(series) -> bool:
    """True when the column's values actually name CRM objects."""
    try:
        vals = {str(v).strip().lower() for v in series.dropna().unique()[:20]}
    except Exception:
        return False
    return bool(vals) and bool(vals & _OBJECT_VOCABULARY)


def split_by_record_type(df: pd.DataFrame) -> Dict[str, pd.DataFrame]:
    """If df has a record_type column, split into per-type frames.

    Returns a dict keyed by record_type values (e.g. 'Contact', 'Opportunity',
    'Lead'). If no record_type column, returns {'All': df}.
    """
    rt = resolve_col(df, "record_type")
    if rt is not None and not _looks_like_record_types(df[rt]):
        # Named like a record type, holding something else. Splitting on it
        # produces groups no evaluator can find, and the rules go quiet
        # instead of failing.
        rt = None
    if rt is None:
        return {"All": df.copy()}
    out: Dict[str, pd.DataFrame] = {}
    for t in df[rt].dropna().unique():
        out[str(t)] = df[df[rt] == t].copy()
    return out


# ─── Stage / status conventions ──────────────────────────────────────────────

def _norm(s: Any) -> str:
    """Stage and status names, compared without their punctuation.

    The hyphen was missing until 28 Sep 2026, and it mattered more than it
    looks. `Closed-Lost` and `Closed-Won` both failed to match CLOSED_NORMS, so
    a CRM whose stage picklist uses hyphens had every closed deal counted as
    OPEN. GR-020 then reported closed-lost deals with no amount as "open deals
    missing an amount", and closed-won bookings were added to the open-pipeline
    exposure the headline is built from. Hulk measured both.

    Safe by construction: the constant sets below are built by calling this same
    function, so both sides of every comparison normalise identically.
    """
    if s is None:
        return ""
    return (str(s).strip().lower()
            .replace(" ", "").replace("_", "").replace("-", ""))


CLOSED_WON_NORMS = {_norm(x) for x in ["closed_won", "closedwon", "Closed Won", "won"]}
CLOSED_LOST_NORMS = {_norm(x) for x in ["closed_lost", "closedlost", "Closed Lost", "lost"]}
CLOSED_NORMS = CLOSED_WON_NORMS | CLOSED_LOST_NORMS
MQL_NORMS = {_norm(x) for x in ["marketingqualifiedlead", "MQL", "mql"]}
SQL_NORMS = {_norm(x) for x in [
    "salesqualifiedlead", "SQL", "sql", "opportunity", "customer"
]}
ALLOWED_LIFECYCLE_NORMS = {_norm(x) for x in [
    "subscriber", "lead", "marketingqualifiedlead",
    "salesqualifiedlead", "opportunity", "customer", "evangelist", "other"
]}


def is_closed_won(v: Any) -> bool: return _norm(v) in CLOSED_WON_NORMS
def is_closed_lost(v: Any) -> bool: return _norm(v) in CLOSED_LOST_NORMS
def is_closed(v: Any) -> bool: return _norm(v) in CLOSED_NORMS
def is_mql(v: Any) -> bool: return _norm(v) in MQL_NORMS
def is_sql_or_later(v: Any) -> bool: return _norm(v) in SQL_NORMS


# ─── Stage progression model (GR-300 block, 2026-08-30) ──────────────────────
#
# Spec: 02 Product/Guardrails/2026-08-30-sales-pipeline-rules/
#       01-SALES-PIPELINE-RULE-SPEC.md
#
# One ordered ladder. Rank 0..5 are the open stages, rank 6 is terminal.
# Anything not on the ladder gets rank None and is skipped rather than guessed.

STAGE_ORDER: List[str] = [
    "prospecting", "qualification", "discovery",
    "evaluation", "proposal", "negotiation",
]

# Common CRM spellings mapped onto the ladder above.
STAGE_SYNONYMS: Dict[str, str] = {
    "prospecting": "prospecting", "prospect": "prospecting",
    "new": "prospecting", "appointmentscheduled": "prospecting",
    "qualification": "qualification", "qualifying": "qualification",
    "qualified": "qualification", "sql": "qualification",
    "salesqualifiedlead": "qualification",
    "discovery": "discovery", "needsanalysis": "discovery",
    "evaluation": "evaluation", "demo": "evaluation",
    "valueproposition": "evaluation", "technicalvalidation": "evaluation",
    "proposal": "proposal", "quote": "proposal",
    "proposalpricequote": "proposal", "decisionmakerboughtin": "proposal",
    "negotiation": "negotiation", "negotiationreview": "negotiation",
    "contractsent": "negotiation", "contractnegotiation": "negotiation",
}

STAGE_RANK: Dict[str, int] = {s: i for i, s in enumerate(STAGE_ORDER)}
CLOSED_RANK = len(STAGE_ORDER)          # 6 - closed won or closed lost

RANK_EARLY_MAX = STAGE_RANK["discovery"]    # "early stage" = discovery or earlier
RANK_LATE_MIN = STAGE_RANK["proposal"]      # "late stage"  = proposal or later

# Emily's stage-duration benchmarks, in days. Gohvio defaults - where a
# customer's own median for a stage can be computed, the finding quotes both.
STAGE_BENCHMARK_DAYS: Dict[str, int] = {
    "prospecting": 30,
    "qualification": 21,
    "discovery": 30,
    "evaluation": 45,
    "proposal": 30,
    "negotiation": 30,
}


def stage_rank(v: Any) -> Optional[int]:
    """Position of a stage on the progression ladder, or None if unrecognised.

    Closed won and closed lost both return CLOSED_RANK - they are terminal and
    equally far along the ladder, they just differ in outcome.
    """
    n = _norm(v)
    if not n:
        return None
    if n in CLOSED_NORMS:
        return CLOSED_RANK
    canonical = STAGE_SYNONYMS.get(n)
    if canonical is None:
        return None
    return STAGE_RANK[canonical]


def canonical_stage(v: Any) -> Optional[str]:
    """Ladder name for a stage value, or None if it is closed / unrecognised."""
    n = _norm(v)
    if not n or n in CLOSED_NORMS:
        return None
    return STAGE_SYNONYMS.get(n)


def _is_blank(s: pd.Series) -> pd.Series:
    """True where a column is null, empty, or a whitespace-only string."""
    return s.isna() | (s.astype(str).str.strip().isin(["", "nan", "None", "NaT"]))


def _opportunity_frame(frames: Dict[str, pd.DataFrame]) -> Optional[pd.DataFrame]:
    """The opportunity/deal frame under whichever name this dataset uses.

    The "All" fallback is the load-bearing one. A consolidated export splits on
    record_type; a single-object export - the ordinary CRM "export this view"
    file, which is what most people upload - has no record_type column at all,
    so it arrives as {"All": df}. Every evaluator that wants opportunities must
    come through here. Reaching into frames["Opportunity"] directly is how
    GR-020, GR-026, GR-027, GR-123, GR-127 and GR-129 all reported "no
    Opportunity records" about a 403-row pipeline export.
    """
    for key in ("Opportunity", "Deal", "All"):
        df = frames.get(key)
        if df is not None and len(df) > 0:
            return df
    return None


def _stage_col(df: pd.DataFrame) -> Optional[str]:
    return resolve_col(df, "opportunity_stage") or resolve_col(df, "dealstage")


def _days_in_stage(df: pd.DataFrame, today: datetime) -> tuple:
    """Days each row has spent in its current stage, plus whether it is exact.

    Exact when the dataset carries a stage-change date (live Salesforce gives us
    LastStageChangeDate). Otherwise approximated from the created date, and the
    caller must say so in the finding - a customer who acts on "72 days in
    Discovery" and later learns it was inferred will not trust the next number.
    """
    chg = resolve_col(df, "stage_last_changed")
    if chg is not None:
        dt = pd.to_datetime(df[chg], errors="coerce", utc=True).dt.tz_localize(None)
        if dt.notna().any():
            return (pd.Timestamp(today) - dt).dt.days, True
    created = resolve_col(df, "created_date")
    if created is not None:
        dt = pd.to_datetime(df[created], errors="coerce", utc=True).dt.tz_localize(None)
        return (pd.Timestamp(today) - dt).dt.days, False
    return None, False


# ─── Truthy helpers (boolean-ish columns in real CRMs are messy) ─────────────

TRUE_TOKENS = {"true", "1", "yes", "y", "t"}


def is_true(v: Any) -> bool:
    """Truthy across messy CRM representations: True, 1, 1.0, '1', 'yes', 'true', 't'."""
    if v is True:
        return True
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return False
    # Numeric: any non-zero count as true (HubSpot exports often use 0/1 floats)
    if isinstance(v, (int, float)):
        return v != 0
    return str(v).strip().lower() in TRUE_TOKENS


# ─── Result records ──────────────────────────────────────────────────────────

@dataclass
class RuleResult:
    rule_id: str
    name: str
    severity: str
    weight: int
    object_type: str
    department: str
    status: str                # EVALUATED | NOT_APPLICABLE | INCONCLUSIVE
    records_checked: int
    violations: int
    violation_rate: float      # 0.0..1.0
    rule_score: float          # 0.0..1.0
    earned: float              # weight * rule_score
    failure_mode: str = ""
    suggested_fix: str = ""
    note: str = ""
    # v37.11 - which of the four headline dimensions this rule rolls up into.
    dimension: str = "logic"

    # v38.0 - the Business Risk Score for this rule, as a plain dict so the
    # whole result stays JSON-serialisable. None when the rule was not
    # EVALUATED, or when it carries no `risk:` block and is therefore
    # INCONCLUSIVE rather than silently defaulted.
    risk: Optional[Dict[str, Any]] = None


@dataclass
class CatalogScoreResult:
    # RETIRED as customer-facing numbers (v38.0). `score` and `band` are an
    # internal violation-density signal. Read `risk` instead.
    score: float               # 0..100 - INTERNAL ONLY, never render
    band: str                  # INTERNAL ONLY, never render
    earned_total: float
    weight_total: float
    rules_evaluated: int
    rules_not_applicable: int
    rules_inconclusive: int
    per_rule: List[RuleResult]
    record_counts: Dict[str, int]
    catalog_version: str
    evaluated_at: str
    tolerance_coefficient: int = TOLERANCE_COEFFICIENT
    severity_weights: Dict[str, int] = field(default_factory=lambda: dict(SEVERITY_WEIGHTS))
    # v37.11 - per-dimension rollup of the SAME rules that produced `score`.
    # {"completeness": {"score": 63.0, "earned": 6.3, "weight": 10.0,
    #                   "rules_evaluated": 3, "rule_ids": [...]}, ...}
    # A dimension with no evaluated rules has score None, not 100 - "we did not
    # check this" and "this is perfect" must never render as the same number.
    by_dimension: Dict[str, Any] = field(default_factory=dict)

    # v38.0 - THE score. A RiskAssessment: headline severity, total dollar
    # exposure (de-duplicated by record), and every finding sorted worst-first.
    risk: Optional["rs.RiskAssessment"] = None

    # v61.54 - True when the file was read as a Salesforce export: its field
    # names resolved through catalog-salesforce-v1.yaml and the SF-XXX rules ran.
    salesforce_detected: bool = False

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["per_rule"] = [asdict(r) for r in self.per_rule]
        d["risk"] = self.risk.to_dict() if self.risk is not None else None
        return d


# ─── Rule evaluator return type ──────────────────────────────────────────────
#
# Each rule evaluator is a function with signature:
#     fn(frames: Dict[str, pd.DataFrame], today: datetime) -> Dict
# returning:
#     {"status": "EVALUATED"|"NOT_APPLICABLE"|"INCONCLUSIVE",
#      "checked": int, "violations": int, "note": str}


def _na(note: str = "") -> Dict[str, Any]:
    return {"status": "NOT_APPLICABLE", "checked": 0, "violations": 0, "note": note}


def _inc(note: str = "") -> Dict[str, Any]:
    return {"status": "INCONCLUSIVE", "checked": 0, "violations": 0, "note": note}


# ─── default_state: off (v61.54) ─────────────────────────────────────────────
#
# Every template in every catalog declares `default_state`, and until v61.54 no
# evaluator read it. Nine CRM rules and two LinkedIn rules the catalog marks
# OFF ("SaaS customers only", "Phase 2") ran on every upload anyway.
#
# Two traps in the obvious fix, both handled here:
#   * YAML 1.1 reads a bare `off` as the boolean False (and `on` as True), so
#     `template["default_state"] == "off"` is never true. Both spellings count.
#   * An off rule is not a pass. It is reported NOT_APPLICABLE - the same shape
#     as a rule whose column is absent - so it leaves the denominator, produces
#     no finding, and says why on its per-rule line. No new status, no new UI.
#
# There is no per-customer switch to turn one back on: nothing in the backend
# stores a customer's catalog choices, and the fix Emily approved on 29 Sep 2026
# was the default, not a new switch. When that switch exists, it is read here
# and nowhere else.
# Customer copy: no YAML key names (Dr Strange, v61.53 review).
DEFAULT_OFF_NOTE = "Off by default - not run on this file"


def is_default_off(template: Dict[str, Any]) -> bool:
    """True when a catalog template says it must not run by default."""
    v = template.get("default_state", True)
    if v is False:
        return True
    return str(v).strip().lower() in ("off", "false", "no")


def _ok(checked: int, violations: int, note: str = "", rows=None,
        frame=None) -> Dict[str, Any]:
    """EVALUATED result.

    `rows` is the index of the records that violated the rule and `frame` is
    the DataFrame those index labels belong to. Both are optional in the
    signature only: without them the Business Risk Score cannot sum the money
    on the affected records, so the finding degrades to "financial exposure
    unquantified" even on a dataset that plainly has an amount column.
    Always pass both.

    `frame` matters as much as `rows`. Several evaluators build their own
    working frame (a pd.concat with ignore_index=True, or a filtered subset),
    so the index labels are meaningless against any other frame. Handing back
    the frame the labels came from is what makes the money lookup correct
    rather than merely plausible.
    """
    return {"status": "EVALUATED", "checked": int(checked),
            "violations": int(violations), "note": note,
            "rows": (list(rows) if rows is not None else None),
            "frame": frame}


# ─── Per-rule evaluators ─────────────────────────────────────────────────────

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def gr100_email_valid(frames, today):
    """GR-100: email IS NOT NULL AND email MATCHES_REGEX RFC-5322-lite (Contacts)."""
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records in dataset")
    col = resolve_col(df, "email")
    if col is None:
        return _na("email column absent")
    s = df[col]
    null_mask = s.isna() | (s.astype(str).str.strip() == "")
    valid_format = s.fillna("").astype(str).str.strip().apply(lambda v: bool(EMAIL_RE.match(v)))
    bad = null_mask | ~valid_format
    return _ok(len(df), int(bad.sum()), rows=df.index[bad], frame=df)


def _all_records(frames) -> pd.DataFrame:
    """Every record-type frame as one frame, on the ORIGINAL row labels.

    v61.56 - GR-185 and GR-109 used pd.concat(..., ignore_index=True). pandas
    2.x carries attrs through concat when every input has the same attrs, so
    the combined frame kept the sheet's row offset while its labels had become
    positions in the combined list: Contacts first, then Leads, then
    Opportunities. A finding printed (combined position + offset), a real-looking
    row number that pointed at a different record. The frames are slices of one
    sheet (split_by_record_type), so their labels are unique and each still
    names its own row; concatenating without ignore_index keeps them.

    The offset is kept only when every frame agrees on it and the labels are
    unique integers. Anything else clears it, so the finding publishes no row
    numbers rather than wrong ones.
    """
    if not frames:
        return pd.DataFrame()
    parts = list(frames.values())
    if len(parts) == 1:
        return parts[0]
    out = pd.concat(parts)
    offsets = {p.attrs.get("sheet_row_offset") for p in parts}
    labels_ok = out.index.is_unique and all(isinstance(l, (int, np.integer)) for l in out.index)
    out.attrs = {}
    if len(offsets) == 1 and None not in offsets and labels_ok:
        out.attrs["sheet_row_offset"] = offsets.pop()
    return out


def gr185_optout_respected(frames, today):
    """GR-185: IF hs_email_optout = true THEN no marketing send permitted.

    Interpreted on the QA workbook as: opt-out is true AND in_active_sequence is true.
    """
    # Apply to all records (Workflow rule scope), but only those with an opt-out flag set.
    all_df = _all_records(frames)
    if len(all_df) == 0:
        return _na("no records")
    opt_col = resolve_col(all_df, "hs_email_optout")
    seq_col = resolve_col(all_df, "marketing_status")
    if opt_col is None or seq_col is None:
        return _na(f"missing field(s): optout={opt_col}, sequence={seq_col}")
    opted_out = all_df[opt_col].apply(is_true)
    in_seq = all_df[seq_col].apply(is_true)
    # Universe: opt-out records (the rule only applies to them)
    universe = opted_out
    checked = int(universe.sum())
    if checked == 0:
        return _na("no opted-out records")
    bad = universe & in_seq
    return _ok(checked, int(bad.sum()), rows=all_df.index[bad], frame=all_df)


def gr001_lifecycle_required(frames, today):
    """GR-001: lifecyclestage IS NOT NULL (Contacts)."""
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    col = resolve_col(df, "lifecyclestage")
    if col is None:
        return _na("lifecyclestage column absent")
    null_mask = df[col].isna() | (df[col].astype(str).str.strip() == "")
    return _ok(len(df), null_mask.sum(), rows=df.index[null_mask], frame=df)


def gr002_lifecycle_timestamp_when_set(frames, today):
    """GR-002: IF lifecyclestage = MQL THEN mql_date IS NOT NULL (Contacts)."""
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    ls = resolve_col(df, "lifecyclestage")
    dt = resolve_col(df, "hs_lifecyclestage_marketingqualifiedlead_date")
    if ls is None or dt is None:
        return _na("lifecycle / mql_date column absent")
    mql_rows = df[df[ls].apply(is_mql)]
    if len(mql_rows) == 0:
        return _na("no MQL-stage contacts")
    null_dt = mql_rows[dt].isna() | (mql_rows[dt].astype(str).str.strip() == "")
    return _ok(len(mql_rows), null_dt.sum(), rows=mql_rows.index[null_dt], frame=mql_rows)


def gr005_sal_sla_breach(frames, today):
    """GR-005: IF lifecyclestage = MQL AND time_since(MQL_date) > SLA AND
    no advancement (still MQL after threshold) THEN flag.

    Implementation: an MQL contact whose mql_date is older than the SLA
    threshold (default 14 days) is treated as stagnant - they haven't
    advanced to SAL/SQL within the SLA. Owner presence is NOT required for
    the rule to fire; an owned-but-not-advanced MQL is still a breach.
    """
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    ls = resolve_col(df, "lifecyclestage")
    dt = resolve_col(df, "hs_lifecyclestage_marketingqualifiedlead_date")
    if not (ls and dt):
        return _na("lifecycle / mql_date column missing")
    mql = df[df[ls].apply(is_mql)].copy()
    if len(mql) == 0:
        return _na("no MQL-stage contacts")
    mql_dt = pd.to_datetime(mql[dt], errors="coerce")
    age_days = (pd.Timestamp(today) - mql_dt).dt.days
    stale = age_days.notna() & (age_days > 14)
    return _ok(len(mql), int(stale.sum()), rows=mql.index[stale], frame=mql)


def gr020_open_deals_have_amount(frames, today):
    """GR-020: open opportunities must have amount > 0."""
    df = _opportunity_frame(frames)
    if df is None or len(df) == 0:
        return _na("no Opportunity records")
    stage = resolve_col(df, "opportunity_stage") or resolve_col(df, "dealstage")
    amt = resolve_col(df, "amount")
    if not (stage and amt):
        return _na("stage / amount column absent")
    open_deals = df[~df[stage].apply(is_closed)]
    if len(open_deals) == 0:
        return _na("no open deals")
    amounts = to_amounts(open_deals[amt])
    bad = amounts.isna() | (amounts <= 0)
    return _ok(len(open_deals), int(bad.sum()), rows=open_deals.index[bad], frame=open_deals)


def gr026_closed_won_has_contact(frames, today):
    """GR-026: closed_won opportunities must have an associated contact (linked_record_id)."""
    df = _opportunity_frame(frames)
    if df is None or len(df) == 0:
        return _na("no Opportunity records")
    stage = resolve_col(df, "opportunity_stage") or resolve_col(df, "dealstage")
    link = resolve_col(df, "linked_record_id")
    if not (stage and link):
        return _na("stage / linked_record_id column absent")
    won = df[df[stage].apply(is_closed_won)]
    if len(won) == 0:
        return _na("no closed_won deals")
    bad = won[link].isna() | (won[link].astype(str).str.strip() == "")
    return _ok(len(won), int(bad.sum()), rows=won.index[bad], frame=won)


def gr027_closed_won_has_company(frames, today):
    """GR-027: closed_won opportunities must have an associated company."""
    df = _opportunity_frame(frames)
    if df is None or len(df) == 0:
        return _na("no Opportunity records")
    stage = resolve_col(df, "opportunity_stage") or resolve_col(df, "dealstage")
    co = resolve_col(df, "associated_company") or resolve_col(df, "company")
    if not (stage and co):
        return _na("stage / company column absent")
    won = df[df[stage].apply(is_closed_won)]
    if len(won) == 0:
        return _na("no closed_won deals")
    bad = won[co].isna() | (won[co].astype(str).str.strip() == "")
    return _ok(len(won), int(bad.sum()), rows=won.index[bad], frame=won)


def gr040_first_touch_source(frames, today):
    """GR-040: hs_analytics_source IS NOT NULL (Contacts) - not in QA dataset."""
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    col = resolve_col(df, "hs_analytics_source")
    if col is None:
        return _na("hs_analytics_source column absent")
    bad = df[col].isna() | (df[col].astype(str).str.strip() == "")
    return _ok(len(df), int(bad.sum()), rows=df.index[bad], frame=df)


def gr103_lifecycle_enum(frames, today):
    """GR-103: lifecyclestage IN allowed enum (Contacts)."""
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    col = resolve_col(df, "lifecyclestage")
    if col is None:
        return _na("lifecyclestage column absent")
    # Skip nulls - that's GR-001's job; here we check values that ARE set.
    set_rows = df[df[col].notna() & (df[col].astype(str).str.strip() != "")]
    if len(set_rows) == 0:
        return _na("no lifecyclestage values set")
    bad = ~set_rows[col].apply(lambda v: _norm(v) in ALLOWED_LIFECYCLE_NORMS)
    return _ok(len(set_rows), int(bad.sum()), rows=set_rows.index[bad], frame=set_rows)


def gr105_contact_has_company(frames, today):
    """GR-105: Contact.associated_company IS NOT NULL."""
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    col = resolve_col(df, "associated_company") or resolve_col(df, "company")
    if col is None:
        return _na("company column absent")
    bad = df[col].isna() | (df[col].astype(str).str.strip() == "")
    return _ok(len(df), int(bad.sum()), rows=df.index[bad], frame=df)


def gr108_no_duplicate_email(frames, today):
    """GR-108: No duplicate primary email across Contacts.

    Each contact whose email appears more than once is a violation.
    """
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    col = resolve_col(df, "email")
    if col is None:
        return _na("email column absent")
    emails = df[col].fillna("").astype(str).str.strip().str.lower()
    non_empty = emails[emails != ""]
    dup_emails = non_empty[non_empty.duplicated(keep=False)]
    return _ok(len(df), int(len(dup_emails)), rows=dup_emails.index, frame=df)


def gr109_owner_active(frames, today):
    """GR-109: hubspot_owner_id IS NOT NULL AND owner_status = active.

    QA workbook has only `owner` (no owner_status). Treat NULL owner on
    records that are SQL+ stage or on Opportunities/Leads as a violation,
    consistent with the planted issue 'Owner NULL on SQL+'.
    """
    all_df = _all_records(frames)
    if len(all_df) == 0:
        return _na("no records")
    own = resolve_col(all_df, "hubspot_owner_id")
    if own is None:
        return _na("owner column absent")
    ls = resolve_col(all_df, "lifecyclestage")
    stage = resolve_col(all_df, "opportunity_stage") or resolve_col(all_df, "dealstage")
    rt = resolve_col(all_df, "record_type")
    # Universe: SQL+ contacts OR any Opportunity OR any Lead
    if ls is not None:
        sql_plus = all_df[ls].apply(is_sql_or_later)
    else:
        # index= because all_df keeps its original row labels (v61.56); a
        # bare Series would be aligned on 0..n-1 and mask the wrong records.
        sql_plus = pd.Series([False] * len(all_df), index=all_df.index)
    if rt is not None:
        opp_or_lead = all_df[rt].isin(["Opportunity", "Deal", "Lead"])
    else:
        opp_or_lead = pd.Series([False] * len(all_df), index=all_df.index)
    universe = sql_plus | opp_or_lead
    sub = all_df[universe]
    if len(sub) == 0:
        return _na("no SQL+/Opportunity/Lead records")
    bad = sub[own].isna() | (sub[own].astype(str).str.strip() == "")
    return _ok(len(sub), int(bad.sum()), rows=sub.index[bad], frame=sub)


def gr120_owner_sla_after_mql(frames, today):
    """GR-120: IF lifecyclestage = MQL THEN time_to_owner_assigned <= 4 working hours.

    Approximation: MQL contacts with no owner are SLA violations (same as 'Owner NULL'
    bucket within MQL universe). Conservative - true 4-hour SLA needs an owner
    history we don't have here.
    """
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    ls = resolve_col(df, "lifecyclestage")
    own = resolve_col(df, "hubspot_owner_id")
    if not (ls and own):
        return _na("required field(s) missing")
    mql = df[df[ls].apply(is_mql)]
    if len(mql) == 0:
        return _na("no MQL-stage contacts")
    bad = mql[own].isna() | (mql[own].astype(str).str.strip() == "")
    return _ok(len(mql), int(bad.sum()), rows=mql.index[bad], frame=mql)


def gr121_first_contact_attempt(frames, today):
    """GR-121: IF MQL AND owner set THEN hs_last_sales_activity_date set within 1 working day.

    Approximation: among MQL contacts WITH an owner, those whose
    last_activity_date is null or older than 1 day from mql_date.
    """
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    ls = resolve_col(df, "lifecyclestage")
    own = resolve_col(df, "hubspot_owner_id")
    act = resolve_col(df, "hs_last_sales_activity_date")
    if not (ls and own and act):
        return _na("required field(s) missing")
    mql = df[df[ls].apply(is_mql)]
    mql_with_owner = mql[mql[own].notna() & (mql[own].astype(str).str.strip() != "")]
    if len(mql_with_owner) == 0:
        return _na("no MQL contacts with an owner")
    act_dt = pd.to_datetime(mql_with_owner[act], errors="coerce")
    bad = act_dt.isna()
    return _ok(len(mql_with_owner), int(bad.sum()), rows=mql_with_owner.index[bad], frame=mql_with_owner)


def gr025_arr_for_saas(frames, today):
    """GR-025: SaaS motion - closed_won deals must have ARR set. Not in QA dataset."""
    return _na("ARR field not in dataset")


def gr022_closed_won_closedate_past(frames, today):
    """GR-022: closed_won deals have closedate <= today. Not in QA dataset."""
    return _na("closedate not in dataset")


def gr042_last_touch_source(frames, today):
    """GR-042: hs_latest_source for closed-won primary contacts. Not in QA dataset."""
    return _na("hs_latest_source not in dataset")


def gr087_no_duplicate_campaigns(frames, today):
    """GR-087: campaign name uniqueness. No Campaign records in QA dataset."""
    return _na("no Campaign records in dataset")


def gr186_hard_bounce_suppression(frames, today):
    """GR-186: hard bounce → suppressed. Not in QA dataset."""
    return _na("hs_email_hard_bounce_reason not in dataset")


def gr127_no_deals_inactive_owner(frames, today):
    """GR-127: Opportunity records with NULL or inactive owner."""
    df = _opportunity_frame(frames)
    if df is None or len(df) == 0:
        return _na("no Opportunity records")
    own = resolve_col(df, "hubspot_owner_id")
    if own is None:
        return _na("owner column absent")
    bad = df[own].isna() | (df[own].astype(str).str.strip() == "")
    return _ok(len(df), int(bad.sum()), rows=df.index[bad], frame=df)


def gr129_activity_gap_open(frames, today):
    """GR-129: open deals with no activity in >30 days."""
    df = _opportunity_frame(frames)
    if df is None or len(df) == 0:
        return _na("no Opportunity records")
    stage = resolve_col(df, "opportunity_stage") or resolve_col(df, "dealstage")
    act = resolve_col(df, "hs_last_sales_activity_date")
    if not (stage and act):
        return _na("stage / activity column absent")
    open_deals = df[~df[stage].apply(is_closed)].copy()
    if len(open_deals) == 0:
        return _na("no open deals")
    act_dt = pd.to_datetime(open_deals[act], errors="coerce")
    age_days = (pd.Timestamp(today) - act_dt).dt.days
    bad = age_days.isna() | (age_days > 30)
    return _ok(len(open_deals), int(bad.sum()), rows=open_deals.index[bad], frame=open_deals)


# ─── v43.0 timeframe rules ───────────────────────────────────────────────────
#
# Everything above that touches a date compares it to TODAY - "how stale is
# this". These three compare one date column to ANOTHER date column plus a
# window: "did the next stage happen within N days of the last one". That is a
# different question and it is the one customers actually ask, because a lead
# that took 90 days to go from accepted to qualified is a broken process even
# when both dates are recent.
#
# Three deliberate choices, all of which cost flags:
#
#   * A row is only counted when BOTH dates are present. A missing date is a
#     completeness defect and GR-002 already reports it. Counting it here as
#     well would put the same record in two findings and double its dollars in
#     the rollup - the exact de-duplication failure the Business Risk Score
#     framework warns about.
#   * The gap must EXCEED the window. Exactly N days is inside the SLA.
#   * A negative gap - the later stage dated BEFORE the earlier one - is NOT
#     reported here. It is a sequencing defect, not a slow one, and folding the
#     two together would hide it inside an SLA number. It wants its own rule.

def _gap_violations(df, earlier_key: str, later_key: str, max_days: int):
    """Rows where `later_key` is more than `max_days` after `earlier_key`.

    Returns (checked_frame, bad_mask) or None when either column is absent.
    """
    a = resolve_col(df, earlier_key)
    b = resolve_col(df, later_key)
    if not (a and b):
        return None
    earlier = pd.to_datetime(df[a], errors="coerce")
    later = pd.to_datetime(df[b], errors="coerce")
    both = earlier.notna() & later.notna()
    sub = df[both].copy()
    if len(sub) == 0:
        return sub, pd.Series([], dtype=bool)
    gap = (later[both] - earlier[both]).dt.days
    return sub, (gap > max_days)


def gr124_activity_gap_after_mql(frames, today):
    """GR-124: an MQL whose last sales activity is more than 30 days after the
    MQL date - i.e. the lead sat for a month before anyone touched it.

    Distinct from GR-129, which asks whether an OPEN DEAL has gone quiet
    recently. This one asks whether the FIRST response ever came, and it is
    answerable on a historic export where "today" is meaningless.
    """
    df = frames.get("Contact", frames.get("All"))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    ls = resolve_col(df, "lifecyclestage")
    if not ls:
        return _na("lifecycle column missing")
    mql = df[df[ls].apply(is_mql)].copy()
    if len(mql) == 0:
        return _na("no MQL-stage contacts")
    res = _gap_violations(mql, "hs_lifecyclestage_marketingqualifiedlead_date",
                          "hs_last_sales_activity_date", 30)
    if res is None:
        return _na("mql_date / last_activity_date column missing")
    sub, bad = res
    if len(sub) == 0:
        return _na("no MQL contacts with both an MQL date and an activity date")
    return _ok(len(sub), int(bad.sum()), rows=sub.index[bad], frame=sub)


def gr125_sal_to_sql_elapsed(frames, today):
    """GR-125: SQL date more than 30 days after SAL date.

    A lead the rep accepted and then took a month to qualify. The dates are
    both recorded, so nothing here is inferred - only the 30-day window is
    Gohvio's opinion, which is why this is a `policy` rule and not a
    deterministic one.
    """
    df = frames.get("Contact", frames.get("Lead", frames.get("All")))
    if df is None or len(df) == 0:
        return _na("no Contact / Lead records")
    res = _gap_violations(df, "sal_date", "sql_date", 30)
    if res is None:
        return _na("sal_date / sql_date column not in dataset")
    sub, bad = res
    if len(sub) == 0:
        return _na("no records carrying both a SAL date and an SQL date")
    return _ok(len(sub), int(bad.sum()), rows=sub.index[bad], frame=sub)


def gr126_mql_to_sal_elapsed(frames, today):
    """GR-126: SAL date more than 30 days after MQL date.

    The handoff half of GR-125. Marketing qualified the lead and it took a
    month for sales to accept it, which is the gap that makes MQL volume look
    healthy while pipeline does not move.
    """
    df = frames.get("Contact", frames.get("Lead", frames.get("All")))
    if df is None or len(df) == 0:
        return _na("no Contact / Lead records")
    res = _gap_violations(df, "hs_lifecyclestage_marketingqualifiedlead_date",
                          "sal_date", 30)
    if res is None:
        return _na("mql_date / sal_date column not in dataset")
    sub, bad = res
    if len(sub) == 0:
        return _na("no records carrying both an MQL date and a SAL date")
    return _ok(len(sub), int(bad.sum()), rows=sub.index[bad], frame=sub)


def gr140_csm_assigned(frames, today): return _na("csm_owner not in dataset")
def gr141_renewal_date(frames, today): return _na("renewal_date not in dataset")
def gr006_stage_regression(frames, today): return _na("stage-history not in dataset")
def gr021_open_closedate_future(frames, today): return _na("closedate not in dataset")
def gr085_utm_matches_campaign(frames, today): return _na("UTM/Campaign data not in dataset")
def gr101_country_iso2(frames, today): return _na("country not in dataset")
def gr080_campaign_parent(frames, today): return _na("no Campaign records")
def gr189_bot_fill(frames, today): return _na("form-fill signature data not in dataset")


# ── Configuration-required (always INCONCLUSIVE without customer config) ─────

def gr123_closed_lost_reason(frames, today):
    """GR-123: closed_lost has a reason. Customer-defined enum NOT supplied,
    but as a baseline we can still check the field is non-empty on
    closed_lost deals.
    """
    df = _opportunity_frame(frames)
    if df is None or len(df) == 0:
        return _na("no Opportunity records")
    stage = resolve_col(df, "opportunity_stage") or resolve_col(df, "dealstage")
    reason = resolve_col(df, "closed_lost_reason")
    if not (stage and reason):
        return _inc("closed_lost_reason column absent or customer enum not defined")
    lost = df[df[stage].apply(is_closed_lost)]
    if len(lost) == 0:
        return _na("no closed_lost deals")
    bad = lost[reason].isna() | (lost[reason].astype(str).str.strip() == "")
    return _ok(len(lost), int(bad.sum()), rows=lost.index[bad], frame=lost)


def gr180_icp_fit(frames, today): return _inc("customer.icp_criteria not defined")
def gr047_touch_definition(frames, today): return _inc("customer.touch_definition not on file")
def gr043_touch_lookback(frames, today): return _inc("customer.lookback_window_days not set")


# ─── GR-300 block: sales pipeline integrity (2026-08-30) ─────────────────────
#
# Spec: 02 Product/Guardrails/2026-08-30-sales-pipeline-rules/
#       01-SALES-PIPELINE-RULE-SPEC.md
#
# Every rule here returns NOT_APPLICABLE when the columns it needs are absent,
# never a silent pass. A rule that quietly succeeds on data it could not read is
# worse than no rule at all.


def gr300_closed_won_has_booked_arr(frames, today):
    """GR-300: closed-won opportunities must carry booked ARR > 0."""
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    arr = resolve_col(df, "booked_arr") or resolve_col(df, "arr")
    if not (stage and arr):
        return _na("stage / booked ARR column absent")
    won = df[df[stage].apply(is_closed_won)]
    if len(won) == 0:
        return _na("no closed-won deals")
    values = to_amounts(won[arr])
    bad = values.isna() | (values <= 0)
    return _ok(len(won), int(bad.sum()),
               f"checked booked ARR on {len(won)} closed-won deal(s) using column '{arr}'", rows=won.index[bad], frame=won)


def gr301_arr_not_negative(frames, today):
    """GR-301: no opportunity may carry negative ARR.

    Downgrades and churn belong on the original opportunity as an adjustment.
    Booking them as negative-value opportunities silently subtracts from
    pipeline totals.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    arr = resolve_col(df, "arr") or resolve_col(df, "booked_arr")
    if arr is None:
        return _na("ARR column absent")
    values = to_amounts(df[arr])
    scored = values.notna()
    if not scored.any():
        return _na(f"column '{arr}' holds no numeric values")
    bad = scored & (values < 0)
    return _ok(int(scored.sum()), int(bad.sum()),
               f"checked {int(scored.sum())} numeric ARR value(s) in column '{arr}'",
               rows=df.index[bad], frame=df)


def gr302_active_deal_has_stage(frames, today):
    """GR-302: an open opportunity with money on it must have a stage.

    Scoped to deals with amount > 0 because a stageless zero-value row is
    usually an import artefact, not a deal missing from the forecast.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    amt = resolve_col(df, "amount")
    if not (stage and amt):
        return _na("stage / amount column absent")
    amounts = to_amounts(df[amt])
    blank_stage = _is_blank(df[stage])
    # A blank stage cannot be closed, so "not closed" is blank OR not-closed.
    not_closed = blank_stage | ~df[stage].apply(is_closed)
    active = not_closed & amounts.notna() & (amounts > 0)
    if not active.any():
        return _na("no open deals with a positive amount")
    bad = active & blank_stage
    return _ok(int(active.sum()), int(bad.sum()),
               f"{int(active.sum())} open deal(s) with amount > 0",
               rows=df.index[bad], frame=df)


def gr303_closed_won_integrity(frames, today):
    """GR-303: a closed-won deal must have the records that make it real.

    Close date in the past, an amount, an account, a primary contact and a
    contract start date. Only the components actually present in the dataset
    are checked, and the note names them - a deal is not penalised for a field
    the export never contained.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    if stage is None:
        return _na("stage column absent")
    won = df[df[stage].apply(is_closed_won)].copy()
    if len(won) == 0:
        return _na("no closed-won deals")

    checks: Dict[str, pd.Series] = {}

    close_col = resolve_col(df, "closedate")
    if close_col is not None:
        cd = pd.to_datetime(won[close_col], errors="coerce", utc=True).dt.tz_localize(None)
        checks["close date in the future or missing"] = cd.isna() | (cd > pd.Timestamp(today))

    amt_col = resolve_col(df, "amount")
    if amt_col is not None:
        amounts = to_amounts(won[amt_col])
        checks["amount missing or zero"] = amounts.isna() | (amounts <= 0)

    co_col = resolve_col(df, "associated_company") or resolve_col(df, "company")
    if co_col is not None:
        checks["no account"] = _is_blank(won[co_col])

    ct_col = resolve_col(df, "associated_contacts")
    if ct_col is not None:
        checks["no primary contact"] = _is_blank(won[ct_col])

    cs_col = resolve_col(df, "contract_start_date")
    if cs_col is not None:
        checks["no contract start date"] = _is_blank(won[cs_col])

    if not checks:
        return _na("none of the closed-won integrity fields are in this dataset")

    bad = pd.Series(False, index=won.index)
    for mask in checks.values():
        bad = bad | mask
    return _ok(len(won), int(bad.sum()),
               "checked: " + "; ".join(checks.keys()), rows=won.index[bad], frame=won)


def gr304_zombie_deal(frames, today):
    """GR-304: early-stage deal older than 90 days with no stage movement in 45.

    Needs both an age and a time-in-stage signal. Where the dataset has no
    stage-change date the time-in-stage half is approximated from the created
    date, and the note says so.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    created = resolve_col(df, "created_date")
    if not (stage and created):
        return _na("stage / created date column absent")

    ranks = df[stage].apply(stage_rank)
    early = ranks.notna() & (ranks <= RANK_EARLY_MAX)
    if not early.any():
        return _na("no deals in a recognised early stage")

    sub = df[early].copy()
    created_dt = pd.to_datetime(sub[created], errors="coerce", utc=True).dt.tz_localize(None)
    age = (pd.Timestamp(today) - created_dt).dt.days

    in_stage, exact = _days_in_stage(sub, today)
    if in_stage is None:
        return _na("no stage-change or created date to measure stage movement")

    bad = (age.notna() & (age > 90)) & (in_stage.notna() & (in_stage > 45))
    mode = "exact (stage-change date present)" if exact else \
        "approximate (no stage-change date; inferred from created date)"
    return _ok(len(sub), int(bad.sum()),
               f"{len(sub)} early-stage deal(s); stage movement measured {mode}", rows=sub.index[bad], frame=sub)


def gr305_stage_aging(frames, today):
    """GR-305: a deal has sat in one stage past that stage's benchmark.

    Benchmarks are Gohvio defaults. Where the customer's own median duration for
    a stage can be computed from this dataset, the note quotes it too - "72 days
    in Discovery, your median is 18" persuades where "72 exceeds 30" does not.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    if stage is None:
        return _na("stage column absent")

    canon = df[stage].apply(canonical_stage)
    open_known = canon.notna()
    if not open_known.any():
        return _na("no open deals in a recognised stage")

    sub = df[open_known].copy()
    sub_stage = canon[open_known]
    in_stage, exact = _days_in_stage(sub, today)
    if in_stage is None:
        return _na("no stage-change or created date to measure stage duration")

    benchmark = sub_stage.map(STAGE_BENCHMARK_DAYS)
    bad = in_stage.notna() & benchmark.notna() & (in_stage > benchmark)

    # Customer's own medians, where there is enough data to be worth quoting.
    medians = {}
    for name, grp in in_stage.groupby(sub_stage):
        vals = grp.dropna()
        if len(vals) >= 5:
            medians[name] = int(vals.median())
    mode = "exact" if exact else "approximate (inferred from created date)"
    note = f"stage duration measured {mode}"
    if medians:
        note += "; your medians: " + ", ".join(
            f"{k} {v}d (benchmark {STAGE_BENCHMARK_DAYS[k]}d)" for k, v in sorted(medians.items())
        )
    return _ok(len(sub), int(bad.sum()), note, rows=sub.index[bad], frame=sub)


def gr306_late_stage_activity(frames, today):
    """GR-306: proposal-or-later deals need activity inside 14 days.

    A logged next step counts as a supporting signal even when the activity date
    is stale, because a next step is an explicit statement that the deal is live.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    act = resolve_col(df, "hs_last_sales_activity_date")
    if not (stage and act):
        return _na("stage / last activity column absent")

    ranks = df[stage].apply(stage_rank)
    late = ranks.notna() & (ranks >= RANK_LATE_MIN) & (ranks < CLOSED_RANK)
    if not late.any():
        return _na("no open deals at proposal or later")

    sub = df[late].copy()
    act_dt = pd.to_datetime(sub[act], errors="coerce", utc=True).dt.tz_localize(None)
    gap = (pd.Timestamp(today) - act_dt).dt.days
    silent = gap.isna() | (gap > 14)

    ns_col = resolve_col(df, "next_step")
    if ns_col is not None:
        silent = silent & _is_blank(sub[ns_col])
        note = f"{len(sub)} late-stage deal(s); a logged next step counts as activity"
    else:
        note = f"{len(sub)} late-stage deal(s); no next-step column in this dataset"
    return _ok(len(sub), int(silent.sum()), note, rows=sub.index[silent], frame=sub)


def gr307_forecast_credibility(frames, today):
    """GR-307: a deal closing within 7 days at negotiation-or-later with nothing behind it.

    Supporting signals are recent activity, a next step, and a primary contact.
    A deal is flagged only when every signal present in the dataset is absent -
    this is the deal that misses the quarter, so the bar for flagging is high.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    close_col = resolve_col(df, "closedate")
    if not (stage and close_col):
        return _na("stage / close date column absent")

    ranks = df[stage].apply(stage_rank)
    cd = pd.to_datetime(df[close_col], errors="coerce", utc=True).dt.tz_localize(None)
    days_out = (cd - pd.Timestamp(today)).dt.days
    imminent = (
        ranks.notna() & (ranks >= STAGE_RANK["negotiation"]) & (ranks < CLOSED_RANK)
        & days_out.notna() & (days_out >= 0) & (days_out <= 7)
    )
    if not imminent.any():
        return _na("no open deals at negotiation or later closing within 7 days")

    sub = df[imminent].copy()
    signals: Dict[str, pd.Series] = {}

    act = resolve_col(df, "hs_last_sales_activity_date")
    if act is not None:
        act_dt = pd.to_datetime(sub[act], errors="coerce", utc=True).dt.tz_localize(None)
        gap = (pd.Timestamp(today) - act_dt).dt.days
        signals["recent activity"] = gap.notna() & (gap <= 14)

    ns = resolve_col(df, "next_step")
    if ns is not None:
        signals["next step"] = ~_is_blank(sub[ns])

    ct = resolve_col(df, "associated_contacts")
    if ct is not None:
        signals["primary contact"] = ~_is_blank(sub[ct])

    if not signals:
        return _na("no supporting-signal columns (activity, next step, contact) in this dataset")

    has_any = pd.Series(False, index=sub.index)
    for mask in signals.values():
        has_any = has_any | mask
    return _ok(len(sub), int((~has_any).sum()),
               f"{len(sub)} deal(s) closing within 7 days; signals checked: "
               + ", ".join(signals.keys()), rows=sub.index[~has_any], frame=sub)


def gr308_invalid_stage_transition(frames, today):
    """GR-308: current stage is unreachable from the previous stage.

    A flat opportunity export shows only the stage a deal is in now, so this
    cannot run on file uploads at all. The live Salesforce path reads
    OpportunityHistory. Returning NOT_APPLICABLE here is the honest answer -
    guessing a transition from a single stage value would invent findings.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    prev = resolve_col(df, "previous_stage")
    if prev is None:
        return _na(
            "stage history is not present in a file upload - connect Salesforce "
            "to evaluate stage transitions"
        )
    stage = _stage_col(df)
    if stage is None:
        return _na("stage column absent")

    cur_rank = df[stage].apply(stage_rank)
    prev_rank = df[prev].apply(stage_rank)
    known = cur_rank.notna() & prev_rank.notna()
    if not known.any():
        return _na("no rows with a recognised current and previous stage")

    sub_cur = cur_rank[known]
    sub_prev = prev_rank[known]
    # Legal: advance exactly one rung, or stay put. Anything else - skipping a
    # stage forward, or moving backwards - violates the progression.
    step = sub_cur - sub_prev
    bad = (step < 0) | (step > 1)
    return _ok(int(known.sum()), int(bad.sum()),
               "one rung forward or no movement is legal; skips and reversals are not",
               rows=sub_cur.index[bad], frame=df)


def gr309_stage_definition_violation(frames, today):
    """GR-309: a deal is in a stage whose own entry criteria it does not meet.

    From qualification onwards a deal should have an owner, an amount, an
    account and a contact, and must not still be marked Unqualified. Only the
    criteria present in the dataset are enforced.
    """
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    if stage is None:
        return _na("stage column absent")

    ranks = df[stage].apply(stage_rank)
    qualified = ranks.notna() & (ranks >= STAGE_RANK["qualification"]) & (ranks < CLOSED_RANK)
    if not qualified.any():
        return _na("no open deals at qualification or later")

    sub = df[qualified].copy()
    checks: Dict[str, pd.Series] = {}

    own = resolve_col(df, "hubspot_owner_id")
    if own is not None:
        checks["no owner"] = _is_blank(sub[own])

    amt = resolve_col(df, "amount")
    if amt is not None:
        amounts = to_amounts(sub[amt])
        checks["no amount"] = amounts.isna() | (amounts <= 0)

    co = resolve_col(df, "associated_company") or resolve_col(df, "company")
    if co is not None:
        checks["no account"] = _is_blank(sub[co])

    ct = resolve_col(df, "associated_contacts")
    if ct is not None:
        checks["no contact"] = _is_blank(sub[ct])

    ls = resolve_col(df, "hs_lead_status")
    if ls is not None:
        checks["lead status still Unqualified"] = \
            sub[ls].apply(lambda v: _norm(v) in {"unqualified", "disqualified"})

    if not checks:
        return _na("none of the stage entry-criteria fields are in this dataset")

    bad = pd.Series(False, index=sub.index)
    for mask in checks.values():
        bad = bad | mask
    return _ok(len(sub), int(bad.sum()), "criteria checked: " + "; ".join(checks.keys()), rows=sub.index[bad], frame=sub)


def gr310_proposal_has_quote_signal(frames, today):
    """GR-310: a deal in Proposal needs a quote, a proposal date or a next step."""
    df = _opportunity_frame(frames)
    if df is None:
        return _na("no Opportunity records")
    stage = _stage_col(df)
    if stage is None:
        return _na("stage column absent")

    in_proposal = df[stage].apply(lambda v: canonical_stage(v) == "proposal")
    if not in_proposal.any():
        return _na("no deals in the Proposal stage")

    sub = df[in_proposal].copy()
    signals: Dict[str, pd.Series] = {}
    for logical, label in (("quote_sent_date", "quote"),
                           ("proposal_date", "proposal date"),
                           ("next_step", "next step")):
        col = resolve_col(df, logical)
        if col is not None:
            signals[label] = ~_is_blank(sub[col])

    if not signals:
        return _na("no quote, proposal-date or next-step column in this dataset")

    has_any = pd.Series(False, index=sub.index)
    for mask in signals.values():
        has_any = has_any | mask
    return _ok(len(sub), int((~has_any).sum()),
               f"{len(sub)} Proposal-stage deal(s); signals checked: " + ", ".join(signals.keys()), rows=sub.index[~has_any], frame=sub)


def gr314_mql_meets_threshold(frames, today):
    """GR-314: anything tagged MQL must score at least 70."""
    df = frames.get("Contact", frames.get("Lead", frames.get("All")))
    if df is None or len(df) == 0:
        return _na("no Contact records")
    lc = resolve_col(df, "lifecyclestage")
    score = resolve_col(df, "mql_score")
    if not (lc and score):
        return _na("lifecycle stage / MQL score column absent")
    mqls = df[df[lc].apply(is_mql)]
    if len(mqls) == 0:
        return _na("no contacts tagged MQL")
    values = pd.to_numeric(mqls[score], errors="coerce")
    bad = values.isna() | (values < 70)
    return _ok(len(mqls), int(bad.sum()),
               f"{len(mqls)} MQL-tagged contact(s) checked against threshold 70", rows=mqls.index[bad], frame=mqls)


# ── GR-315: stale SQLs (v62.56) ──────────────────────────────────────────────
#
# Emily, 29 Sep 2026: "14 days SQL, call it out."
# Spec: Scoring Framework Part 2, "Default rule: stale SQLs".
#
# An SQL that has not become an opportunity, been recycled or been disqualified
# within 14 days. Exact date maths against a stated rule, so it is `policy`
# (Confidence up to 4 as Gohvio's default, 5 once the customer adopts it), NOT
# `heuristic`: the Part 1 cap of 2 on time-in-stage does not apply, and Part 2
# says so in words.
#
# The boundary is "more than 14 days". An SQL dated exactly 14 days ago is still
# inside the window, same as the SLA rules above ("exactly N days is inside").
# Days are whole calendar days between the SQL date and the scan's `today`,
# both taken as dates, so the time of day an SQL was stamped never moves a
# record across the line.
#
# "Still an SQL" is read from the file, never assumed:
#   * lifecycle stage, when the column exists, must be SQL. Blank is not SQL:
#     a record whose stage we cannot read is not called stale.
#   * a filled opportunity or conversion date means it moved on.
#   * lead status recycled / disqualified / unqualified means someone decided.
# The customer's own window replaces 14: a guardrail of theirs on the SQL date
# supersedes this default in the v2 headline (list_diagnostics.py).
STALE_SQL_DAYS = 14
GR315_NAME = "SQL converted, recycled or disqualified within 14 days"
GR315_FIX = ("Ask each owner to recycle or disqualify these SQLs, and set your own "
             "SQL window as a guardrail.")
_SQL_ONLY_NORMS = {_norm(x) for x in ["salesqualifiedlead", "SQL"]}
_SQL_DECIDED_STATUS = {_norm(x) for x in ["recycled", "disqualified", "unqualified"]}


def _date_only(series: pd.Series) -> pd.Series:
    """Calendar dates, tz-naive, as midnight Timestamps. NaT when unreadable."""
    s = pd.to_datetime(series, errors="coerce", utc=True)
    try:
        s = s.dt.tz_convert(None)
    except (AttributeError, TypeError):
        pass
    return s.dt.normalize()


def gr315_stale_sql(frames, today):
    """GR-315: SQL older than 14 days that is still an SQL."""
    df = frames.get("Contact", frames.get("Lead", frames.get("All")))
    if df is None or len(df) == 0:
        return _na("no Contact / Lead records")
    sql_c = resolve_col(df, "sql_date")
    if sql_c is None:
        return _na("sql_date column not in dataset")
    sql_dt = _date_only(df[sql_c])
    keep = sql_dt.notna()
    ls = resolve_col(df, "lifecyclestage")
    if ls is not None:
        keep &= df[ls].apply(lambda v: _norm(v) in _SQL_ONLY_NORMS)
    st = resolve_col(df, "hs_lead_status")
    if st is not None:
        keep &= ~df[st].apply(lambda v: _norm(v) in _SQL_DECIDED_STATUS)
    for key in ("opportunity_date", "converted_date"):
        c = resolve_col(df, key)
        if c is not None:
            keep &= _date_only(df[c]).isna()
    sub = df[keep]
    if len(sub) == 0:
        return _na("no records still at SQL with an SQL date")
    ref = pd.Timestamp(today.date() if hasattr(today, "date") else today)
    age = (ref - sql_dt[keep]).dt.days
    bad = age > STALE_SQL_DAYS
    return _ok(len(sub), int(bad.sum()),
               f"{len(sub)} SQL(s) checked against a {STALE_SQL_DAYS}-day window",
               rows=sub.index[bad], frame=sub)


# ── Parked: negative revenue adjustments (GR-311 .. GR-313) ──────────────────
#
# No standard CRM field identifies an adjustment or links it to its original
# opportunity. Salesforce has no ParentOpportunityId, and adjustment type is
# always a custom field whose API name differs per org (Adjustment_Type__c,
# Amendment_Reason__c, Rev_Adj_Type__c). These return INCONCLUSIVE, which keeps
# them out of the score denominator - they cost the customer nothing and show up
# as "needs configuration" instead of silently passing. That is also the demand
# signal: if customers keep asking to turn these on, per-org field mapping gets
# prioritised.

_ADJUSTMENT_CONFIG_NOTE = (
    "needs configuration: your org's adjustment field must be mapped before "
    "this can run (no standard CRM field exists)"
)


def gr311_adjustment_has_parent(frames, today):
    """GR-311: negative adjustment with no original opportunity. Parked."""
    return _inc(_ADJUSTMENT_CONFIG_NOTE + " - parent-opportunity field unmapped")


def gr312_adjustment_already_incorporated(frames, today):
    """GR-312: adjustment already folded into the original. Parked."""
    return _inc(_ADJUSTMENT_CONFIG_NOTE + " - adjustment-type field unmapped, and "
                "'already incorporated' must be defined for your org")


def gr313_duplicate_adjustment(frames, today):
    """GR-313: duplicate negative adjustments. Parked.

    The easiest of the three to build once mapping exists - a groupby on
    account + amount + adjustment type + effective period, the same shape as the
    existing GR-108 duplicate-email check.
    """
    return _inc(_ADJUSTMENT_CONFIG_NOTE + " - adjustment-type field unmapped")


# ─── Salesforce-only rules (v61.54) ──────────────────────────────────────────
#
# catalog-salesforce-v1.yaml shipped with v33.0 carrying 15 SF-XXX rules and no
# evaluator for any of them, and nothing in production imported it. These are
# the five whose columns name their own object, so the rule cannot be run
# against the wrong one: IsConverted/ConvertedOpportunityId exist only on Lead,
# IsClosed only on Opportunity, IsDeleted and a Salesforce OwnerId on anything.
#
# The other ten stay INCONCLUSIVE ("no evaluator registered") on purpose. Each
# needs a second object (Lead AND Contact, OpportunityContactRole, Campaign
# members), a cross-tab join, or an object a single-sheet export does not name
# (SF-004 "Contact with no Account" on a Lead export would resolve to
# Lead.Company, which Salesforce requires, and pass forever). A permanent green
# is the one result the SF catalog header forbids, so an honest "not checked"
# beats a guess.
#
# Every lookup goes through _sf_col(), which accepts ONLY the Salesforce
# spellings from field_map. resolve_col() would also offer the HubSpot aliases,
# and "Owner" or "company" matching on a Salesforce file is how a rule ends up
# reading the right-sounding wrong column.

# What a customer reads for each of those ten, in place of the engine's
# "no evaluator registered". One sentence for all ten, because the reason is
# the same shape for each: the rule needs data a single export does not carry.
SF_NOT_CHECKED_NOTE = ("Not checked: this rule needs a second Salesforce object "
                       "or a join across tabs, which one export file does not carry")

_SF_FALSE_TOKENS = {"false", "0", "no", "n", "f"}
_SF_ID_RE = re.compile(r"^[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?$")


def _sf_col(df: pd.DataFrame, logical_name: str) -> Optional[str]:
    """The column holding a Salesforce field, by its Salesforce spellings only."""
    spellings = sfm.salesforce_aliases().get(logical_name, [])
    for c in spellings:
        if c in df.columns:
            return c
    wanted = {_norm_col_name(c) for c in spellings}
    for c in df.columns:
        if _norm_col_name(c) in wanted:
            return c
    return None


def _sf_bool(series: pd.Series) -> pd.Series:
    """True / False / None per cell. A blank is unknown, never False: an
    unknown IsClosed must not make a record count as an open deal."""
    def one(v):
        if v is None or (isinstance(v, float) and pd.isna(v)):
            return None
        if isinstance(v, bool):
            return v
        t = str(v).strip().lower()
        if t in TRUE_TOKENS:
            return True
        if t in _SF_FALSE_TOKENS:
            return False
        return None
    return series.map(one)


def _sf_frame(frames: Dict[str, pd.DataFrame], *objects: str) -> Optional[pd.DataFrame]:
    for key in (*objects, "All"):
        df = frames.get(key)
        if df is not None and len(df) > 0:
            return df
    return None


def sf001_converted_no_opportunity(frames, today):
    """SF-001: IsConverted = true AND ConvertedOpportunityId = null."""
    df = _sf_frame(frames, "Lead")
    if df is None:
        return _na("no Lead records")
    conv, opp = _sf_col(df, "sf_is_converted"), _sf_col(df, "sf_converted_opportunity_id")
    if conv is None or opp is None:
        return _na(f"missing field(s): IsConverted={conv}, ConvertedOpportunityId={opp}")
    converted = _sf_bool(df[conv]) == True  # noqa: E712 - None must stay False
    if int(converted.sum()) == 0:
        return _na("no converted leads")
    bad = converted & _is_blank(df[opp])
    return _ok(int(converted.sum()), int(bad.sum()), rows=df.index[bad], frame=df)


def sf002_queue_owned(frames, today):
    """SF-002: LEFT(OwnerId, 3) = '00G' - owned by a queue, not a person.

    Only rows whose owner cell IS a Salesforce id are checked. A report export
    usually carries the owner's NAME, and a name never starts with 00G, so
    counting those rows would pass every one of them without looking.
    """
    df = _sf_frame(frames, "Lead")
    if df is None:
        return _na("no records")
    col = _sf_col(df, "hubspot_owner_id")
    if col is None:
        return _na("OwnerId column absent")
    ids = df[col].fillna("").astype(str).str.strip()
    is_id = ids.str.match(_SF_ID_RE) & (ids.str.startswith("005") | ids.str.startswith("00G"))
    if int(is_id.sum()) == 0:
        return _na("owner column holds names, not Salesforce ids - queue "
                   "ownership cannot be read from it")
    bad = is_id & ids.str.startswith("00G")
    return _ok(int(is_id.sum()), int(bad.sum()), rows=df.index[bad], frame=df)


def sf006_open_opp_past_close(frames, today):
    """SF-006: IsClosed = false AND CloseDate < TODAY."""
    df = _sf_frame(frames, "Opportunity")
    if df is None:
        return _na("no Opportunity records")
    closed, cd = _sf_col(df, "sf_is_closed"), _sf_col(df, "closedate")
    if closed is None or cd is None:
        return _na(f"missing field(s): IsClosed={closed}, CloseDate={cd}")
    is_open = _sf_bool(df[closed]) == False  # noqa: E712 - None must stay False
    if int(is_open.sum()) == 0:
        return _na("no open opportunities")
    dt = pd.to_datetime(df[cd], errors="coerce")
    bad = is_open & dt.notna() & (dt < pd.Timestamp(today.date()))
    return _ok(int(is_open.sum()), int(bad.sum()), rows=df.index[bad], frame=df)


def sf011_open_opp_no_amount(frames, today):
    """SF-011: IsClosed = false AND (Amount IS NULL OR Amount = 0)."""
    df = _sf_frame(frames, "Opportunity")
    if df is None:
        return _na("no Opportunity records")
    closed, amt = _sf_col(df, "sf_is_closed"), _sf_col(df, "amount")
    if closed is None or amt is None:
        return _na(f"missing field(s): IsClosed={closed}, Amount={amt}")
    is_open = _sf_bool(df[closed]) == False  # noqa: E712 - None must stay False
    if int(is_open.sum()) == 0:
        return _na("no open opportunities")
    amounts = to_amounts(df[amt])
    bad = is_open & (amounts.isna() | (amounts == 0))
    return _ok(int(is_open.sum()), int(bad.sum()), rows=df.index[bad], frame=df)


def sf015_deleted_rows_present(frames, today):
    """SF-015: IsDeleted = true for any row - the export included the recycle bin."""
    # A single-object export stays the frame it arrived as, so it keeps the
    # sheet-row offset in its attrs; a split workbook is reassembled on its
    # original labels (no ignore_index), so every label still means one row.
    all_df = _all_records(frames)
    if len(all_df) == 0:
        return _na("no records")
    col = _sf_col(all_df, "sf_is_deleted")
    if col is None:
        return _na("IsDeleted column absent")
    bad = _sf_bool(all_df[col]) == True  # noqa: E712 - None must stay False
    return _ok(len(all_df), int(bad.sum()), rows=all_df.index[bad], frame=all_df)


SF_EVALUATORS: Dict[str, Callable] = {
    "SF-001": sf001_converted_no_opportunity,
    "SF-002": sf002_queue_owned,
    "SF-006": sf006_open_opp_past_close,
    "SF-011": sf011_open_opp_no_amount,
    "SF-015": sf015_deleted_rows_present,
}


# ─── Quality dimension per rule (v37.11) ─────────────────────────────────────
#
# Until v37.11 the four dimension numbers shown in the UI (completeness,
# uniqueness, consistency, logic) came from quality/detection.py's legacy
# dimensional_v7_02 maths, while the headline score came from this catalog.
# Two different engines, rendered side by side, never reconciled. On the MQL
# demo file that produced "uniqueness 100" next to a catalog rule reporting 56
# rows sharing an email - the panel contradicting the headline on the same
# file, which is exactly what it looked like: broken.
#
# Every catalog rule now declares which dimension it belongs to, so each
# dimension score is the same weighted average as the headline, computed over
# a subset of the same rules. The headline is therefore the weight-weighted
# average of the four dimensions by construction, and they cannot disagree.
#
#   completeness - a value that should be there is missing
#   uniqueness   - the same real-world thing appears more than once
#   consistency  - the value is present but not in the agreed shape or vocabulary
#   logic        - the values are individually fine but contradict each other,
#                  a threshold, or the calendar
RULE_DIMENSIONS: Dict[str, str] = {
    # ── completeness ─────────────────────────────────────────────────────────
    "GR-001": "completeness",   # lifecycle stage required
    "GR-002": "completeness",   # stage set but no stage timestamp
    "GR-020": "completeness",   # open deal with no amount
    "GR-025": "completeness",   # ARR/MRR not populated
    "GR-026": "completeness",   # closed won with no associated contact
    "GR-027": "completeness",   # closed won with no associated company
    "GR-040": "completeness",   # first-touch source empty
    "GR-042": "completeness",   # last-touch source empty
    "GR-080": "completeness",   # campaign has no parent program
    "GR-105": "completeness",   # contact not associated with a company
    "GR-140": "completeness",   # customer has no CSM
    "GR-141": "completeness",   # closed won with no renewal date
    "GR-300": "completeness",   # closed won with no booked ARR
    "GR-302": "completeness",   # active opportunity with no stage
    "GR-309": "completeness",   # stage requires owner/amount/account
    "GR-310": "completeness",   # proposal stage with no quote signal
    # ── uniqueness ───────────────────────────────────────────────────────────
    "GR-087": "uniqueness",     # duplicate campaign names
    "GR-108": "uniqueness",     # duplicate primary email
    "GR-313": "uniqueness",     # duplicate adjustment
    # ── consistency ──────────────────────────────────────────────────────────
    "GR-006": "consistency",    # stage moved backwards
    "GR-085": "consistency",    # UTM does not match a CRM campaign
    "GR-100": "consistency",    # email present but not a valid address
    "GR-101": "consistency",    # country not ISO-2
    "GR-103": "consistency",    # lifecycle stage outside the enum
    "GR-308": "consistency",    # stage transition not reachable
    # ── logic ────────────────────────────────────────────────────────────────
    "GR-005": "logic",          # SAL SLA breach
    "GR-021": "logic",          # open deal with a close date in the past
    "GR-022": "logic",          # closed won with a close date in the future
    "GR-109": "logic",          # owner does not resolve to an active user
    "GR-120": "logic",          # owner not assigned within SLA
    "GR-121": "logic",          # no first contact attempt within SLA
    "GR-124": "logic",          # first activity >30 days after the MQL date
    "GR-125": "logic",          # SQL >30 days after SAL
    "GR-126": "logic",          # SAL >30 days after MQL
    "GR-123": "logic",          # closed lost with no reason
    "GR-127": "logic",          # deal owned by an inactive user
    "GR-129": "logic",          # activity gap on an open deal
    "GR-185": "logic",          # marketing sent to an opted-out contact
    "GR-186": "logic",          # hard bounce not suppressed
    "GR-189": "logic",          # bot fill
    "GR-301": "logic",          # negative ARR
    "GR-303": "logic",          # closed won integrity
    "GR-304": "logic",          # zombie deal
    "GR-305": "logic",          # stage aging anomaly
    "GR-306": "logic",          # late stage with no activity
    "GR-307": "logic",          # imminent close date with no signal
    "GR-314": "logic",          # MQL below the qualifying score
    "GR-315": "logic",          # SQL not moved on within 14 days (v62.56)
    "GR-311": "logic",          # adjustment has no parent
    "GR-312": "logic",          # adjustment already incorporated
    # Configuration-required rules that never reach EVALUATED still need a
    # bucket so the rollup does not silently drop them from the count.
    "GR-043": "logic",
    "GR-047": "logic",
    "GR-180": "logic",
    # v61.54 - the Salesforce rules that have an evaluator. The rest fall back
    # to "logic" like any unlisted rule, and never reach EVALUATED anyway.
    "SF-001": "logic",          # converted lead with no opportunity
    "SF-002": "logic",          # owned by a queue, not a person
    "SF-006": "logic",          # open opportunity past its close date
    "SF-011": "completeness",   # open opportunity with no amount
    "SF-015": "consistency",    # recycle-bin rows in the export
}

DIMENSIONS = ("completeness", "uniqueness", "consistency", "logic")


# ─── Rule registry ───────────────────────────────────────────────────────────

EVALUATORS: Dict[str, Callable] = {
    "GR-100": gr100_email_valid,
    "GR-185": gr185_optout_respected,
    "GR-001": gr001_lifecycle_required,
    "GR-002": gr002_lifecycle_timestamp_when_set,
    "GR-005": gr005_sal_sla_breach,
    "GR-020": gr020_open_deals_have_amount,
    "GR-026": gr026_closed_won_has_contact,
    "GR-027": gr027_closed_won_has_company,
    "GR-040": gr040_first_touch_source,
    "GR-103": gr103_lifecycle_enum,
    "GR-105": gr105_contact_has_company,
    "GR-108": gr108_no_duplicate_email,
    "GR-109": gr109_owner_active,
    "GR-120": gr120_owner_sla_after_mql,
    "GR-121": gr121_first_contact_attempt,
    # v43.0 - timeframe rules: one date column against another, plus a window.
    "GR-124": gr124_activity_gap_after_mql,
    "GR-125": gr125_sal_to_sql_elapsed,
    "GR-126": gr126_mql_to_sal_elapsed,
    "GR-025": gr025_arr_for_saas,
    "GR-022": gr022_closed_won_closedate_past,
    "GR-042": gr042_last_touch_source,
    "GR-087": gr087_no_duplicate_campaigns,
    "GR-186": gr186_hard_bounce_suppression,
    "GR-127": gr127_no_deals_inactive_owner,
    "GR-129": gr129_activity_gap_open,
    "GR-140": gr140_csm_assigned,
    "GR-141": gr141_renewal_date,
    "GR-006": gr006_stage_regression,
    "GR-021": gr021_open_closedate_future,
    "GR-085": gr085_utm_matches_campaign,
    "GR-101": gr101_country_iso2,
    "GR-080": gr080_campaign_parent,
    "GR-189": gr189_bot_fill,
    # Configuration_required
    "GR-123": gr123_closed_lost_reason,
    "GR-180": gr180_icp_fit,
    "GR-047": gr047_touch_definition,
    "GR-043": gr043_touch_lookback,
    # GR-300 block - sales pipeline integrity (2026-08-30)
    "GR-300": gr300_closed_won_has_booked_arr,
    "GR-301": gr301_arr_not_negative,
    "GR-302": gr302_active_deal_has_stage,
    "GR-303": gr303_closed_won_integrity,
    "GR-304": gr304_zombie_deal,
    "GR-305": gr305_stage_aging,
    "GR-306": gr306_late_stage_activity,
    "GR-307": gr307_forecast_credibility,
    "GR-308": gr308_invalid_stage_transition,
    "GR-309": gr309_stage_definition_violation,
    "GR-310": gr310_proposal_has_quote_signal,
    "GR-314": gr314_mql_meets_threshold,
    # v62.56 - Part 2 default: stale SQLs, 14 days.
    "GR-315": gr315_stale_sql,
    # Parked - INCONCLUSIVE until per-org adjustment fields are mapped
    "GR-311": gr311_adjustment_has_parent,
    "GR-312": gr312_adjustment_already_incorporated,
    "GR-313": gr313_duplicate_adjustment,
}


# ─── Catalog loader ──────────────────────────────────────────────────────────

def load_catalog(catalog_yaml_path: str | Path) -> Dict[str, Any]:
    with open(catalog_yaml_path) as f:
        return yaml.safe_load(f)


# ─── Main evaluator ──────────────────────────────────────────────────────────

def evaluate_catalog(
    df: pd.DataFrame,
    catalog_yaml_path: str | Path,
    today: Optional[datetime] = None,
    salesforce: Optional[bool] = None,
) -> CatalogScoreResult:
    """Evaluate all catalog rules against df, returning a CatalogScoreResult.

    Parameters
    ----------
    df : pandas DataFrame
        Either a consolidated workbook (with a `record_type` column splitting
        Contact/Opportunity/Lead) or a single-type frame.
    catalog_yaml_path : path-like
        Path to catalog-v1.yaml.
    today : datetime, optional
        Reference 'now' for time-based rules. Defaults to datetime.utcnow().
    salesforce : bool, optional
        v61.54. None (the default) asks salesforce_mapping.looks_like_salesforce
        about the headers. True/False forces it, for tests.

    Returns
    -------
    CatalogScoreResult
    """
    # v61.54 - this is the one production doorway to the CRM catalog (upload,
    # scan, and the partner push all reach it through
    # quality_detector.calculate_quality_score), so the Salesforce wiring lives
    # here rather than at each caller. A Salesforce-shaped file gets:
    #   1. its field_map spellings, scoped to this call only (_SCOPED_ALIASES),
    #      so the GR-XXX rules resolve against Salesforce headers, and
    #   2. the SF-XXX rules from catalog-salesforce-v1.yaml, run through the
    #      same _eval_one and the same risk_score rollup as every GR rule.
    # Before this, a Salesforce export scored against HubSpot field names only.
    if salesforce is None:
        try:
            salesforce = sfm.looks_like_salesforce(df.columns)
        except Exception:
            salesforce = False
    token = _SCOPED_ALIASES.set(sfm.salesforce_aliases()) if salesforce else None
    try:
        return _evaluate_catalog(df, catalog_yaml_path, today, bool(salesforce))
    finally:
        if token is not None:
            _SCOPED_ALIASES.reset(token)


def _evaluate_catalog(
    df: pd.DataFrame,
    catalog_yaml_path: str | Path,
    today: Optional[datetime],
    salesforce: bool,
) -> CatalogScoreResult:
    if today is None:
        today = datetime.utcnow()

    catalog = load_catalog(catalog_yaml_path)
    frames = split_by_record_type(df)
    record_counts = {k: len(v) for k, v in frames.items()}

    # Walk the templates AND configuration_required sections
    templates = catalog.get("templates", [])
    config_required = catalog.get("configuration_required", [])

    per_rule: List[RuleResult] = []
    findings: List[rs.Finding] = []
    earned_total = 0.0
    weight_total = 0.0
    n_eval = n_na = n_inc = 0

    def _eval_one(template: Dict[str, Any], default_severity_override: Optional[str] = None):
        nonlocal earned_total, weight_total, n_eval, n_na, n_inc
        rule_id = template["id"]
        severity = template.get("severity") or default_severity_override or "MEDIUM"
        weight = SEVERITY_WEIGHTS.get(severity, 0)

        evaluator = EVALUATORS.get(rule_id) or SF_EVALUATORS.get(rule_id)
        if is_default_off(template):
            # v61.54 - never call the evaluator. See is_default_off().
            result = _na(DEFAULT_OFF_NOTE)
        elif evaluator is None and rule_id.startswith("SF-"):
            result = _inc(SF_NOT_CHECKED_NOTE)
        elif evaluator is None:
            result = _inc(f"no evaluator registered for {rule_id}")
        else:
            try:
                result = evaluator(frames, today)
            except Exception as e:
                result = _inc(f"evaluator error: {e}")

        status = result["status"]
        checked = int(result["checked"])
        violations = int(result["violations"])
        note = result.get("note") or ""

        meta = _risk_meta(template)
        if status == "EVALUATED" and meta is None:
            # Unscoreable, so not scored. Never defaulted.
            status = "INCONCLUSIVE"
            note = (f"no risk metadata on {rule_id} - cannot compute a Business "
                    f"Risk Score, so this rule is reported INCONCLUSIVE"
                    + (f" ({note})" if note else ""))

        # RETIRED density signal. Feeds nothing customer-facing.
        v_rate = (violations / checked) if checked > 0 else 0.0
        rule_score = max(0.0, 1.0 - TOLERANCE_COEFFICIENT * v_rate)
        earned = weight * rule_score if status == "EVALUATED" else 0.0

        finding: Optional[rs.Finding] = None
        if status == "EVALUATED" and meta is not None and violations > 0:
            frame = result.get("frame")
            rows = result.get("rows")
            conf_class = meta["confidence_class"]

            exposure = rs.compute_exposure(frame, rows, linked_frames=frames)
            spread = rs.spread_from_frame(frame, rows)
            blast = rs.compute_blast_radius(violations, **spread)

            finding = rs.score_finding(
                rule_id=rule_id,
                name=template.get("name", ""),
                business_impact=meta["business_impact"],
                base_confidence=meta["base_confidence"],
                records_affected=violations,
                records_checked=checked,
                exposure=exposure,
                blast=blast,
                exposure_kind=meta["exposure_kind"],
                floor_class=meta["floor_class"],
                deterministic=(conf_class == "deterministic"),
                heuristic=(conf_class == "heuristic"),
                customer_confirmed=meta["customer_confirmed"],
                affects_exec_reporting=meta["affects_exec_reporting"],
                affected_rows=rows,
                record_ids=_record_ids_for(frame, rows),
                # v40.11 - `frame` is whatever frame the evaluator's labels
                # belong to. If it built its own with ignore_index=True the
                # attrs are gone, sheet_offset_for returns None, and the
                # finding publishes no row numbers rather than wrong ones.
                sheet_offset=rs.sheet_offset_for(frame),
                failure_mode=template.get("failure_mode", ""),
                suggested_fix=template.get("suggested_fix", ""),
                object_type=str(template.get("object_type", "")),
                department=str(template.get("department", "")),
                dimension=RULE_DIMENSIONS.get(rule_id, "logic"),
                note=note,
            )
            # v47.0 - carried so the report can tell the customer what this
            # default reads and what it asks, which is everything they need to
            # decide whether to write it as a guardrail of their own. Set after
            # construction rather than through score_finding(), which scores a
            # finding and has no business knowing about catalog templates.
            _fields = template.get("field", [])
            finding.reads_columns = (
                [str(c) for c in _fields] if isinstance(_fields, list)
                else [str(_fields)] if _fields else []
            )
            finding.rule_logic = str(template.get("rule_logic", "") or "")
            findings.append(finding)

        if status == "EVALUATED":
            earned_total += earned
            weight_total += weight
            n_eval += 1
        elif status == "NOT_APPLICABLE":
            n_na += 1
        else:
            n_inc += 1

        per_rule.append(RuleResult(
            rule_id=rule_id,
            name=template.get("name", ""),
            severity=severity,
            weight=weight,
            object_type=str(template.get("object_type", "")),
            department=str(template.get("department", "")),
            status=status,
            records_checked=checked,
            violations=violations,
            violation_rate=round(v_rate, 4),
            rule_score=round(rule_score, 4),
            earned=round(earned, 4),
            failure_mode=template.get("failure_mode", ""),
            suggested_fix=template.get("suggested_fix", ""),
            note=note,
            dimension=RULE_DIMENSIONS.get(rule_id, "logic"),
            risk=finding.to_dict() if finding is not None else None,
        ))

    for t in templates:
        _eval_one(t)

    # configuration_required has no severity in the YAML, so default HIGH
    # (these are typically conditional escalations).
    for t in config_required:
        if t["id"] in EVALUATORS:
            _eval_one(t, default_severity_override="HIGH")

    # v61.54 - every SF-XXX template is walked, including the ten without an
    # evaluator: they land INCONCLUSIVE with "no evaluator registered", which
    # is visible on the per-rule list. Skipping them would make a Salesforce
    # scan look as if fifteen checks ran when five did.
    if salesforce:
        for t in sfm.salesforce_only_rules():
            _eval_one(t)

    final_score_pct = (earned_total / weight_total * 100.0) if weight_total > 0 else 0.0
    band = score_to_band(final_score_pct)

    # v37.11 - roll the SAME evaluated rules up per dimension. Because every
    # evaluated rule lands in exactly one bucket, SUM(dimension earned) ==
    # earned_total and SUM(dimension weight) == weight_total, so the headline
    # is the weight-weighted average of these four numbers by construction.
    by_dimension: Dict[str, Any] = {}
    for dim in DIMENSIONS:
        rules = [r for r in per_rule if r.dimension == dim and r.status == "EVALUATED"]
        d_earned = sum(r.earned for r in rules)
        d_weight = sum(r.weight for r in rules)
        by_dimension[dim] = {
            "score": round(d_earned / d_weight * 100.0, 1) if d_weight > 0 else None,
            "earned": round(d_earned, 4),
            "weight": round(d_weight, 4),
            "rules_evaluated": len(rules),
            "rule_ids": [r.rule_id for r in rules],
            "worst_rule": (
                min(rules, key=lambda r: r.rule_score).rule_id if rules else None
            ),
        }

    assessment = rs.rollup(
        findings,
        # v40.0 - handing rollup the frame is what lets it read the actual money
        # on each affected row, de-duplicate across rules by row index, and
        # refuse to report more money or more records than this file contains.
        frame=df,
        catalog_version=str(catalog.get("catalog", {}).get("version", "?")),
        evaluated_at=today.isoformat() + "Z",
        rules_not_applicable=n_na,
        rules_inconclusive=n_inc,
    )

    return CatalogScoreResult(
        risk=assessment,
        by_dimension=by_dimension,
        score=round(final_score_pct, 2),
        band=band,
        earned_total=round(earned_total, 4),
        weight_total=round(weight_total, 4),
        rules_evaluated=n_eval,
        rules_not_applicable=n_na,
        rules_inconclusive=n_inc,
        per_rule=per_rule,
        record_counts=record_counts,
        catalog_version=str(catalog.get("catalog", {}).get("version", "?")),
        evaluated_at=today.isoformat() + "Z",
        salesforce_detected=salesforce,
    )


# ─── Pretty-print summary ────────────────────────────────────────────────────

def format_summary(res: CatalogScoreResult) -> str:
    """Business Risk Score summary.

    Deliberately never prints res.score or res.band. Those are retired. See
    the module docstring.
    """
    lines = []
    lines.append(f"Gohvio catalog evaluator - catalog v{res.catalog_version}")
    lines.append(f"Evaluated at: {res.evaluated_at}")
    lines.append(f"Record counts: {res.record_counts}")
    lines.append("")
    lines.append(f"Rules EVALUATED:       {res.rules_evaluated}")
    lines.append(f"Rules NOT_APPLICABLE:  {res.rules_not_applicable}")
    lines.append(f"Rules INCONCLUSIVE:    {res.rules_inconclusive}")
    lines.append("")

    if res.risk is None:
        lines.append("No risk assessment produced.")
        return "\n".join(lines)

    lines.append(rs.format_assessment(res.risk))
    lines.append("")

    skipped = [r for r in res.per_rule if r.status != "EVALUATED"]
    if skipped:
        lines.append("Not scored:")
        for r in skipped:
            lines.append(f"  {r.rule_id:<8} {r.status:<16} {r.name}  ({r.note})")
    return "\n".join(lines)


# ─── CLI ─────────────────────────────────────────────────────────────────────

def _load_workbook_to_df(path: str | Path) -> pd.DataFrame:
    """Load a workbook into a single DataFrame.

    Handles single-sheet files (used as-is) and multi-sheet files (unions
    all sheets, adding a `_source_sheet` column for traceability).
    """
    path = str(path)
    if path.lower().endswith(".csv"):
        return pd.read_csv(path)
    xl = pd.ExcelFile(path)
    if len(xl.sheet_names) == 1:
        return pd.read_excel(xl, sheet_name=xl.sheet_names[0])
    frames = []
    for s in xl.sheet_names:
        sub = pd.read_excel(xl, sheet_name=s)
        sub["_source_sheet"] = s
        frames.append(sub)
    return pd.concat(frames, ignore_index=True)


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(
        description="Evaluate Gohvio's catalog-v1.yaml against a workbook."
    )
    ap.add_argument("workbook", help="Path to .xlsx or .csv to score")
    ap.add_argument("--catalog", default=None,
                    help="Path to catalog-v1.yaml (defaults to bundled location)")
    ap.add_argument("--today", default=None,
                    help="Reference 'today' as YYYY-MM-DD (default = now)")
    ap.add_argument("--json", action="store_true",
                    help="Emit a machine-readable JSON dump alongside the summary")
    args = ap.parse_args()

    catalog_path = args.catalog or str(
        Path(__file__).resolve().parents[3] / "Guardrails" / "catalog-v1.yaml"
    )
    today = datetime.fromisoformat(args.today) if args.today else datetime.utcnow()

    df = _load_workbook_to_df(args.workbook)
    res = evaluate_catalog(df, catalog_path, today=today)
    print(format_summary(res))
    if args.json:
        print("\n" + "=" * 60)
        print("JSON:")
        print(json.dumps(res.to_dict(), indent=2, default=str))
