"""
List diagnostics and the v2.0 company headline.

v62.56 - 29 Sep 2026.

Spec:   02 Product/MVP/lumi-vision-spec.md, "PR 1".
Rules:  02 Product/Scoring Framework/gohvio-business-risk-score-v1.md, Part 2.
Signals: 02 Product/Lumi-Skills/lumi-revops-intelligence/references/list-diagnostics.md

Emily, 29 Sep 2026: "it has to be deterministic and plausible. no
hallucinations." and "do not use %, that can be deceiving. use records."

What this module does, in order:

  1. Decide what kind of list this is, from column NAMES only. Never from the
     values, never from a model.
  2. Run the Bucket B signals from list-diagnostics.md. Each one is a fixed
     pattern or exact date maths, returns the index labels of the rows it caught,
     and is tagged with the revenue metrics it distorts.
  3. Build the headline: Bucket A (dollars that need review, per metric the file
     actually has money for), then Bucket B (records with errors that will distort
     attribution, pipeline, forecast or sales targets). Records and dollars only.

What it deliberately does NOT do:

  * Call a model. Nothing here imports an HTTP client. A test greps for it.
  * Add the four metric figures together. One record can miss both a source and
    an owner; summing would count it twice. Part 2 forbids it.
  * Count a Likely or Possible signal toward the headline. Role addresses,
    personal email, own-domain and competitor addresses go on a separate "may not
    be buyers" line. Lumi never calls a real person or a named company fake.
  * Treat a column that is ABSENT as a column that is blank. Absent is one
    coverage line, stated once, with "is this the full export?". Blank on some
    rows is a record error.
  * Print a percentage. Anywhere. `assert_no_percent` is run on the payload
    before it leaves, and the tripwire test runs it again independently.

Nothing here is written to a table. The headline is computed per request from
the file in the session and the customer's saved rules, the same way the
Business Risk Score is.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

import numpy as np
import pandas as pd

from . import risk_score as rs
from .rules_engine import RuleType as _RuleType, _MATCH_REPORTING
from . import catalog_evaluator as ce
from . import currency as _ccy
from .rules_engine import resolve_column as _resolve_rule_column

HEADLINE_VERSION = "headline-v2.0"

# ─── Metrics ─────────────────────────────────────────────────────────────────
#
# Order is the tie-break when two metrics have the same records or dollars. It
# is fixed so the same file always lists them in the same order.
ATTRIBUTION = "attribution"
PIPELINE = "pipeline"
FORECAST = "forecast"
SALES_TARGETS = "sales_targets"
BOOKINGS = "bookings"

BUCKET_B_METRICS: Tuple[str, ...] = (ATTRIBUTION, PIPELINE, FORECAST, SALES_TARGETS)
BUCKET_A_METRICS: Tuple[str, ...] = (PIPELINE, FORECAST, BOOKINGS)
METRIC_ORDER = {m: i for i, m in enumerate((PIPELINE, FORECAST, BOOKINGS,
                                            ATTRIBUTION, SALES_TARGETS))}
METRIC_LABEL = {
    ATTRIBUTION: "attribution",
    PIPELINE: "pipeline",
    FORECAST: "forecast",
    SALES_TARGETS: "sales targets",
    BOOKINGS: "bookings",
}

# Part 2: "A finding feeds a metric through its Business Impact: 3 -> Pipeline,
# 4 -> Forecast, 5 -> Bookings."
IMPACT_TO_METRIC = {3: PIPELINE, 4: FORECAST, 5: BOOKINGS}

# Part 2: "One finding can feed more than one metric." Impact carries one metric;
# a catalog rule that distorts more than one says so here, by id. Only rules
# whose downstream effect list-diagnostics.md or Part 2 states in words are
# listed. Anything else feeds by impact alone.
CATALOG_RULE_METRICS: Dict[str, Tuple[str, ...]] = {
    # Stale SQLs inflate pipeline coverage, the forecast built on it, and
    # coverage against quota (Part 2, "Default rule: stale SQLs").
    "GR-315": (PIPELINE, FORECAST, SALES_TARGETS),
    # First-touch / last-touch source empty: attribution (list-diagnostics 3).
    "GR-040": (ATTRIBUTION,),
    "GR-042": (ATTRIBUTION,),
    # No lifecycle stage breaks the conversion rates forecasts are built on (6).
    "GR-001": (FORECAST,),
    # Duplicate email: double-counts the funnel and splits attribution (2).
    "GR-108": (PIPELINE, ATTRIBUTION),
    # Contact with no company: account match gap (7).
    "GR-105": (ATTRIBUTION, PIPELINE),
}

# ─── Confidence words ────────────────────────────────────────────────────────
#
# The Business Risk Score's Confidence dimension, in the words list-diagnostics.md
# uses. Only Certain and Strong count toward the headline.
CERTAIN, STRONG, LIKELY, POSSIBLE = "Certain", "Strong", "Likely", "Possible"
COUNTED_CONFIDENCE = frozenset({CERTAIN, STRONG})
# A catalog or customer finding carries a 1-5 confidence. Strong is 3 on that
# scale (the framework's own table), so 3 and above count toward Bucket B.
BUCKET_B_MIN_CONFIDENCE = 3
# Part 2, Bucket A: "Confidence >= 2".
BUCKET_A_MIN_CONFIDENCE = 2

# ─── Column vocabularies ─────────────────────────────────────────────────────
#
# Header spellings, compared after _norm() (lower case, every run of
# non-alphanumerics to one underscore). A vocabulary is a list, not a set, so the
# first spelling present wins and the choice never depends on hash order.
COLS: Dict[str, List[str]] = {
    "email": ["email", "email_address", "work_email", "business_email",
              "primary_email", "e_mail", "contact_email"],
    "first_name": ["first_name", "firstname", "given_name", "first"],
    "last_name": ["last_name", "lastname", "surname", "family_name", "last"],
    "full_name": ["name", "full_name", "contact_name", "lead_name", "attendee_name",
                  "registrant_name"],
    "company": ["company", "company_name", "account", "account_name",
                "organization", "organisation", "organization_name"],
    "source": ["original_source", "hs_analytics_source", "lead_source", "source",
               "utm_source", "first_touch_source", "leadsource",
               "original_source_type"],
    "campaign": ["campaign", "campaign_name", "utm_campaign", "event_name", "event",
                 "form_name", "webinar_name", "webinar"],
    "click_id": ["gclid", "li_fat_id", "fbclid", "click_id"],
    "originator": ["lead_source_type", "originated_by", "created_by_team",
                   "sourced_by", "originated_team", "source_team",
                   "marketing_originated", "sales_originated", "origin_team"],
    "owner": ["owner", "hubspot_owner_id", "owner_id", "contact_owner",
              "lead_owner", "owner_name", "assigned_to", "ownerid",
              "owner_email", "record_owner"],
    "lifecycle": ["lifecyclestage", "lifecycle_stage", "lifecycle"],
    "lead_status": ["hs_lead_status", "lead_status"],
    "mql_date": ["mql_date", "hs_lifecyclestage_marketingqualifiedlead_date",
                 "became_mql_date", "mql_timestamp"],
    "sql_date": ["sql_date", "hs_lifecyclestage_salesqualifiedlead_date",
                 "sales_qualified_date", "sales_qualified_lead_date"],
    # Evidence that someone touched an MQL: an owner assignment or a status
    # change. Without one of these the stale-MQL signal cannot be checked, and
    # it is skipped rather than guessed.
    "mql_touch_date": ["owner_assigned_date", "hubspot_owner_assigneddate",
                       "owner_assigned_at", "lead_status_change_date",
                       "last_status_change_date", "status_changed_date",
                       "hs_lead_status_last_changed"],
    "last_activity": ["last_activity_date", "hs_last_sales_activity_date",
                      "last_activity", "last_contacted", "notes_last_contacted",
                      "last_touch_date"],
    "created": ["create_date", "createdate", "created_date", "created_at",
                "submitted_at", "submit_time", "submission_date",
                "submission_time", "registration_date", "created"],
    "form": ["form_name", "form", "form_id", "ad_group", "adgroup", "ad_group_name",
             "lead_form"],
    "attendance": ["attended", "attendance", "attendance_status",
                   "registration_status", "attended_live", "registered",
                   "attendee_status"],
    "event_marker": ["event_name", "event", "webinar_name", "webinar", "badge",
                     "badge_id", "session", "session_name", "registered",
                     "attended", "attendance", "attendance_status"],
    "ad_marker": ["gclid", "li_fat_id", "fbclid", "click_id", "ad_group",
                  "adgroup", "ad_group_name", "ad_name", "ad_set_name",
                  "lead_form", "form_name"],
    "mql_marker": ["mql_date", "hs_lifecyclestage_marketingqualifiedlead_date",
                   "sql_date", "hs_lifecyclestage_salesqualifiedlead_date",
                   "mql_score", "lead_score", "hubspotscore", "became_mql_date"],
    "lead_marker": ["lifecyclestage", "lifecycle_stage", "hs_lead_status",
                    "lead_status", "original_source", "hs_analytics_source",
                    "lead_source", "owner", "contact_owner", "lead_owner",
                    "hubspot_owner_id", "email", "email_address", "work_email",
                    "business_email"],
    "stage": ["dealstage", "deal_stage", "opportunity_stage", "stage",
              "stagename", "stage_name"],
    # v113.83 - one close-date vocabulary (import_probes reads this too).
    "close_date": ["closedate", "close_date", "expected_close_date", "closing_date",
                   "deal_close_date", "estimated_close_date", "target_close_date"],
    "probability": ["probability", "forecast_category", "forecastcategory",
                    "forecast_category_name", "hs_deal_stage_probability"],
    "bookings_marker": ["closed_won_amount", "closed_won_value", "contract_value",
                        "total_contract_value", "invoice", "invoice_number",
                        "invoice_id", "booking_date", "bookings", "booked_arr",
                        "booking_amount"],
    "phone": ["phone", "phone_number", "mobile", "mobile_phone", "work_phone"],
    "job_title": ["job_title", "jobtitle", "title"],
    # v66.58 - the ID Lumi may quote for a record (duplicate-email groups).
    "record_id": ["contact_id", "lead_id", "record_id", "hs_object_id",
                  "object_id", "deal_id", "opportunity_id", "account_id",
                  "company_id", "vid", "id"],
}


def _norm(name: Any) -> str:
    """'Lead Source' -> 'lead_source'. Case and punctuation carry no meaning."""
    return re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")


def find_cols(df: pd.DataFrame, key: str) -> List[str]:
    """Every column in df matching the vocabulary `key`, in the file's order."""
    wanted = set(COLS[key])
    return [c for c in df.columns if _norm(c) in wanted]


def find_col(df: pd.DataFrame, key: str) -> Optional[str]:
    """The first vocabulary spelling present, in VOCABULARY order.

    Vocabulary order, not file order, so `email` beats `contact_email` whichever
    comes first in the header. Deterministic either way; this way is the one a
    person would pick.
    """
    by_norm: Dict[str, str] = {}
    for c in df.columns:
        by_norm.setdefault(_norm(c), c)
    for spelling in COLS[key]:
        if spelling in by_norm:
            return by_norm[spelling]
    return None


# ─── Value helpers ───────────────────────────────────────────────────────────

_BLANK_TOKENS = frozenset({"", "nan", "none", "null", "nat"})


def is_blank(v: Any) -> bool:
    """None, NaN, empty or whitespace. The pandas spellings of nothing count too.

    "none" and "null" are here because that is how pandas and CSV writers spell a
    missing cell, not because a person typed them. A company literally called
    "None" is caught separately as a junk company, and only there.
    """
    if v is None:
        return True
    if isinstance(v, float) and np.isnan(v):
        return True
    try:
        if pd.isna(v):
            return True
    except (TypeError, ValueError):
        pass
    return str(v).strip().lower() in _BLANK_TOKENS


def _text(v: Any) -> str:
    return "" if is_blank(v) else str(v).strip()


def _lower_collapsed(v: Any) -> str:
    return re.sub(r"\s+", " ", _text(v).lower())


# Email syntax. Deliberately simple and deliberately free of a percent sign,
# because the same pattern is offered to the customer in a proposed guardrail
# and nothing customer-facing on the results screen may contain "%".
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def email_domain(v: Any) -> str:
    t = _text(v).lower()
    if "@" not in t:
        return ""
    return t.rsplit("@", 1)[1]


def email_local(v: Any) -> str:
    t = _text(v).lower()
    if "@" not in t:
        return ""
    return t.rsplit("@", 1)[0]


def _junk_company(v: Any) -> bool:
    """A placeholder company. Read raw, not through is_blank(): a company typed
    as "None" or "n/a" is a junk entry, not a missing cell, and is_blank() would
    swallow "none"."""
    if v is None or (isinstance(v, float) and np.isnan(v)):
        return False
    return re.sub(r"\s+", " ", str(v).strip().lower()) in JUNK_COMPANIES


def email_invalid(v: Any) -> bool:
    """Present and malformed. A BLANK email is not invalid, it is missing."""
    t = _text(v)
    if not t:
        return False
    if not EMAIL_RE.match(t):
        return True
    dom = email_domain(t)
    return "." not in dom or dom.startswith(".") or dom.endswith(".") or ".." in dom


# ─── Fixed lists (list-diagnostics.md section 1) ─────────────────────────────

TEST_NAMES = frozenset({"test", "asdf", "qwerty", "xxx", "n/a", "none",
                        "mickey mouse", "donald duck", "fake"})
JUNK_COMPANIES = frozenset({"none", "na", "n/a", "test", "-", "."})
# "self" and "private" are what a freelancer or a sole trader types. They are
# real people, so they are never junk: they go on the "may not be buyers" line
# (Hulk, agent round on v62.56).
SELF_EMPLOYED_COMPANIES = frozenset({"self", "private"})
ROLE_LOCAL_PARTS = frozenset({"info", "sales", "admin", "noreply", "support",
                              "marketing", "hello"})
PERSONAL_DOMAINS = frozenset({"gmail.com", "yahoo.com", "hotmail.com", "outlook.com"})
DISPOSABLE_DOMAINS = frozenset({
    "mailinator.com", "guerrillamail.com", "10minutemail.com", "tempmail.com",
    "temp-mail.org", "yopmail.com", "trashmail.com", "getnada.com",
    "sharklasers.com", "dispostable.com", "maildrop.cc", "throwawaymail.com",
    "fakeinbox.com", "mailnesia.com", "mintemail.com",
})
MQL_VALUES = frozenset({"marketingqualifiedlead", "mql"})

# v62.56 - a coverage note ("nothing in this list says where these records came
# from") is only true of a list that is SUPPOSED to carry that column. An ad
# spend export, a GA export or an unrecognised spreadsheet has no lead source by
# design, and telling its owner otherwise is a false finding (Dr Strange).
SOURCE_EXPECTED = frozenset({"ad_leads", "event", "lead_contact", "mql_sql", "opportunity"})
ORIGINATOR_EXPECTED = frozenset({"ad_leads", "event", "lead_contact", "mql_sql",
                                 "opportunity"})
# Fewer default checks than this, and "nothing found" says more about what was
# not checked than about the list.
THIN_CHECK_MIN = 3
OPEN_LEAD_STATUSES = frozenset({"open", "new"})

# Working-day and calendar windows. Gohvio defaults; the customer's own
# guardrail replaces them (Part 2, "The catalog is a template").
STALE_MQL_WORKING_DAYS = 2
STALE_OPEN_LEAD_DAYS = 30
BOT_BURST_MIN = 10

# ─── List type (Step 1 of lumi-revops-intelligence) ──────────────────────────

LIST_TYPES: Dict[str, Dict[str, Any]] = {
    "opportunity": {"label": "opportunity or deal export",
                    "noun": "opportunities",
                    "feeds": [PIPELINE, FORECAST]},
    "bookings":    {"label": "bookings, closed-won or billing export",
                    "noun": "deals", "feeds": [BOOKINGS]},
    "mql_sql":     {"label": "MQL or SQL export", "noun": "leads",
                    "feeds": [PIPELINE, FORECAST, SALES_TARGETS]},
    "ad_leads":    {"label": "ad lead list", "noun": "leads",
                    "feeds": [ATTRIBUTION, PIPELINE]},
    "event":       {"label": "event or webinar list", "noun": "registrants",
                    "feeds": [ATTRIBUTION, PIPELINE]},
    "lead_contact": {"label": "lead or contact export", "noun": "records",
                     "feeds": [ATTRIBUTION, PIPELINE, FORECAST, SALES_TARGETS]},
    "purchased":   {"label": "purchased or enriched list", "noun": "records",
                    "feeds": [PIPELINE]},
}
# Tie-break when two types score the same. Money types first: a file with an
# amount and a stage is an opportunity export whatever else it carries.
LIST_TYPE_PRIORITY = ["bookings", "opportunity", "mql_sql", "ad_leads", "event",
                      "lead_contact", "purchased"]


def _bulk_identical_created(df: pd.DataFrame) -> bool:
    """Every row has the same create timestamp. The purchased-list tell."""
    c = find_col(df, "created")
    if c is None or len(df) < 2:
        return False
    vals = [_text(v) for v in df[c].tolist()]
    if any(v == "" for v in vals):
        return False
    return len(set(vals)) == 1


def detect_list_type(df: pd.DataFrame) -> Dict[str, Any]:
    """What kind of list this is, from column names. Never from a model.

    Returns {"type", "label", "noun", "feeds", "matched", "assumed", "scores"}.
    `assumed` is True when the evidence is thin (one tell-tale column) or two
    types tie, and Lumi must then say which type she assumed and ask.
    """
    money = rs.find_money_columns(df)
    has = lambda key: bool(find_cols(df, key))  # noqa: E731
    matched: Dict[str, List[str]] = {}

    def _m(t: str, keys: Sequence[str]) -> int:
        cols: List[str] = []
        for k in keys:
            for c in find_cols(df, k):
                if c not in cols:
                    cols.append(c)
        matched[t] = [str(c) for c in cols]
        return len(cols)

    scores: Dict[str, int] = {}
    # Money types need the money column itself; a stage alone is not a deal list.
    # Bookings: a booking column AND nothing open. An opportunity export that
    # happens to carry a contract value is still an opportunity export; a file
    # whose every stage is closed-won (or that has no stage) is bookings.
    stage_c = find_col(df, "stage")
    all_won = stage_c is None or all(
        ce.is_closed_won(v) for v in df[stage_c].tolist() if not is_blank(v))
    if money and has("bookings_marker") and all_won:
        # +100 so it outranks the opportunity count the same columns produce.
        scores["bookings"] = _m("bookings", ["bookings_marker"]) + 100
    else:
        scores["bookings"] = 0
    if money and (has("stage") or has("close_date") or has("probability")):
        scores["opportunity"] = _m("opportunity", ["stage", "close_date", "probability"]) + len(money)
        matched["opportunity"] = matched["opportunity"] + [str(c) for c in money]
    else:
        scores["opportunity"] = 0
    scores["mql_sql"] = _m("mql_sql", ["mql_marker"])
    scores["ad_leads"] = _m("ad_leads", ["ad_marker"])
    scores["event"] = _m("event", ["event_marker"])
    scores["lead_contact"] = _m("lead_contact", ["lead_marker"])
    if not has("source") and _bulk_identical_created(df):
        scores["purchased"] = 2
        matched["purchased"] = [str(find_col(df, "created"))]
    else:
        scores["purchased"] = 0

    best = max(scores.values()) if scores else 0
    if best <= 0:
        return {"type": None, "label": "unrecognised list", "noun": "records",
                "feeds": [], "matched": [], "assumed": True,
                "scores": scores}
    tied = [t for t in LIST_TYPE_PRIORITY if scores.get(t, 0) == best]
    chosen = tied[0]
    info = LIST_TYPES[chosen]
    return {"type": chosen, "label": info["label"], "noun": info["noun"],
            "feeds": list(info["feeds"]), "matched": matched.get(chosen, []),
            "assumed": bool(best <= 1 or len(tied) > 1),
            "scores": scores}


# ─── Signals ─────────────────────────────────────────────────────────────────

def _signal(sid: str, label: str, confidence: str, metrics: Sequence[str],
            rows: Sequence[Any], columns: Sequence[str], *, line: str = "headline",
            why: str = "", fix: str = "", note: str = "",
            proposal: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    rows = list(rows)
    return {
        "signal_id": sid,
        "label": label,
        "confidence": confidence,
        "counted": confidence in COUNTED_CONFIDENCE and line == "headline",
        "line": line,                 # headline | may_not_be_buyers | other
        "metrics": list(metrics),
        "rows": rows,
        "records": len(rows),
        "columns": [str(c) for c in columns],
        "why": why,
        "fix": fix,
        "note": note,
        "origin": "gohvio_default",
        "_proposal": proposal,
    }


def _all_blank_rows(df: pd.DataFrame, cols: Sequence[str]) -> List[Any]:
    """Rows where EVERY one of `cols` is blank. `cols` must be non-empty."""
    out = []
    for idx, row in df[list(cols)].iterrows():
        if all(is_blank(row[c]) for c in cols):
            out.append(idx)
    return out


def _parse_dates(series: pd.Series) -> pd.Series:
    """Dates as tz-naive midnight Timestamps; NaT where unparseable."""
    s = pd.to_datetime(series, errors="coerce", utc=True)
    try:
        s = s.dt.tz_convert(None)
    except (AttributeError, TypeError):
        pass
    return s.dt.normalize()


def _cond(column: str, operator: str, value: Any = "") -> Dict[str, Any]:
    return {"column": str(column), "operator": operator, "value": value}


def _proposal(name: str, conditions: List[Dict[str, Any]], *, match: str = "all",
              rule_type: str = "validation", severity: str = "warning",
              asks: str = "", key_columns: Optional[List[str]] = None) -> Dict[str, Any]:
    return {"name": name, "conditions": conditions, "match": match,
            "rule_type": rule_type, "severity": severity, "asks": asks,
            "key_columns": list(key_columns or [])}


def run_signals(df: pd.DataFrame, list_type: Optional[str], *,
                today: Optional[date] = None,
                own_domains: Iterable[str] = (),
                competitor_domains: Iterable[str] = ()) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Every Bucket B signal from list-diagnostics.md that this file can answer.

    Returns (signals, coverage, footnotes). A signal with zero rows is still
    returned: "checked, nothing found" is different from "not checked", and the
    rules-ran count depends on it.

    `own_domains` and `competitor_domains` are the customer's own lists. They are
    sensitive workspace data and exist only as guardrails the customer saves
    (list-diagnostics.md section 1). Nothing in v62.56 stores them, so production
    passes neither and both signals stay silent.
    """
    today = today or date.today()
    today_ts = pd.Timestamp(today)
    # NOT WIRED (v62.56). These two checks activate only when a customer saves
    # their own domain and competitor list as guardrails, which nothing can do
    # yet. Production passes neither, so both stay silent, and no customer-facing
    # copy may claim Gohvio checks own-domain or competitor addresses until it can.
    own = {d.strip().lower() for d in own_domains if d and str(d).strip()}
    comp = {d.strip().lower() for d in competitor_domains if d and str(d).strip()}
    signals: List[Dict[str, Any]] = []
    coverage: List[Dict[str, Any]] = []
    footnotes: List[Dict[str, Any]] = []
    n = len(df)
    if n == 0:
        return signals, coverage, footnotes

    email_c = find_col(df, "email")
    first_c = find_col(df, "first_name")
    last_c = find_col(df, "last_name")
    full_c = find_col(df, "full_name")
    company_c = find_col(df, "company")
    owner_c = find_col(df, "owner")
    lifecycle_c = find_col(df, "lifecycle")
    status_c = find_col(df, "lead_status")

    # ── 1. Fake, junk and test leads -> Pipeline ─────────────────────────────
    name_cols = [c for c in (first_c, last_c, full_c) if c]
    if name_cols:
        rows = []
        for idx, row in df.iterrows():
            parts = [_lower_collapsed(row[c]) for c in name_cols]
            whole = " ".join(p for p in ([_lower_collapsed(row[first_c]) if first_c else "",
                                          _lower_collapsed(row[last_c]) if last_c else ""]) if p)
            if any(p in TEST_NAMES for p in parts if p) or (whole and whole in TEST_NAMES):
                rows.append(idx)
        col0 = first_c or full_c
        signals.append(_signal(
            "LD-TEST-NAME", "entries that look like a test or placeholder", STRONG,
            [PIPELINE], rows, name_cols,
            why="Test and placeholder entries inflate MQL counts and pipeline.",
            fix="Check each one and remove it from the list before it is loaded.",
            proposal=_proposal("Name is not a test or placeholder value",
                               [_cond(col0, "not_in", ", ".join(sorted(TEST_NAMES)))],
                               asks="first name not in a list of test values")))

    if email_c:
        emails = df[email_c]
        signals.append(_signal(
            "LD-INVALID-EMAIL", "email address that is not valid", CERTAIN,
            [PIPELINE], [i for i, v in emails.items() if email_invalid(v)], [email_c],
            why="A lead with no valid address cannot be worked, scored or matched.",
            fix="Correct or remove these addresses at the form or import.",
            proposal=_proposal("Email is a valid address",
                               [_cond(email_c, "matches_regex", EMAIL_RE.pattern)],
                               asks="email matches name@domain.tld")))
        disp = sorted(DISPOSABLE_DOMAINS)
        signals.append(_signal(
            "LD-DISPOSABLE", "disposable email domain", STRONG,
            [PIPELINE],
            [i for i, v in emails.items()
             if not email_invalid(v) and email_domain(v) in DISPOSABLE_DOMAINS],
            [email_c],
            why="Disposable addresses are almost never a buyer and inflate lead counts.",
            fix="Block disposable domains on the form and remove these entries.",
            proposal=_proposal(
                "Email is not from a disposable domain",
                [_cond(email_c, "not_contains", "@" + d) for d in disp],
                asks="email domain is not on the disposable-domain list")))

        # Not counted. "may not be buyers".
        signals.append(_signal(
            "LD-ROLE", "role address (info@, sales@ and similar)", LIKELY,
            [PIPELINE],
            [i for i, v in emails.items()
             if not email_invalid(v) and email_local(v) in ROLE_LOCAL_PARTS],
            [email_c], line="may_not_be_buyers",
            why="Real companies use role addresses, but a role address is not a buyer."))
        if own:
            signals.append(_signal(
                "LD-OWN-DOMAIN", "your own company's domain", STRONG,
                [PIPELINE], [i for i, v in emails.items() if email_domain(v) in own],
                [email_c], line="may_not_be_buyers",
                why="Colleagues testing a form are not pipeline."))
        if comp:
            signals.append(_signal(
                "LD-COMPETITOR", "a domain on your competitor list", LIKELY,
                [PIPELINE], [i for i, v in emails.items() if email_domain(v) in comp],
                [email_c], line="may_not_be_buyers"))

        # Same email twice: every copy after the first (Certain).
        seen: Dict[str, Any] = {}
        dup_rows = []
        for i, v in emails.items():
            t = _text(v).lower()
            if not t:
                continue
            if t in seen:
                dup_rows.append(i)
            else:
                seen[t] = i
        signals.append(_signal(
            "LD-DUP-EMAIL", "email already in this list", CERTAIN,
            [PIPELINE, ATTRIBUTION], dup_rows, [email_c],
            why=("A duplicate re-triggers MQL workflows, double-counts the funnel "
                 "and splits attribution between two records."),
            fix="Merge the duplicates before this list is loaded.",
            proposal=_proposal("No duplicate email", [], rule_type="duplicate",
                               key_columns=[email_c], asks="email is unique")))

    if company_c:
        signals.append(_signal(
            "LD-JUNK-COMPANY", "placeholder company name", STRONG,
            [PIPELINE],
            [i for i, v in df[company_c].items()
             if _junk_company(v)],
            [company_c],
            why="A placeholder company cannot be routed, matched to an account or attributed.",
            fix="Ask for a real company name at the form, or enrich these records.",
            proposal=_proposal("Company is not a placeholder",
                               [_cond(company_c, "not_in", ", ".join(sorted(JUNK_COMPANIES)))],
                               asks="company not in a list of placeholder values")))

    if company_c:
        signals.append(_signal(
            "LD-SELF-EMPLOYED", "company given as self or private", LIKELY,
            [PIPELINE],
            [i for i, v in df[company_c].items()
             if not is_blank(v) and _lower_collapsed(v) in SELF_EMPLOYED_COMPANIES],
            [company_c], line="may_not_be_buyers",
            why="Freelancers and sole traders type this. Real people, maybe not buyers."))

    # Same first + last + company, different email (Likely, not counted).
    if first_c and last_c and company_c and email_c:
        groups: Dict[Tuple[str, str, str], List[Tuple[Any, str]]] = {}
        for idx, row in df.iterrows():
            key = (_lower_collapsed(row[first_c]), _lower_collapsed(row[last_c]),
                   _lower_collapsed(row[company_c]))
            if not all(key):
                continue
            groups.setdefault(key, []).append((idx, _text(row[email_c]).lower()))
        rows = []
        for members in groups.values():
            if len({e for _, e in members}) > 1:
                rows.extend(i for i, _ in members[1:])
        signals.append(_signal(
            "LD-SAME-PERSON", "same name and company as another record, different email",
            LIKELY, [PIPELINE, ATTRIBUTION], rows, [first_c, last_c, company_c, email_c],
            line="other"))

    # Personal email: Possible alone, so it is listed only when the same record
    # carries a second signal (list-diagnostics.md: "Counted only with a second
    # signal"), and then on the may-not-be-buyers line, never the headline.
    if email_c:
        flagged_elsewhere: Set[Any] = set()
        for s in signals:
            if s["signal_id"] not in ("LD-SAME-PERSON",):
                flagged_elsewhere.update(s["rows"])
        signals.append(_signal(
            "LD-PERSONAL", "personal email plus a second warning sign", POSSIBLE,
            [PIPELINE],
            [i for i, v in df[email_c].items()
             if email_domain(v) in PERSONAL_DOMAINS and i in flagged_elsewhere],
            [email_c], line="may_not_be_buyers",
            why="Founders and freelancers use personal email. Never treated as fake on its own."))

    # Bot burst: 10+ submissions in the same minute from the same form (Likely).
    form_c = find_col(df, "form")
    created_c = find_col(df, "created")
    if form_c and created_c:
        ts = pd.to_datetime(df[created_c], errors="coerce")
        has_time = ts.notna() & ((ts.dt.hour != 0) | (ts.dt.minute != 0) | (ts.dt.second != 0))
        rows = []
        if bool(has_time.any()):
            minute = ts.dt.floor("min")
            buckets: Dict[Tuple[str, Any], List[Any]] = {}
            for idx in df.index:
                if pd.isna(ts[idx]) or not has_time[idx]:
                    continue
                buckets.setdefault((_text(df.at[idx, form_c]), minute[idx]), []).append(idx)
            for key in sorted(buckets, key=lambda k: (k[0], str(k[1]))):
                if len(buckets[key]) >= BOT_BURST_MIN:
                    rows.extend(buckets[key])
        signals.append(_signal(
            "LD-BOT-BURST", "burst of 10 or more from one form in one minute",
            LIKELY, [PIPELINE], rows, [form_c, created_c], line="other"))

    # ── 3. No source or originator -> Attribution, Forecast, Sales targets ───
    src_cols = find_cols(df, "source")
    if src_cols:
        signals.append(_signal(
            "LD-NO-SOURCE", "no source", CERTAIN, [ATTRIBUTION],
            _all_blank_rows(df, src_cols), src_cols,
            why="Without a source nobody can attribute the revenue these records turn into.",
            fix="Fill the source before these records reach sales.",
            proposal=_proposal("Every record has a source",
                               [_cond(c, "is_not_null") for c in src_cols], match="any",
                               asks="at least one source column is filled")))
    elif list_type in SOURCE_EXPECTED:
        coverage.append({"subject": "source", "metrics": [ATTRIBUTION],
                         "columns_looked_for": COLS["source"][:5],
                         "text": ("Nothing in this list says where these records came "
                                  "from, so attribution cannot be checked. Is this the "
                                  "full export?")})

    camp_cols = find_cols(df, "campaign")
    if camp_cols:
        signals.append(_signal(
            "LD-NO-CAMPAIGN", "no campaign, event or form name", CERTAIN,
            [ATTRIBUTION], _all_blank_rows(df, camp_cols), camp_cols,
            why="Records with no campaign cannot be rolled up to the program that paid for them.",
            fix="Add the campaign and re-import with the campaign column.",
            proposal=_proposal("Every record has a campaign",
                               [_cond(c, "is_not_null") for c in camp_cols], match="any",
                               asks="at least one campaign column is filled")))
    elif list_type in ("event", "ad_leads"):
        coverage.append({"subject": "campaign", "metrics": [ATTRIBUTION],
                         "columns_looked_for": COLS["campaign"][:5],
                         "text": ("Nothing in this list names the event or campaign, so "
                                  "the whole list is unattributable. Is this the full "
                                  "export?")})

    if list_type == "ad_leads":
        click_cols = find_cols(df, "click_id")
        if click_cols:
            signals.append(_signal(
                "LD-NO-CLICK-ID", "no click ID", CERTAIN, [ATTRIBUTION],
                _all_blank_rows(df, click_cols), click_cols,
                why="With no click ID these leads cannot be tied to ad spend.",
                fix="Turn on auto-tagging, or pass the click ID as a hidden form field.",
                proposal=_proposal("Every ad lead has a click ID",
                                   [_cond(c, "is_not_null") for c in click_cols],
                                   match="any", asks="a click ID column is filled")))
        else:
            coverage.append({"subject": "click_id", "metrics": [ATTRIBUTION],
                             "columns_looked_for": COLS["click_id"],
                             "text": ("Nothing in this ad lead list carries a click ID, so "
                                      "these leads cannot be tied to spend. Is this the "
                                      "full export?")})

    orig_cols = find_cols(df, "originator")
    if orig_cols:
        signals.append(_signal(
            "LD-NO-ORIGINATOR", "nothing saying whether marketing or sales originated it",
            CERTAIN, [FORECAST, SALES_TARGETS], _all_blank_rows(df, orig_cols), orig_cols,
            why=("Without an originator, marketing-sourced and sales-sourced pipeline "
                 "cannot be split, so sourced forecasts and each team's targets are set "
                 "on the wrong base."),
            fix="Make the originator field required when a lead is created.",
            proposal=_proposal("Every record says who originated it",
                               [_cond(c, "is_not_null") for c in orig_cols], match="any",
                               severity="error", asks="originator is filled")))
    elif list_type in ORIGINATOR_EXPECTED:
        coverage.append({"subject": "originator", "metrics": [FORECAST, SALES_TARGETS],
                         "columns_looked_for": COLS["originator"][:5],
                         "text": ("Nothing in this list says whether marketing or sales "
                                  "originated these records. Is this the full export?")})

    # ── 4. No owner -> Pipeline ──────────────────────────────────────────────
    if owner_c:
        signals.append(_signal(
            "LD-NO-OWNER", "no owner", CERTAIN, [PIPELINE],
            [i for i, v in df[owner_c].items() if is_blank(v)], [owner_c],
            why="A lead nobody owns is a lead nobody works. The loss happens before the pipeline exists.",
            fix="Route these records to an owner.",
            proposal=_proposal("Every record has an owner",
                               [_cond(owner_c, "is_not_null")], asks="owner is filled")))
    elif list_type in ("lead_contact", "mql_sql"):
        coverage.append({"subject": "owner", "metrics": [PIPELINE],
                         "columns_looked_for": COLS["owner"][:5],
                         "text": ("Nothing in this list names an owner, so Gohvio cannot "
                                  "tell whether anyone is working these leads. Is this the "
                                  "full export?")})

    # ── 5. Stale funnel records -> Pipeline (stale SQL is catalog GR-315) ────
    mql_c = find_col(df, "mql_date")
    touch_cols = find_cols(df, "mql_touch_date")
    if lifecycle_c and mql_c and touch_cols:
        mql_dt = _parse_dates(df[mql_c])
        touch = {c: _parse_dates(df[c]) for c in touch_cols}
        rows = []
        for idx in df.index:
            if ce._norm(df.at[idx, lifecycle_c]) not in MQL_VALUES:
                continue
            d = mql_dt[idx]
            if pd.isna(d):
                continue
            working = int(np.busday_count(d.date(), today))
            if working <= STALE_MQL_WORKING_DAYS:
                continue
            touched = any((not pd.isna(t[idx])) and t[idx] >= d for t in touch.values())
            if not touched:
                rows.append(idx)
        signals.append(_signal(
            "LD-STALE-MQL", "MQL with no owner or status change within 2 working days",
            STRONG, [PIPELINE], rows, [lifecycle_c, mql_c] + touch_cols,
            why="MQLs nobody picked up inflate marketing's number and leak pipeline.",
            fix="Ask each owner to recycle or disqualify them.",
            proposal=_proposal(
                "MQL picked up within 2 working days",
                [_cond(lifecycle_c, "in", "marketingqualifiedlead, MQL"),
                 _cond(mql_c, "<", "today - 2d")], rule_type="flag",
                asks="MQL older than 2 days")))

    act_c = find_col(df, "last_activity")
    if status_c and (act_c or created_c):
        act = _parse_dates(df[act_c]) if act_c else None
        created = _parse_dates(df[created_c]) if created_c else None
        rows = []
        for idx in df.index:
            if _lower_collapsed(df.at[idx, status_c]) not in OPEN_LEAD_STATUSES:
                continue
            ref = act[idx] if act is not None else pd.NaT
            if pd.isna(ref) and created is not None:
                ref = created[idx]
            if pd.isna(ref):
                continue
            if (today_ts - ref).days > STALE_OPEN_LEAD_DAYS:
                rows.append(idx)
        used = [c for c in (status_c, act_c, created_c) if c]
        signals.append(_signal(
            "LD-STALE-LEAD", "open or new lead with no activity for more than 30 days",
            STRONG, [PIPELINE], rows, used,
            why="Open leads nobody has touched in a month inflate the pipeline they will never become.",
            fix="Ask each owner to recycle or disqualify them.",
            proposal=_proposal(
                "Open leads worked within 30 days",
                [_cond(status_c, "in", "open, new"),
                 _cond(act_c or created_c, "<", "today - 30d")], rule_type="flag",
                asks="open lead untouched for 30 days")))

    # ── 6. No lifecycle stage or lead status -> Forecast ─────────────────────
    stage_cols = [c for c in (lifecycle_c, status_c) if c]
    if stage_cols:
        signals.append(_signal(
            "LD-NO-LIFECYCLE", "no lifecycle stage or lead status", CERTAIN,
            [FORECAST], _all_blank_rows(df, stage_cols), stage_cols,
            why=("Records with no stage fall out of the conversion rates most forecasts "
                 "and marketing plans are built on."),
            fix="Set a lifecycle stage on import.",
            proposal=_proposal("Every record has a stage",
                               [_cond(c, "is_not_null") for c in stage_cols], match="any",
                               severity="error", asks="lifecycle stage or lead status is filled")))
    elif list_type in ("lead_contact", "mql_sql"):
        coverage.append({"subject": "lifecycle", "metrics": [FORECAST],
                         "columns_looked_for": COLS["lifecycle"] + COLS["lead_status"],
                         "text": ("Nothing in this list carries a lifecycle stage or lead "
                                  "status. Is this the full export?")})

    # ── 7. Account match gaps -> Attribution, Pipeline ───────────────────────
    if company_c or email_c:
        rows = []
        for idx in df.index:
            no_co = is_blank(df.at[idx, company_c]) if company_c else True
            no_dom = (email_domain(df.at[idx, email_c]) == "") if email_c else True
            if no_co and no_dom:
                rows.append(idx)
        used = [c for c in (company_c, email_c) if c]
        signals.append(_signal(
            "LD-NO-ACCOUNT-MATCH", "no company and no email domain", CERTAIN,
            [ATTRIBUTION, PIPELINE], rows, used,
            why="These cannot be matched to an account, so ABM, account attribution and routing miss them.",
            fix="Capture company or a work email at the form.",
            proposal=_proposal("Every record can be matched to an account",
                               [_cond(c, "is_not_null") for c in used], match="any",
                               asks="company or email is filled")))

    # ── 8. List-type specific ────────────────────────────────────────────────
    if list_type == "event" and not find_cols(df, "attendance"):
        coverage.append({"subject": "attendance", "metrics": [PIPELINE],
                         "columns_looked_for": COLS["attendance"][:5],
                         "text": ("Nothing in this list says who registered and who "
                                  "attended, so interest cannot be told apart from "
                                  "engagement. Is this the full export?")})
    if list_type == "purchased":
        signals.append(_signal(
            "LD-BULK-IMPORT", "one shared create timestamp and no source", LIKELY,
            [PIPELINE], list(df.index), [str(created_c)] if created_c else [],
            line="other",
            why="Looks like a bulk import. Loaded as MQLs it would inflate marketing's number."))

    # Ad list: which form the junk came from. Named, never a rate.
    if list_type == "ad_leads" and form_c:
        junk_ids = {"LD-TEST-NAME", "LD-INVALID-EMAIL", "LD-DISPOSABLE", "LD-JUNK-COMPANY"}
        junk_rows: Set[Any] = set()
        for s in signals:
            if s["signal_id"] in junk_ids:
                junk_rows.update(s["rows"])
        per_form: Dict[str, int] = {}
        for i in junk_rows:
            per_form[_text(df.at[i, form_c]) or "(no form name)"] = per_form.get(
                _text(df.at[i, form_c]) or "(no form name)", 0) + 1
        if per_form:
            top = sorted(per_form.items(), key=lambda kv: (-kv[1], kv[0]))[0]
            for s in signals:
                if s["signal_id"] in junk_ids and s["records"]:
                    s["note"] = (f"The form with the most of these entries is "
                                 f"\"{top[0]}\" ({top[1]:,} records).")

    # ── Not counted: hygiene that distorts none of the four metrics ──────────
    for key, what in (("phone", "phone number"), ("job_title", "job title")):
        c = find_col(df, key)
        if c:
            k = sum(1 for v in df[c].tolist() if is_blank(v))
            if k:
                footnotes.append({"subject": key, "records": k,
                                  "text": f"{k:,} records have no {what}. Not counted: "
                                          f"it distorts no revenue metric."})
    return signals, coverage, footnotes


# ─── Customer rules: who covers what ─────────────────────────────────────────

def _customer_rule_columns(rule: Dict[str, Any]) -> List[str]:
    """Every column a saved guardrail names. Mirrors main._rule_columns, plus
    corroborators, because a rule that looks at a column has an opinion on it."""
    cols: List[str] = []
    rt = str(rule.get("rule_type") or "").strip().lower()
    if rt == "duplicate":
        cols += [c for c in (rule.get("key_columns") or []) if c]
    for c in rule.get("conditions") or []:
        for k in ("column", "compare_to_column"):
            v = c.get(k)
            if v and v not in cols:
                cols.append(v)
    if not cols and rule.get("column"):
        cols = [rule["column"]]
    return [str(c) for c in cols]


def covered_columns(customer_rules: Iterable[Dict[str, Any]],
                    df: pd.DataFrame) -> Set[str]:
    """The file's columns that at least one enabled customer guardrail reads.

    Resolved through the rules engine's own resolver, so a rule written against
    `Lead Source` covers a file whose header says `lead_source` exactly when the
    engine would run it against that column. Definitions count: a customer who
    has defined what an SQL is has an opinion about SQLs.
    """
    out: Set[str] = set()
    cols = list(df.columns)
    for r in customer_rules or []:
        if not isinstance(r, dict) or not r.get("enabled", True):
            continue
        for c in _customer_rule_columns(r):
            hit = _resolve_rule_column(c, cols)
            if hit is not None:
                out.add(str(hit))
    return out


def _catalog_subject_columns(finding: Dict[str, Any], df: pd.DataFrame) -> List[str]:
    """The file columns a catalog finding is ABOUT.

    For GR-315 that is the SQL date alone: a customer rule on lifecycle stage is
    not a rule about how long an SQL may sit. Every other catalog rule is about
    every column it reads.
    """
    if finding.get("rule_id") == "GR-315":
        c = ce.resolve_col(df, "sql_date")
        return [str(c)] if c else []
    out = []
    for logical in finding.get("reads_columns") or []:
        c = ce.resolve_col(df, str(logical))
        if c is not None and str(c) not in out:
            out.append(str(c))
    return out


# ─── Bucket A population ─────────────────────────────────────────────────────

def _amount(v: Any) -> float:
    """Positive dollars on a row, else 0.

    Positive only, on both sides of "X of your Y": a negative amount is a
    credit or a data error, not pipeline, and counting it would let the
    needs-review figure exceed the total it is quoted against.
    """
    x = rs._to_number(v)
    return x if x > 0 else 0.0


# v113.54 (Emily, 17 Nov 2026) - the column each number is read from, when the
# file names one for it. Her demo file has "Bookings Amount" and "Pipeline
# Amount"; bookings were read from ARR (the first money column), so the
# Dashboard quoted a figure she could not find in her file. Normalised headers,
# best first. A column is used only when it holds positive money on that
# number's rows; otherwise the file's first money column, as before.
METRIC_COLUMNS: Dict[str, Tuple[str, ...]] = {
    "bookings": ("bookings_amount", "booking_amount", "bookings_value", "booking_value",
                 "bookings", "booked_arr", "closed_won_amount", "closed_won_value"),
    "pipeline": ("pipeline_amount", "pipeline_value"),
    "forecast": ("pipeline_amount", "pipeline_value"),
}


def _metric_column(df: pd.DataFrame, m: str, rows: Sequence[Any], default: Any) -> Any:
    by_norm: Dict[str, Any] = {}
    for c in df.columns:
        by_norm.setdefault(_norm(c), c)
    for spelling in METRIC_COLUMNS.get(m, ()):
        c = by_norm.get(spelling)
        if c is not None and c != default and sum(_amount(df.at[i, c]) for i in rows) > 0:
            return c
    return default


def bucket_a_populations(df: pd.DataFrame) -> Dict[str, Any]:
    """Which money metrics this file has, and the rows each one is about.

    Pipeline: rows not closed (by the stage column; every row when there is
    none). Forecast: the same rows, and only when the file carries a close date,
    forecast category or probability to forecast from. Bookings: closed-won rows.
    A metric whose population holds no positive money is absent, never $0.

    v113.54 - each population names the column its money is read from
    ("column": METRIC_COLUMNS, else the first money column). "currency" says
    whether the list is in more than one currency; when it is, every caller
    must show the amounts per currency and never their sum (guardrails/currency.py).
    """
    money = rs.find_money_columns(df)
    if not money:
        return {"money_column": None, "populations": {}, "mixed_currency": False}
    mcol = money[0]
    stage_c = find_col(df, "stage")
    has_forecast = bool(find_col(df, "close_date") or find_col(df, "probability"))
    pops: Dict[str, List[Any]] = {PIPELINE: [], FORECAST: [], BOOKINGS: []}
    for idx in df.index:
        st = df.at[idx, stage_c] if stage_c else None
        if stage_c and ce.is_closed_won(st):
            pops[BOOKINGS].append(idx)
        elif stage_c and ce.is_closed(st):
            continue
        else:
            pops[PIPELINE].append(idx)
            if has_forecast:
                pops[FORECAST].append(idx)
    out = {}
    for m, rows in pops.items():
        col = _metric_column(df, m, rows, mcol) if rows else mcol
        total = sum(_amount(df.at[i, col]) for i in rows)
        if rows and total > 0:
            out[m] = {"rows": rows, "total": total, "column": col}
    return {"money_column": mcol, "populations": out, "mixed_currency": _ccy.is_mixed(df)}


# ─── Findings from the scan ──────────────────────────────────────────────────

def _usable_rows(f: Dict[str, Any], df: pd.DataFrame) -> Optional[List[Any]]:
    """The finding's index labels, if they can be trusted against `df`.

    Same contract rollup() relies on: labels are index labels of the scanned
    frame. Two cases break it and are refused rather than guessed: a label that
    is not in the frame, and a file whose sheet offset is known while the
    finding's is not (its evaluator rebuilt the index with ignore_index, so the
    labels point nowhere).
    """
    rows = list(f.get("affected_rows") or [])
    if not rows:
        return None
    idx = set(df.index)
    if any(r not in idx for r in rows):
        return None
    if rs.sheet_offset_for(df) is not None and not f.get("sheet_rows_known"):
        return None
    return rows


def _metrics_for_finding(f: Dict[str, Any]) -> List[str]:
    out = list(CATALOG_RULE_METRICS.get(str(f.get("rule_id")), ())) \
        if f.get("origin") != "guardrail" else []
    m = IMPACT_TO_METRIC.get(int(f.get("business_impact") or 0))
    if m and m not in out:
        out.append(m)
    return out


def _sheet_rows(df: pd.DataFrame, rows: Sequence[Any]) -> List[int]:
    return rs._to_sheet_rows(list(rows), rs.sheet_offset_for(df))


# ─── The headline ────────────────────────────────────────────────────────────

# v72.61 (Emily, 4 Oct 2026, D-20261004-01) - only her own rules run now.
TEMPLATE_LINE = ("Checked against your own guardrails only. Gohvio's built-in "
                 "checks are off unless you add them from Templates.")
# The pre-v72.61 line, for include_defaults=True (signal unit tests only).
STARTER_TEMPLATE_LINE = ("Checked against Gohvio's starter rules, built from common "
                         "practice. Your own rules override them.")
PROPOSAL_LINE = ("You don't have a rule for this yet. Add it as your guardrail and "
                 "set your own threshold.")


def money(d: float) -> str:
    """Dollars for a headline sentence: the exact figure, "$1,412,345".

    Emily, 29 Oct 2026: "lets use the accurate number. don't round them
    please". The same formatter as every other money figure on screen
    (risk_score.format_money), so the headline and the exposure stat beside it
    always read one amount one way.
    """
    return rs.format_money(d)


def clean_line(checked: int) -> str:
    return ("No records with errors that affect attribution, pipeline, forecast "
            f"or targets. 0 of {checked:,} checked.")


def own_clean_line(rules: int, checked: int) -> str:
    """v72.61 - the clean sentence when only the customer's rules ran. It
    claims what her rules checked and nothing wider."""
    return (f"Your {rules:,} {_plural(rules, 'rule', 'rules')} found nothing to fix. "
            f"0 of {checked:,} records flagged.")


def flagged_no_money_line(rules: int, flagged: int) -> str:
    """v88.07 (Dr Strange DS-FH8) - her rules flagged records, but none were
    counted against pipeline, forecast or bookings (their impact, from the
    rule's severity, is outside those). The records may still hold money, so
    this says what Gohvio counted, not what the records are worth. Never
    "found nothing to fix"."""
    return (f"Your {rules:,} {_plural(rules, 'rule', 'rules')} flagged {flagged:,} "
            f"{_plural(flagged, 'record', 'records')}. Gohvio did not count "
            f"{_plural(flagged, 'it', 'them')} against your pipeline, forecast or bookings.")


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def _rule_phrase(origin: str, name: str) -> str:
    return (f"your rule \"{name}\"" if origin == "guardrail"
            else f"Gohvio's default \"{name}\"")


# ─── Failing-state labels (v66.58) ───────────────────────────────────────────
#
# A catalog rule's name says what SHOULD be true: "SQL converted, recycled or
# disqualified within 14 days". A headline that says "29 leads fail Gohvio's
# default 'SQL converted ... within 14 days'" was read by Lumi (Sonnet 5.5, live
# test 30 Sep 2026) as "29 leads were converted within 14 days". So every
# sentence about FLAGGED records names the problem instead. Rule ids and the
# catalog's own names are unchanged; this is the label for a failing finding.
# A catalog rule already named as a problem ("Zombie deal", "Open opportunity
# with no amount", every Salesforce rule) needs no entry. A customer's own rule
# name is their text and is quoted as written.
PROBLEM_LABELS: Dict[str, str] = {
    "GR-100": "Email missing or not a valid address",
    "GR-185": "Email opt-out not respected",
    "GR-001": "Lifecycle stage missing",
    "GR-002": "Lifecycle stage set but its date is missing",
    "GR-005": "MQL not picked up by sales in the agreed response time (no owner or status change)",
    "GR-020": "Open deal with no amount",
    "GR-026": "Closed deal with no contact attached",
    "GR-027": "Closed deal with no company attached",
    "GR-040": "First-touch source missing",
    "GR-103": "Lifecycle stage not one of the expected values",
    "GR-105": "Contact not linked to a company",
    "GR-108": "Primary email shared by more than one contact",
    "GR-109": "Owner missing or not an active user",
    "GR-120": "No owner assigned in the agreed response time after MQL",
    "GR-121": "No first contact attempt logged in the agreed response time",
    "GR-124": "No sales activity within 30 days of MQL",
    "GR-125": "SQL not reached within 30 days of SAL",
    "GR-126": "SAL not reached within 30 days of MQL",
    "GR-025": "ARR or MRR missing on a SaaS pipeline deal",
    "GR-022": "Closed Won deal with a close date in the future",
    "GR-042": "Last-touch source missing on a closed deal",
    "GR-087": "Campaign name used more than once",
    "GR-186": "Hard-bounced email not suppressed",
    "GR-127": "Deal owned by an inactive user",
    "GR-129": "Open deal with no sales activity for too long",
    "GR-140": "Customer with no customer success owner",
    "GR-141": "Customer with no renewal date",
    "GR-006": "Lifecycle stage moved backwards",
    "GR-021": "Open deal with a close date in the past",
    "GR-085": "UTM campaign with no matching CRM campaign",
    "GR-101": "Country not in the standard two-letter code",
    "GR-080": "Campaign with no parent program tag",
    "GR-189": "Form fill that looks like a bot",
    "GR-300": "Closed-won opportunity with no booked ARR",
    "GR-301": "Opportunity with negative ARR",
    "GR-302": "Active opportunity with no pipeline stage",
    "GR-303": "Deal marked Closed Won without what a won deal needs",
    "GR-305": "Deal stuck in one stage longer than normal",
    "GR-306": "Late-stage opportunity with no recent activity",
    "GR-307": "Deal due to close this week with nothing behind it",
    "GR-308": "Deal moved between stages in a way the process does not allow",
    "GR-309": "Deal in a stage it does not meet the criteria for",
    "GR-310": "Proposal-stage deal with no proposal or quote",
    "GR-314": "MQL below the qualifying score",
    "GR-315": "SQL left open more than 14 days (not converted, recycled or disqualified)",
    "GR-123": "Closed Lost deal with no reason",
    "GR-180": "ICP fit cannot be worked out",
    "GR-047": "Touch definition not documented",
    "GR-043": "Touch outside the lookback window",
    "GR-311": "Negative adjustment not linked to its original opportunity",
    "GR-312": "Negative adjustment already counted in the original",
    "GR-313": "Negative adjustment entered more than once",
}


def problem_label(rule_id: Any, name: Any, origin: str = "catalog") -> str:
    """The label for a FAILING finding: the problem, not the passing condition.

    A customer's own rule keeps its name (their words). A Gohvio default uses
    PROBLEM_LABELS when its catalog name reads as the passing condition.
    """
    nm = str(name or rule_id or "").strip()
    if origin == "guardrail":
        return nm
    return PROBLEM_LABELS.get(str(rule_id or ""), nm)


def _flag_phrase(origin: str, label: str, n: int) -> str:
    """'fail your rule "X"' for a customer's rule (its name is the pass
    condition), 'are flagged by Gohvio's default "<problem>"' for a default."""
    if origin == "guardrail":
        return f"{_plural(n, 'fails', 'fail')} {_rule_phrase(origin, label)}"
    return f"{_plural(n, 'is', 'are')} flagged by {_rule_phrase(origin, label)}"


# ─── Duplicate-email evidence for Lumi (v66.58) ──────────────────────────────
#
# Dr Strange, live test 30 Sep 2026: Lumi told a user C-5018 and C-5028 share an
# email. They don't (…17@ vs …27@); she compared the MASKED sample, which hides
# the middle of every address. So when a duplicate-email check fires, Gohvio
# groups the flagged records by their full, unmasked email here, server side,
# and hands Lumi record IDs only. The emails themselves never leave.
DUP_EMAIL_RULE_IDS = frozenset({"GR-108", "SF-009", "LD-DUP-EMAIL"})
DUP_GROUPS_IN_PROMPT = 10
DUP_IDS_PER_GROUP = 5          # Hulk: 5,000 records on one email is one line, not 5,000 IDs
DUP_LINE_MAX_CHARS = 1500


_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9_.\-]{1,64}$")


def _safe_record_id(v: Any) -> Optional[str]:
    """The ID as text, or None when it is blank or looks like an email (an
    `id` column of addresses must not carry an email to the model)."""
    t = _text(v)
    if not t or "@" in t or EMAIL_RE.match(t):
        return None
    # v72.61 (Hulk) - an ID reaches Lumi's prompt, so only ID-shaped text does:
    # a cell holding a line break or a sentence falls back to "row N".
    if not _SAFE_ID_RE.match(t):
        return None
    return t


EXAMPLES_PER_FINDING = 3
EXAMPLES_LINE_MAX_CHARS = 1500


def example_ids(df: pd.DataFrame, rows: Iterable[Any], k: int = EXAMPLES_PER_FINDING,
                *, rows_only: bool = False) -> List[str]:
    """Up to `k` record IDs from rows a check itself flagged (v66.58).

    Lumi cited C-5005 and C-5018 for a date-order problem neither has, by
    reading the masked sample herself. Examples now come only from here: the
    file's record ID, else "row N" (Excel row). An ID that looks like an email
    is never used. Empty when no safe label exists.
    """
    head = sorted([r for r in rows if r in df.index], key=_label_key)[:k]
    if not head:
        return []
    # rows_only: the guardrail block carries no record identifiers (v44.0).
    id_c = None if rows_only else find_col(df, "record_id")
    ids = [_safe_record_id(df.at[i, id_c]) for i in head] if id_c is not None else []
    if id_c is None or any(x is None for x in ids):
        ids = [f"row {r}" for r in _sheet_rows(df, head)]
    return ids


def duplicate_email_groups(df: pd.DataFrame, flagged_rows: Iterable[Any]) -> Optional[Dict[str, Any]]:
    """{column, groups: [{ids, size}], total_groups, total_records} or None.

    Groups every record whose normalised email (strip, lower case: the same as
    GR-108) equals that of a flagged record. IDs from the file's record-ID
    column, else "row N" (Excel row); at most DUP_IDS_PER_GROUP per group, with
    `size` the full count. Never returns an email.
    """
    email_c = ce.resolve_col(df, "email") or find_col(df, "email")
    flagged = [r for r in flagged_rows if r in df.index]
    if email_c is None or not flagged:
        return None
    norm = df[email_c].fillna("").astype(str).str.strip().str.lower()
    norm = norm.mask(norm.isin(_BLANK_TOKENS), "")
    keys = {norm.at[r] for r in flagged} - {""}
    id_c = find_col(df, "record_id")
    by_key: Dict[str, List[Any]] = {}
    for i, k in norm.items():
        if k in keys:
            by_key.setdefault(k, []).append(i)
    groups: List[Dict[str, Any]] = []
    for members in by_key.values():
        if len(members) < 2:
            continue
        members = sorted(members, key=_label_key)
        head = members[:DUP_IDS_PER_GROUP]
        ids = [_safe_record_id(df.at[i, id_c]) for i in head] if id_c is not None else []
        if id_c is None or any(x is None for x in ids):
            ids = [f"row {r}" for r in _sheet_rows(df, head)]
        groups.append({"ids": ids, "size": len(members), "_first": _label_key(members[0])})
    if not groups:
        return None
    groups.sort(key=lambda g: g.pop("_first"))
    return {"column": str(email_c), "groups": groups, "total_groups": len(groups),
            "total_records": sum(g["size"] for g in groups)}


# ─── The money box, as three bullets ────────────────────────────────────────
#
# v62.56 (Emily, 30 Sep 2026): "The analysis for 'revenue at risk' ... is too
# long. Put it in bullet points: what's the cause (call out the numbers), why,
# how to fix it." Each bullet is one line built from figures already in this
# payload and text already on the rule (its name, its suggested fix). No model
# call, no percent, no em-dash. A bullet with nothing true to say is left out,
# never filled with a generic sentence.

# v62.56 (Dr Strange, agent round) - the "why" bullet names the dollar figure
# when there is one, and falls back to the records when there is not.
WHY_MONEY = {
    PIPELINE: "The {d} counts toward your pipeline, so that number is not reliable until they are fixed.",
    FORECAST: "The {d} sits in your forecast, so the forecast is not reliable until they are fixed.",
    BOOKINGS: "The {d} is counted as booked revenue, so that number is not reliable until they are fixed.",
}
WHY_RECORDS = ("These {n} {noun} feed your {metric} reports, so those reports are "
               "not reliable until they are fixed.")
METRIC_WORD = {PIPELINE: "pipeline", FORECAST: "forecast", BOOKINGS: "bookings"}

# Singular of every plural noun the bullets use. Written out, not derived: an
# English plural rule gets "opportunities" wrong.
_SINGULAR = {"opportunities": "opportunity", "deals": "deal", "leads": "lead",
             "contacts": "contact", "accounts": "account", "records": "record",
             "registrants": "registrant", "closed-won deals": "closed-won deal"}


def record_noun(df: pd.DataFrame, lt: Dict[str, Any], metric: str) -> Tuple[str, str]:
    """(singular, plural) for the records a Bucket A sentence talks about.

    v62.56 (Dr Strange): the money sentences said "opportunities" on every file,
    so a lead list read as if it held deals. The noun now comes from the list
    type. A lead-or-contact or unrecognised list is narrowed by its own column
    names (a "Contact ..." column says contacts, "Lead ..." says leads, an
    "Account ..." column with no email says accounts), else "records".
    """
    if metric == BOOKINGS:
        many = "closed-won deals"
    elif lt.get("type") in ("opportunity", "bookings"):
        many = "opportunities"
    elif lt.get("type") in ("mql_sql", "ad_leads"):
        many = "leads"
    elif lt.get("type") == "event":
        many = "registrants"
    else:
        cols = [_norm(c) for c in df.columns]
        has_email = any("email" in c for c in cols)
        if any(c.startswith("contact") for c in cols):
            many = "contacts"
        elif any(c.startswith("lead") for c in cols):
            many = "leads"
        elif any(c.startswith("account") for c in cols) and not has_email:
            many = "accounts"
        else:
            many = "records"
    return _SINGULAR[many], many


def _one_line(text: Any) -> Optional[str]:
    """The first sentence of `text`, cleaned for a bullet, or None.

    Em and en dashes become commas. A sentence carrying a percent sign is
    dropped rather than edited, because rewriting a number is inventing one.
    """
    t = " ".join(str(text or "").split())
    if not t:
        return None
    for dash in (" \u2014 ", " \u2013 "):
        t = t.replace(dash, ", ")
    t = t.replace("\u2014", ", ").replace("\u2013", "-")
    cut = re.search(r"[.!?](\s|$)", t)
    if cut:
        t = t[:cut.start() + 1]
    t = t.strip()
    if not t or "%" in t:
        return None
    if t[-1] not in ".!?":
        t += "."
    return t[:1].upper() + t[1:]


def _whose(origin: str) -> str:
    return "your rule" if origin == "guardrail" else "Gohvio's starter rule"


def money_explain(metric: str, records: int, dollars: float, priced: int,
                  rules: Sequence[Dict[str, Any]], one: str, many: str) -> Dict[str, str]:
    """{cause, why, fix} for one Bucket A metric. Keys with no data are absent.

    `priced` is how many of the `records` carry a positive amount. The dollar
    figure is only ever attached to those: "152 leads worth $12M" when 61 of
    them hold all of it would overstate the breadth (Dr Strange).
    """
    out: Dict[str, str] = {}
    if records <= 0 or not rules:
        return out
    lead = rules[0]
    name = str(lead.get("problem") or lead.get("name") or lead.get("rule_id") or "").strip()
    catalog_lead = lead.get("origin", "") != "guardrail"
    named = bool(name) and "%" not in name and "\u2014" not in name
    whose = _whose(lead.get("origin", ""))
    has_money = priced > 0 and dollars > 0
    all_priced = has_money and priced >= records
    subject = (f"{records:,} {_plural(records, one, many)}"
               + (f" worth {money(dollars)}" if all_priced else ""))
    verb = _plural(records, "breaks", "break")
    if len(rules) == 1:
        if named and catalog_lead:
            cause = (f"{subject} {_plural(records, 'is', 'are')} flagged by "
                     f"{whose} \"{name}\".")
        else:
            cause = (f"{subject} {verb} {whose} \"{name}\"." if named
                     else f"{subject} {verb} one rule.")
    else:
        cause = f"{subject} {verb} {len(rules)} rules."
    if has_money and not all_priced:
        cause += (f" {priced:,} of them {_plural(priced, 'has', 'have')} an amount, "
                  f"worth {money(dollars)}.")
    if len(rules) > 1 and named:
        cause += (f" The most common is {whose} \"{name}\" "
                  f"({int(lead.get('records') or 0):,} of them).")
    out["cause"] = cause
    if has_money and metric in WHY_MONEY:
        out["why"] = WHY_MONEY[metric].format(d=money(dollars))
    elif metric in METRIC_WORD:
        out["why"] = WHY_RECORDS.format(n=f"{records:,}", noun=_plural(records, one, many),
                                        metric=METRIC_WORD[metric])
    fix = _one_line(lead.get("suggested_fix"))
    if fix:
        if len(rules) > 1:
            # The fix belongs to the most common rule, so say which records it
            # covers. Lower-case the opening word unless it is a name or an
            # acronym ("HubSpot", "SQL").
            first = fix.split(" ", 1)[0]
            if not any(c.isupper() for c in first[1:]):
                fix = fix[:1].lower() + fix[1:]
            fix = f"Start with those {int(lead.get('records') or 0):,}: {fix}"
        out["fix"] = f"{fix} Then run the scan again."
    return out


# ─── Under-reported money (Emily, 5 Oct 2026) ────────────────────────────────
#
# "$0 of your $13M pipeline needs review" read as all clear on a file where her
# own rule flagged 13 stage-3 opportunities with no amount. When every flagged
# row has $0 or a blank in the money column, the headline says the metric may be
# under-reported instead, from counts and the stated total only. No dollar
# figure is ever estimated for the missing values (business-risk-score skill:
# never invent a dollar figure).

def _no_value(v: Any) -> bool:
    """A money cell that adds nothing to pipeline: blank, zero, text, or a
    negative (Prof Xavier: one negative row brought back "$0 of your $13M").
    Same rule as _amount, which already refuses a negative as pipeline."""
    return _amount(v) == 0


def _shared_stage(df: pd.DataFrame, rows: Sequence[Any], lead: Dict[str, Any],
                  customer_rules: Sequence[Dict[str, Any]]) -> Optional[str]:
    """"in stage 3" when the lead rule's conditions name the stage column AND
    every flagged row holds the same stage value in the data, else None. The
    value printed is read from the rows, never from the rule."""
    stage_c = find_col(df, "stage")
    if not stage_c or not rows or lead.get("origin") != "guardrail":
        return None
    cols = list(df.columns)
    names_stage = False
    for r in customer_rules or []:
        if not isinstance(r, dict) or str(r.get("rule_id")) != str(lead.get("rule_id")):
            continue
        conds = list(r.get("conditions") or []) or [{"column": r.get("column"),
                                                     "value": r.get("value")}]
        for c in conds:
            col = c.get("column") if isinstance(c, dict) else None
            if (col and not is_blank(c.get("value"))
                    and str(_resolve_rule_column(str(col), cols)) == str(stage_c)):
                names_stage = True
    if not names_stage:
        return None
    vals = {_text(df.at[i, stage_c]) for i in rows}
    if len(vals) != 1 or "" in vals:
        return None
    v = vals.pop()
    return f"in {v}" if v.lower().startswith("stage") else f"in stage {v}"


def underreported_text(metric: str, records: int, total: float, rules: Sequence[Dict[str, Any]],
                       one: str, many: str, money_column: str,
                       stage: Optional[str]) -> Tuple[str, str, Dict[str, str]]:
    """(line, detail, {cause, why, fix}) for a metric whose flagged rows all carry $0 or
    no value. Every figure is a count of rows or the metric's own total."""
    lead = rules[0]
    word = METRIC_WORD.get(metric, METRIC_LABEL[metric])
    nouns = _plural(records, one, many)
    phrase = _flag_phrase(lead["origin"], lead["problem"], records)
    if len(rules) == 1:
        line = (f"Your {METRIC_LABEL[metric]} may be under-reported: {records:,} {nouns} "
                f"that {phrase} {_plural(records, 'carries', 'carry')} no {word} value.")
        what = phrase
    else:
        line = (f"Your {METRIC_LABEL[metric]} may be under-reported: {records:,} {nouns} "
                f"that your rules flag {_plural(records, 'carries', 'carry')} no {word} value, "
                f"led by {_rule_phrase(lead['origin'], lead['problem'])} "
                f"({int(lead['records']):,} of them).")
        what = f"{_plural(records, 'fails', 'fail')} at least one of {len(rules)} rules"
    where = f" {stage}" if stage else ""
    has = _plural(records, "has", "have")
    cause = f"{records:,} {nouns}{where} {what} and {has} $0 or no value in {money_column}."
    detail = f"{records:,} {nouns}{where} {has} $0 or no value in {money_column}."
    leaves = "leave" if metric == BOOKINGS else "leaves"
    it = "they are" if metric == BOOKINGS else "it is"
    why = (f"Your {money(total)} {METRIC_LABEL[metric]} {leaves} these out, so {it} "
           "likely understated.")
    fix = _one_line(lead.get("suggested_fix"))
    if fix:
        fix = f"{fix} Then run the scan again."
    else:
        fix = (f"Add the amount to this {one} in your CRM, then scan again." if records == 1
               else f"Add the amount to each of these {many} in your CRM, then scan again.")
    return line, detail, {"cause": cause, "why": why, "fix": fix}


def _duplicate_rules(rules: Dict[Tuple[str, str], Dict[str, Any]],
                     customer_rules: Sequence[Dict[str, Any]]) -> List[Tuple[Tuple[str, str], Dict[str, Any]]]:
    """(key, saved rule) for each of her duplicate rules among this metric's rules."""
    saved = {str(r.get("rule_id")): r for r in customer_rules or []
             if isinstance(r, dict) and str(r.get("rule_type") or "").strip().lower() == "duplicate"}
    return [(k, saved[k[1]]) for k in sorted(rules) if k[0] == "guardrail" and k[1] in saved]


def _duplicate_excess(df: pd.DataFrame, rows: Iterable[Any], mcol: Any) -> float:
    """Dollars counted more than once. A duplicate rule's finding already
    carries only the copies beyond the first in each group (main.py,
    engine.duplicate_breakdown()["redundant"]), so their dollars are the
    double count: the same rows, and the same figure, as the issue log's
    "double-counted" (Prof Xavier, GitHub review of 9c4a4e0)."""
    if mcol is None:
        return 0.0
    return float(sum(_amount(df.at[i, mcol]) for i in sorted(rows, key=_label_key)))


def _dup_key(df: pd.DataFrame, rule: Dict[str, Any]) -> Optional[pd.Series]:
    """Her duplicate rule's key for every row, normalised as the engine does.
    None when the file lacks a key column."""
    from .rules_engine import _norm_key_series
    cols = [_resolve_rule_column(str(c), list(df.columns)) for c in (rule.get("key_columns") or [])]
    if not cols or any(c is None or c not in df.columns for c in cols):
        return None
    key = _norm_key_series(df[cols[0]])
    for c in cols[1:]:
        key = key + "\x1f" + _norm_key_series(df[c])
    return key


def _copies_equal(df: pd.DataFrame, extra: Iterable[Any], rule: Dict[str, Any],
                  mcol: Any, pop: Optional[Set[Any]] = None) -> bool:
    """True when every extra copy carries the same amount as every other row
    sharing its key in this file. Only then is "the extra copies' dollars"
    the overstatement whichever copy is real. A key column the file lacks:
    False, never a guess."""
    extra = list(extra)
    if mcol is None or not extra:
        return False
    key = _dup_key(df, rule)
    if key is None:
        return False
    extra_set = set(extra)
    for i in extra:
        members = key.index[key == key.at[i]]
        # A group whose every row came as an extra copy has no first copy left
        # out: the scan did not reduce it, so it proves nothing (Prof Xavier).
        if all(j in extra_set for j in members):
            return False
        # Copies in different money groups (one Closed Won, one open): which
        # number is over depends on which copy is real, so unproven (Prof Xavier).
        if pop is not None and any(j not in pop for j in members):
            return False
        if len({_amount(df.at[j, mcol]) for j in members}) != 1:
            return False
    return True


_DIRECTION_WORD = {"high": "inflated", "low": "understated", "unknown": "off"}
_REASON_WORD = {PIPELINE: "pipeline", FORECAST: "forecast", BOOKINGS: "revenue",
                SALES_TARGETS: "sales targets"}


def reasons_headline(bucket_a: Sequence[Dict[str, Any]],
                     bucket_b: Sequence[Dict[str, Any]]) -> Optional[str]:
    """The Dashboard's one headline over its reasons (v88.07). Each metric's
    word comes from its reasons: all too high -> "inflated", all too low ->
    "understated", mixed or unproven -> "off". The reasons are the same lines
    the Dashboard numbers: money lines with records, error lines except
    attribution."""
    per: Dict[str, Set[str]] = {}
    for b in bucket_a:
        if int(b.get("records") or 0) > 0:
            per.setdefault(b["metric"], set()).add(b.get("direction") or "unknown")
        elif int(b.get("split_records") or 0) > 0:
            per.setdefault(b["metric"], set()).add("unknown")
    for b in bucket_b:
        if b["metric"] != ATTRIBUTION:
            per.setdefault(b["metric"], set()).add("unknown")
    if not per:
        return None
    groups: Dict[str, List[str]] = {}
    for m in (PIPELINE, FORECAST, BOOKINGS, SALES_TARGETS):
        if m in per:
            d = next(iter(per[m])) if len(per[m]) == 1 else "unknown"
            groups.setdefault(d, []).append(_REASON_WORD[m])

    def _and(ws: List[str]) -> str:
        return ws[0] if len(ws) == 1 else ", ".join(ws[:-1]) + " and " + ws[-1]
    parts = [f"{_and(groups[d])} may be {_DIRECTION_WORD[d]}"
             for d in ("high", "low", "unknown") if d in groups]
    return "Your " + "; your ".join(parts)


# ─── How a needs-review figure was worked out (v102.36) ──────────────────────
#
# Emily, 12 Nov 2026: the Dashboard said "$53M of your $85M forecast needs
# review" and Lumi could not say how. Every figure on screen must trace to the
# code that computed it, and Lumi must be able to explain it. This builds that
# explanation from the same rows and amounts build_headline() used: the
# definition of the number, its denominator, and the dollars and largest
# records behind each reason. Nothing here changes which rows count.

# The guardrail levels as the Guardrails page names them (index.html
# RULE_SEVERITY_OPTIONS), keyed by the business impact main.py maps them to
# (_SEV_TO_IMPACT) and IMPACT_TO_METRIC reads.
LEVEL_WORD = {3: "Pipeline", 4: "Forecast", 5: "Revenue"}
METRIC_LEVEL = {PIPELINE: "Pipeline", FORECAST: "Forecast", BOOKINGS: "Revenue"}
TOP_RECORDS_PER_REASON = 3
TOP_RECORDS_OVERALL = 5
RULE_LOGIC_MAX = 300


def _feeds_because(f: Dict[str, Any], m: str, origin: str) -> str:
    """Why finding `f` counts against metric `m`: the level it is saved at
    (v102.37: the only way a guardrail counts against a number)."""
    level = LEVEL_WORD.get(int(f.get("business_impact") or 0))
    if origin == "guardrail" and level:
        return f"it is saved at the {level} level"
    return f"Gohvio's catalog maps this check to your {METRIC_LABEL[m]}"


def _rule_logic(rule: Optional[Dict[str, Any]]) -> str:
    """The saved rule's logic in the engine's own words (main._rule_logic's
    describe(), so Lumi and the Guardrails tab read one sentence). "" when it
    cannot be built: a blank line beats a wrong one."""
    if not isinstance(rule, dict):
        return ""
    try:
        from .rules_engine import RulesEngine
        text = RulesEngine().add_rule_from_dict(
            dict(rule, rule_id=rule.get("rule_id") or "tmp")).describe() or ""
    except Exception:
        return ""
    text = " ".join(str(text).split())
    return text if len(text) <= RULE_LOGIC_MAX else ""


def guardrail_trace(r: Dict[str, Any], saved: Optional[Dict[str, Any]],
                    owners: Optional[Dict[str, str]], kept: frozenset,
                    titles: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """v102.37 (Emily, 12 Nov 2026): "each guardrail should be traceable to
    rule, evidence, business impact and accountable owner." The rule and owner
    half of that, from what she saved (ownership.owner_for: the department's
    owner, never inferred). Evidence and dollars are added by the caller."""
    from . import ownership as own
    # owner_known False: the owners could not be read, so nothing is said about
    # the owner rather than a false "none named" (Prof Xavier).
    # owner (the name) is for the customer's own screen; owner_lumi is the
    # title-only sentence, the one thing about the owner Lumi reads (v113.72,
    # D-20261113-11).
    out = {"logic": "", "rule_type": "", "columns": [], "level": "", "owner": "", "owner_department": "",
           "owner_title": "", "owner_lumi": "", "owner_known": owners is not None}
    if r.get("origin") != "guardrail" or not isinstance(saved, dict):
        return out
    out["logic"] = _rule_logic(saved)
    out["rule_type"] = str(saved.get("rule_type") or "validation").strip().lower()
    out["columns"] = _customer_rule_columns(saved)
    out["level"] = LEVEL_WORD.get(int(r.get("business_impact") or 0), "")
    if owners is not None:
        person, dept = own.owner_for(saved, owners, kept or frozenset())
        out["owner"], out["owner_department"] = person, dept
        out["owner_title"] = ({d.lower(): t for d, t in (titles or {}).items()}.get(dept.lower(), "")
                              if person and dept else "")
        out["owner_lumi"] = own.lumi_owner_clause(saved, owners, kept or frozenset(), titles).strip()
    return out


def guardrail_owners(rules: Optional[List[Dict[str, Any]]], owners: Optional[Dict[str, str]],
                     kept: Any = (), titles: Optional[Dict[str, str]] = None) -> Dict[str, Dict[str, Any]]:
    """v113.78 - who owns each saved guardrail's fix, keyed by rule id, so every
    finding card can name its owner, not only the ones behind a headline
    reason (Prof Xavier: business_impact 1-2 never reach a reason). The same
    guardrail_trace / ownership.owner_for the owner sentence uses.

    The name is for the customer's own screen. It sits in headline_v2 under
    "guardrail_owners", a key lumi_context() never reads (it copies named
    fields only), so Lumi never sees a name (D-20261113-11)."""
    out: Dict[str, Dict[str, Any]] = {}
    for rule in rules or []:
        if not isinstance(rule, dict):
            continue
        rid = str(rule.get("rule_id") or "").strip()
        if not rid or rid in out:
            continue
        t = guardrail_trace({"origin": "guardrail", "rule_id": rid}, rule, owners, frozenset(kept or ()), titles)
        out[rid] = {k: t[k] for k in ("owner", "owner_title", "owner_department", "owner_known")}
    return out


def _dec(v: Any) -> Decimal:
    """_amount() as an exact Decimal, so the parts add to the whole to the cent."""
    return Decimal(str(_amount(v)))


def _record_label(df: pd.DataFrame, i: Any) -> str:
    """The record ID example_ids() would print (never an email), else "row N"."""
    ids = example_ids(df, [i], k=1)
    return ids[0] if ids else f"row {i}"


def _top_records(df: pd.DataFrame, rows: Iterable[Any], mcol: Any, k: int) -> List[Dict[str, Any]]:
    """The `k` largest records by amount, ties by row order."""
    ranked = sorted(rows, key=lambda i: (-_dec(df.at[i, mcol]), _label_key(i)))[:k]
    return [{"record": _record_label(df, i),
             "dollars": float(_dec(df.at[i, mcol])),
             "display": money(float(_dec(df.at[i, mcol])))} for i in ranked]


def metric_breakdown(df: pd.DataFrame, m: str, mcol: Any, pop: Dict[str, Any],
                     rows: Iterable[Any], rules: Sequence[Dict[str, Any]],
                     rule_rows: Dict[Tuple[str, str], Set[Any]],
                     via: Dict[Tuple[str, str], str],
                     include_defaults: bool, lt: Dict[str, Any],
                     saved_rules: Optional[Dict[str, Dict[str, Any]]] = None,
                     owners: Optional[Dict[str, str]] = None,
                     kept: frozenset = frozenset(),
                     titles: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Definition, denominator and per-reason dollars for one bucket A number.

    Reconciles exactly: sum(reasons[].dollars) - overlap_dollars ==
    needs_review_dollars, because a record failing two reasons is counted once
    in the figure and once under each reason (overlap_dollars is the excess).
    """
    rows = sorted(set(rows), key=_label_key)
    stage_c = find_col(df, "stage")
    label = METRIC_LABEL[m]
    n_pop = len(pop["rows"])
    # The headline's own nouns (Dr Strange N2): "opportunities", "closed-won deals".
    one, many = record_noun(df, lt, m)
    deals = _plural(n_pop, one, many)
    the_n = "the one" if n_pop == 1 else f"the {n_pop:,}"
    if m == BOOKINGS:
        deal_word = "deal" if n_pop == 1 else "deals"
        population = (f"Your bookings are {the_n} {deal_word} marked Closed Won in the "
                      f"\"{stage_c}\" column.")
    else:
        where = (f"not marked closed in the \"{stage_c}\" column" if stage_c
                 else "in the file (it has no stage column, so none is treated as closed)")
        population = f"Your {label} is {the_n} {deals} {where}."
        if m == FORECAST:
            basis = [c for c in (find_col(df, "close_date"), find_col(df, "probability")) if c]
            population = (f"Your forecast is {the_n} {deals} {where}. "
                          f"Gohvio shows a forecast because the file has a "
                          f"{' and a '.join(chr(34) + str(c) + chr(34) for c in basis)} column "
                          "and at least one of your guardrails is saved at the Forecast level. "
                          "It is the plain sum of the amounts: Gohvio does not weight it by "
                          "probability or close date.")
    total = sum((_dec(df.at[i, mcol]) for i in pop["rows"]), Decimal(0))
    denominator = (f"The {money(float(total))} is the sum of the \"{mcol}\" column over "
                   f"{'that one' if n_pop == 1 else f'those {n_pop:,}'} {deals}. A blank, zero or negative amount adds nothing.")
    whose = "your own guardrails" if not include_defaults else "the checks"
    level = METRIC_LEVEL.get(m, "")
    art = "An" if one[:1] in "aeiou" else "A"
    # v102.37 - only the level she saved ties a guardrail to a number.
    rule = (f"{art} {one} counts as needing review when it fails at least one of {whose}"
            + (f" saved at the {level} level" if level and not include_defaults
               else f" that feeds your {label}") + ". "
            f"A guardrail saved at another level never counts here. "
            f"Its whole amount in \"{mcol}\" counts once, however many rules it fails.")

    reasons = []
    for r in rules:
        key = (r["origin"], str(r["rule_id"]))
        rr = sorted(rule_rows.get(key, set()), key=_label_key)
        d = sum((_dec(df.at[i, mcol]) for i in rr), Decimal(0))
        because = via.get(key, "")
        trace = guardrail_trace(r, (saved_rules or {}).get(str(r["rule_id"])), owners, kept, titles)
        reasons.append({"rule_id": r["rule_id"], "name": r["name"], "problem": r["problem"],
                        "origin": r["origin"], "records": len(rr),
                        "dollars": round(float(d), 2), "display": money(float(d)),
                        "feeds_because": because, **trace,
                        "top_records": _top_records(df, rr, mcol, TOP_RECORDS_PER_REASON)})
    reasons.sort(key=lambda x: (-x["dollars"], -x["records"], x["origin"], str(x["rule_id"])))
    counts: Dict[Any, int] = {}
    for key, rr in rule_rows.items():
        for i in rr:
            counts[i] = counts.get(i, 0) + 1
    overlap = sum((_dec(df.at[i, mcol]) * (c - 1) for i, c in counts.items() if c > 1),
                  Decimal(0))
    figure = sum((_dec(df.at[i, mcol]) for i in rows), Decimal(0))
    return {
        "definition": f"{population} {rule}",
        "denominator": denominator,
        "money_column": str(mcol),
        "needs_review_dollars": round(float(figure), 2),
        "total_dollars": round(float(total), 2),
        "noun_one": one, "noun_many": many,
        "records": len(rows), "population_records": n_pop,
        "reasons": reasons,
        "overlap_dollars": round(float(overlap), 2),
        "overlap_records": sum(1 for c in counts.values() if c > 1),
        "top_records": _top_records(df, rows, mcol, TOP_RECORDS_OVERALL),
    }


def rule_logic_sentence(rule_type: Any, logic: str) -> str:
    """v113.82 (Emily, 25 Nov 2026: "she'll be explaining it wrong which will
    break the trust") - the rule's logic with the lead the engine's reporting
    makes true. describe() lists only the conditions; a validation rule flags
    the records that FAIL them, a flag or duplicate rule the records that MATCH,
    a definition counts the records that match (rules_engine._reported_mask,
    _MATCH_REPORTING). Read from the engine, so a change there changes this.
    The same three cases as the review card's ruleLogicLead (index.html)."""
    try:
        rt = _RuleType(str(rule_type or "validation").strip().lower())
    except ValueError:
        rt = _RuleType.VALIDATION
    text = f'"{logic}"'
    if rt == _RuleType.DUPLICATE and rt in _MATCH_REPORTING:
        return f"{text}: flags the records that match"   # describe() already says "Duplicate when ... match"
    if rt not in _MATCH_REPORTING:
        return f"flags a record unless {text}"
    if rt == _RuleType.DEFINITION:
        return f"counts a record when {text}"
    return f"flags a record when {text}"


def rule_sentence(rule: Optional[Dict[str, Any]], logic: Optional[str] = None,
                  rule_type: Any = None) -> str:
    """v113.82 - THE one place a rule's logic becomes words for Lumi or a
    customer (third time this defect appeared: one source now). The saved
    rule's describe() (or the logic already computed from it), quote-safe on
    one line, with the lead the engine's reporting makes true. "" when there
    is no logic: a blank line beats a wrong one."""
    text = logic if logic is not None else _rule_logic(rule)
    text = " ".join(str(text or "").split()).replace('"', "'")
    if not text:
        return ""
    return rule_logic_sentence(rule_type or (rule or {}).get("rule_type"), text)


def _trace_text(r: Dict[str, Any]) -> str:
    """Rule, evidence columns and owner for one reason, for Lumi (v102.37).
    Her own text (rule logic, column names, owner) is quoted."""
    if r.get("origin") != "guardrail":
        return ""
    def q(v: Any) -> str:
        # One line, no double quote, so her text cannot close its quotes or add
        # a line to Lumi's context (Hulk L1).
        return " ".join(str(v or "").split()).replace('"', "'")
    parts = []
    if r.get("logic"):
        parts.append(" Rule: " + rule_sentence(None, r["logic"], r.get("rule_type")) + ".")
    if r.get("columns"):
        parts.append(" Columns it reads: " + ", ".join(f'"{q(c)}"' for c in r["columns"][:6]) + ".")
    # v113.72 (D-20261113-11) - the owner's title only, never the name: the
    # sentence ownership.lumi_owner_clause wrote (already quote-safe).
    if r.get("owner_known") and r.get("owner_lumi"):
        parts.append(" " + r["owner_lumi"])
    return "".join(parts)


def breakdown_lines(b: Dict[str, Any]) -> List[str]:
    """The breakdown as Lumi-context lines. Every figure is from metric_breakdown()."""
    bd = b.get("breakdown") or {}
    if not bd or not bd.get("records"):
        return []
    label = b.get("label") or ""
    m_is_bookings = b.get("metric") == BOOKINGS
    one, many = bd.get("noun_one") or "record", bd.get("noun_many") or "records"
    # The forecast built from exactly the pipeline's records: one breakdown, not
    # two that read as twice the money (Prof Xavier).
    if b.get("same_as"):
        return [f"How the {label} figure was worked out: the same records, reasons and "
                f"dollars as the {b['same_as']} breakdown. {bd['definition']}"]
    out = [f"How the {label} figure was worked out: {bd['definition']} {bd['denominator']}"]
    for r in (bd.get("reasons") or [])[:5]:
        # IDs only, never a record's own amount (Hulk): from a connected CRM, the
        # model receives counts and check summaries, not record contents (Trust Center).
        top = ", ".join(t["record"] for t in r.get("top_records") or [])
        out.append(f"{label} reason: {_rule_phrase(r['origin'], r['problem'])}: {r['records']:,} "
                   f"{_plural(r['records'], one, many)}, {r['display']}"
                   + (f", counted because {r['feeds_because']}" if r.get("feeds_because") else "")
                   + (f". Largest by amount: {top}" if top else "") + "."
                   + _trace_text(r))
    more = len(bd.get("reasons") or []) - 5
    if more > 0:
        out.append(f"{label}: {more} smaller {_plural(more, 'reason', 'reasons')} not listed.")
    if bd.get("overlap_records") and bd.get("overlap_dollars") is not None:
        out.append(f"{label}: {bd['overlap_records']:,} "
                   f"{_plural(bd['overlap_records'], one + ' fails', many + ' fail')} more than "
                   f"one reason, so the reasons' dollars overlap by {money(bd['overlap_dollars'])} "
                   f"and add to more than the {money(bd['needs_review_dollars'])}. Never add them up.")
    top = ", ".join(t["record"] for t in bd.get("top_records") or [])
    if top:
        what = many if m_is_bookings else f"{label} {many}"
        out.append(f"Largest {what} needing review, by amount: {top}.")
    return out


def _metric_note(m: str, rows: Set[Any], cw_uncounted: Set[Any], df: pd.DataFrame,
                 lt: Dict[str, Any]) -> str:
    """One plain sentence under a number's line: how the forecast is built, or
    which closed-won deals bookings leaves out (v102.37, Vision)."""
    if m == FORECAST:
        return ("Your forecast here is the plain total of your open deals: not weighted by "
                "probability, not filtered by close date. It is shown because a guardrail is "
                "saved at the Forecast level.")
    if m == BOOKINGS:
        k = len(set(cw_uncounted) - set(rows))
        if k:
            one, many = record_noun(df, lt, BOOKINGS)
            return (f"{k:,} {_plural(k, one, many)} failed a guardrail saved at the Pipeline or "
                    f"Forecast level. {_plural(k, 'It is', 'They are')} not counted here: a "
                    "guardrail counts only against the number its level names.")
    return ""


def _has_forecast_rule(customer_rules: Iterable[Dict[str, Any]]) -> bool:
    """A switched-on guardrail saved at the Forecast level (severity "error")."""
    return any(isinstance(r, dict) and str(r.get("severity") or "").lower() == "error"
               and r.get("enabled", True) for r in customer_rules or [])


# v113.54 (Emily, 17 Nov 2026: "I'm not seeing closed-won ARR") - its own
# figure next to bookings. The signed sum of the ARR column on Closed Won rows,
# as exported (a negative ARR, a credit, is included as written); per currency
# on a list in more than one currency, never added across them. Each figure is
# labelled with its column's name; neither is ever called "new ARR" (Vision).
ARR_COLUMNS = ("arr", "annual_recurring_revenue")
INCREMENTAL_ARR_COLUMNS = ("incremental_arr",)
TCV_COLUMNS = ("tcv", "amount_tcv", "tcv_amount", "total_contract_value")


def _won_sum(df: pd.DataFrame, col: Any, won: Sequence[Any], mixed: bool) -> Optional[Dict[str, Any]]:
    """One labelled closed-won figure from `col`: signed, per currency when mixed."""
    rows = [i for i in won if not is_blank(df.at[i, col])]
    if not rows:
        return None
    n, blank = len(rows), len(won) - len(rows)
    deals = (_plural(n, "closed-won deal", "closed-won deals")
             + (f" with a value ({blank:,} more {_plural(blank, 'has', 'have')} none)" if blank else ""))
    what = f"Closed-won {col} (the {col} column)"
    if mixed:
        totals = _ccy.totals_by_currency(df, rows, col)
        k = len([c for c in totals if c])
        return {"column": str(col), "records": n, "total": None, "display": "", "mixed_currency": True,
                "by_currency": [{"code": c or None, "total": round(e["total"], 2),
                                 "display": _ccy.format_amount(e["total"], c or None),
                                 "records": e["records"]} for c, e in totals.items()],
                "line": (f"{what} on {n:,} {deals}, by currency: "
                         f"{_ccy.totals_line(totals, 'deal', 'deals')}. "
                         + _ccy.mixed_sentence(f"closed-won {col}", k, singular=True))}
    total = sum((_dec(df.at[i, col]) for i in rows), Decimal(0))
    return {"column": str(col), "records": n, "total": round(float(total), 2),
            "display": money(float(total)), "mixed_currency": False, "by_currency": None,
            "line": f"{what} is {money(float(total))} across {n:,} {deals}."}


def bookings_count(df: pd.DataFrame, rows: Sequence[Any], col: Any) -> Dict[str, Any]:
    """v113.54 (Dr Strange B1) - one bookings count for every place that says
    it: the closed-won deals, how many add to bookings (a positive amount),
    and why the rest do not (credits, no amount). `phrase` is empty when
    every deal counts, so a clean file reads as before."""
    n = len(rows)
    counted = sum(1 for i in rows if _amount(df.at[i, col]) > 0)
    credits = sum(1 for i in rows if rs._to_number(df.at[i, col]) < 0)
    nil = n - counted - credits
    out = []
    if credits:
        out.append(f"{credits:,} {_plural(credits, 'credit', 'credits')} (negative amount)")
    if nil:
        out.append(f"{nil:,} with no amount")
    phrase = (f"{n:,} closed-won {_plural(n, 'deal', 'deals')}, {counted:,} counted in bookings, "
              + " and ".join(out) + " left out") if out else ""
    return {"deals": n, "counted": counted, "credits": credits, "no_amount": nil, "phrase": phrase}


def bookings_label(df: pd.DataFrame, col: Any, rows: Sequence[Any]) -> str:
    """'Bookings Amount (total contract value)' when the bookings column equals
    the TCV column on every won row that has both; else the column's name."""
    tcv = next((c for c in df.columns if _norm(c) in TCV_COLUMNS), None)
    if tcv is None or tcv == col:
        return str(col)
    both = [i for i in rows if not is_blank(df.at[i, col]) and not is_blank(df.at[i, tcv])]
    if both and all(_dec(df.at[i, col]) == _dec(df.at[i, tcv]) for i in both):
        return f"{col} (total contract value)"
    return str(col)


def closed_won_arr(df: pd.DataFrame, bookings_col: Any = "auto") -> Optional[Dict[str, Any]]:
    """{column, records, total, display, by_currency, line, incremental,
    reconcile} or None when the file has no ARR column, no stage column or no
    Closed Won row with an ARR value. `bookings_col` (the column bookings read)
    adds the sentence that reconciles the two populations (Vision)."""
    stage_c = find_col(df, "stage")
    arr_c = next((c for c in df.columns if _norm(c) in ARR_COLUMNS), None)
    if stage_c is None or arr_c is None:
        return None
    if bookings_col == "auto":
        bookings_col = (bucket_a_populations(df)["populations"].get(BOOKINGS) or {}).get("column")
    won = [i for i in df.index if ce.is_closed_won(df.at[i, stage_c])]
    mixed = _ccy.is_mixed(df)
    out = _won_sum(df, arr_c, won, mixed)
    if out is None:
        return None
    inc_c = next((c for c in df.columns if _norm(c) in INCREMENTAL_ARR_COLUMNS), None)
    inc = _won_sum(df, inc_c, won, mixed) if inc_c is not None else None
    out["incremental"] = inc
    reconcile = ""
    if bookings_col is not None and bookings_col != arr_c:
        bc = bookings_count(df, won, bookings_col)
        if bc["phrase"]:
            label = bookings_label(df, bookings_col, won)
            reconcile = (f"Bookings, read from {label}: {bc['phrase']}."
                         + (f" Closed-won {arr_c} is net of the "
                            f"{_plural(bc['credits'], 'credit', 'credits')}." if bc["credits"] else ""))
    out["reconcile"] = reconcile
    out["line"] = " ".join(x for x in (out["line"], inc["line"] if inc else "", reconcile) if x)
    return out


def _money_intro(mixed: bool, codes: Sequence[str], cwa: Optional[Dict[str, Any]],
                 has_bookings: bool) -> str:
    """One short sentence for Lumi's intro: never more than one amount."""
    if mixed:
        what = " and ".join(x for x in ("Closed-won ARR" if cwa else "",
                                        "bookings" if has_bookings else "") if x) or "The amounts"
        return (f"{what[:1].upper() + what[1:]} {'is' if what == 'Closed-won ARR' else 'are'} in "
                f"{len(codes)} currencies, so I show them per currency, not as one figure.")
    if cwa and cwa.get("display"):
        return f"Closed-won ARR is {cwa['display']} across {cwa['records']:,} closed-won deals."
    return ""


def _money_detail(bucket_a: Sequence[Dict[str, Any]], cwa: Optional[Dict[str, Any]],
                  mixed: bool) -> List[str]:
    """The figures behind the intro's sentence, one line each, from the same
    computations as the headline. Empty when there is nothing to add."""
    out: List[str] = []
    if cwa:
        out.append(cwa["line"])
    for b in bucket_a:
        mix = b.get("currency_mix")
        if b.get("metric") == BOOKINGS and mix and mix.get("by_currency_line"):
            n = sum(int(x.get("records") or 0) for x in mix.get("by_currency") or [])
            out.append(f"Bookings by currency ({n:,} {_plural(n, 'deal', 'deals')} with a positive "
                       f"amount): {mix['by_currency_line']}.")
    if mixed and out:
        out.append(_ccy.FIX_OPTIONS)
    return out


def _mixed_currency_entry(df: pd.DataFrame, m: str, pop: Dict[str, Any], rows: Set[Any],
                          rules: Sequence[Dict[str, Any]], mcol: Any, one: str, many: str,
                          line: str, detail: str, span: Set[Any]
                          ) -> Tuple[str, str, Dict[str, str], Dict[str, Any]]:
    """v113.54 - one number's line, detail and bullets on a list in more than
    one currency: record counts only, and the amounts per currency code, never
    their sum (Emily, 17 Nov 2026). Supersedes D-20261116-04."""
    pop_rows = list(pop["rows"])
    n_pop = len(pop_rows)
    label = METRIC_LABEL[m]
    # Only rows that add something: a blank, zero or negative amount adds
    # nothing to the number, so it is not counted under a currency (Vision).
    totals = _ccy.totals_by_currency(df, [i for i in pop_rows if _amount(df.at[i, mcol]) > 0],
                                     mcol, amount=_amount)
    pop_codes = [k for k in totals if k]
    sentence = _ccy.mixed_sentence(label, len(pop_codes),
                                   pop_codes[0] if len(pop_codes) == 1 else None)
    flagged = _ccy.totals_by_currency(df, sorted(rows, key=_label_key), mcol, amount=_amount)
    k = len(rows)
    if k:
        line = (f"{k:,} of your {n_pop:,} {_plural(n_pop, one, many)} in your {label} "
                f"{_plural(k, 'needs', 'need')} review.")
        if len(rules) == 1:
            detail = (f"{k:,} {_plural(k, one, many)} "
                      f"{_flag_phrase(rules[0]['origin'], rules[0]['problem'], k)}.")
        elif rules:
            detail = (f"{k:,} {_plural(k, one, many)} {_plural(k, 'fails', 'fail')} at least "
                      f"one of {len(rules)} checks, led by "
                      f"{_rule_phrase(rules[0]['origin'], rules[0]['problem'])} "
                      f"({rules[0]['records']:,} records).")
    elif not span:
        line = (f"None of your {n_pop:,} {_plural(n_pop, one, many)} in your {label} "
                f"{_plural(n_pop, 'needs', 'need')} review.")
        detail = ""
    explain = money_explain(m, k, 0.0, 0, rules, one, many)

    def _rows_of(t: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
        return [{"code": c or None, "total": round(e["total"], 2),
                 "display": _ccy.format_amount(e["total"], c or None), "records": e["records"]}
                for c, e in t.items()]
    if m == BOOKINGS:
        bc = bookings_count(df, pop_rows, mcol)
        if bc["phrase"]:
            sentence = f"{sentence} {bc['phrase'][:1].upper() + bc['phrase'][1:]}."
    extra = {"currency_mix": {
        "codes": pop_codes, "sentence": sentence,
        "by_currency": _rows_of(totals), "by_currency_line": _ccy.totals_line(totals, one, many),
        "needs_review_by_currency": _rows_of(flagged),
        "needs_review_by_currency_line": _ccy.totals_line(flagged, one, many) if k else "",
    }}
    return line, detail, explain, extra


def _strip_cross_currency(b: Dict[str, Any], extra: Dict[str, Any]) -> None:
    """v113.54 - no figure on a bucket A entry that adds currencies together.
    Numbers become None, displays empty; the breakdown keeps its counts and
    names the mix with the per-currency totals."""
    b.update(extra)
    mix = extra["currency_mix"]
    b["note"] = " ".join(x for x in (mix["sentence"], b.get("note") or "") if x)
    for key in ("needs_review_dollars", "total_dollars", "counted_twice_dollars"):
        b[key] = None
    b["needs_review_display"] = b["total_display"] = ""
    bd = b.get("breakdown") or {}
    if bd:
        bd["denominator"] = (f"{mix['sentence']} By currency: {mix['by_currency_line']}."
                             if mix["by_currency_line"] else mix["sentence"])
        for key in ("needs_review_dollars", "total_dollars", "overlap_dollars"):
            bd[key] = None
        bd["top_records"] = []
        bd["currency_mix"] = True
        for r in bd.get("reasons") or []:
            r["dollars"] = None
            r["display"] = "amounts not added across currencies"
            r["top_records"] = []


def build_headline(df: pd.DataFrame, *,
                   findings: Sequence[Dict[str, Any]] = (),
                   customer_rules: Sequence[Dict[str, Any]] = (),
                   customer_rules_ran: int = 0,
                   catalog_rules_ran: Sequence[str] = (),
                   today: Optional[date] = None,
                   own_domains: Iterable[str] = (),
                   competitor_domains: Iterable[str] = (),
                   include_defaults: bool = False,
                   owners: Optional[Dict[str, str]] = None,
                   kept_owner_ids: Iterable[str] = (),
                   owner_titles: Optional[Dict[str, str]] = None,
                   skipped_rule_ids: Iterable[str] = ()) -> Dict[str, Any]:
    """The v2.0 company headline for one file. Pure function of its inputs.

    findings           finding dicts from the scan (Finding.to_dict()). Only the
                       customer's own guardrails (origin "guardrail") are read
                       unless include_defaults is set.
    customer_rules     the workspace's saved guardrails, for "does a rule of
                       theirs cover this subject".
    customer_rules_ran how many of their guardrails actually ran on this file.
    catalog_rules_ran  ids of catalog rules that were EVALUATED on this file.
    owners             v102.37 - {department: person} from ownership.view(), so
                       each reason names who fixes it. Never inferred.
    kept_owner_ids     v102.37 - ownership.view()["kept_ids"].
    owner_titles       v113.72 - ownership.view()["department_titles"]. Only
                       the title reaches Lumi, never the name (D-20261113-11).
    skipped_rule_ids   v102.37 - her rules that could not run on this file
                       (custom_rules_skipped_detail). A Forecast-level rule
                       that did not run ties nothing to the forecast.
    include_defaults   v72.61 - False everywhere in production. Emily, 4 Oct
                       2026 (D-20261004-01): only rules on the Guardrails page
                       score anything. The LD-* list signals, the GR-315
                       stale-SQL check and every catalog finding are off, and
                       are offered as templates instead (catalog_templates).
                       True keeps the pre-v72.61 behaviour for the unit tests
                       of the signals themselves.
    """
    today = today or date.today()
    n = int(len(df))
    lt = detect_list_type(df)
    noun = lt["noun"]
    covered = covered_columns(customer_rules, df)

    # ── Signals, and the stale-SQL default when the catalog did not run it ──
    signals, coverage, footnotes = run_signals(
        df, lt["type"], today=today, own_domains=own_domains,
        competitor_domains=competitor_domains)

    findings = [dict(f) for f in (findings or []) if isinstance(f, dict)]
    ran_ids = set(catalog_rules_ran or [])
    if not include_defaults:
        # v72.61 - her rules only. No list signal, no catalog finding, no
        # injected GR-315, no "not counted" hygiene footnote: each of those is
        # Gohvio's judgement, and none of them is on her Guardrails page.
        signals, footnotes, ran_ids = [], [], set()
        findings = [f for f in findings if f.get("origin") == "guardrail"]
    if (include_defaults and "GR-315" not in ran_ids
            and not any(f.get("rule_id") == "GR-315" for f in findings)):
        # The CRM catalog only runs on files the source detector calls CRM. An
        # SQL export it does not recognise still gets the 14-day check, through
        # the SAME evaluator, so the two paths cannot disagree about the window.
        try:
            res = ce.gr315_stale_sql({"All": df}, datetime.combine(today, datetime.min.time()))
        except Exception:
            res = {"status": "INCONCLUSIVE"}
        if res.get("status") == "EVALUATED":
            ran_ids.add("GR-315")
            rows = list(res.get("rows") or [])
            if rows:
                findings.append({
                    "rule_id": "GR-315", "name": ce.GR315_NAME, "origin": "catalog",
                    "business_impact": 3, "confidence": 4,
                    "affected_rows": rows, "records_affected": len(rows),
                    "sheet_rows_known": rs.sheet_offset_for(df) is not None,
                    "reads_columns": ["sql_date", "lifecyclestage", "hs_lead_status"],
                    "suggested_fix": ce.GR315_FIX,
                })

    # Deduplicate findings: the same rule can arrive via risk.findings AND
    # per_rule. Keyed by origin + rule id; the first copy wins.
    uniq: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for f in findings:
        k = ("guardrail" if f.get("origin") == "guardrail" else "catalog",
             str(f.get("rule_id")))
        uniq.setdefault(k, f)
    findings = [uniq[k] for k in sorted(uniq)]

    # ── Customer rule wins: drop defaults whose subject they already cover ──
    in_headline: List[Dict[str, Any]] = []
    superseded: List[Dict[str, Any]] = []
    for f in findings:
        if f.get("origin") != "guardrail":
            subj = set(_catalog_subject_columns(f, df))
            if subj and subj & covered:
                superseded.append({"rule_id": f.get("rule_id"), "name": f.get("name"),
                                   "columns": sorted(subj & covered)})
                continue
        in_headline.append(f)
    live_signals = []
    for s in signals:
        if s["columns"] and set(s["columns"]) & covered:
            superseded.append({"rule_id": s["signal_id"], "name": s["label"],
                               "columns": sorted(set(s["columns"]) & covered)})
            continue
        live_signals.append(s)

    # ── Bucket A ─────────────────────────────────────────────────────────────
    pa = bucket_a_populations(df)
    mcol = pa["money_column"]
    pops = pa["populations"]
    # v102.37 (Emily, 12 Nov 2026): "to call it forecast in the headline when we
    # don't have evidence to tie it back to forecast breaks the trust." A close
    # date or probability column makes a forecast possible; only a guardrail she
    # saved at the Forecast level ties a check to it. With none, there is no
    # forecast figure: the forecast_guardrail_note below says so on screen.
    _skipped = {str(x) for x in skipped_rule_ids or ()}
    _ran_rules = [r for r in customer_rules or []
                  if isinstance(r, dict) and str(r.get("rule_id")) not in _skipped]
    if (FORECAST in pops and not include_defaults and not _has_forecast_rule(_ran_rules)
            and not any(f.get("origin") == "guardrail" and int(f.get("business_impact") or 0) == 4
                        for f in in_headline)):
        pops = {k: v for k, v in pops.items() if k != FORECAST}
    pop_sets = {m: set(v["rows"]) for m, v in pops.items()}
    a_rows: Dict[str, Set[Any]] = {m: set() for m in pops}
    a_rules: Dict[str, Dict[Tuple[str, str], Dict[str, Any]]] = {m: {} for m in pops}
    a_rule_rows: Dict[str, Dict[Tuple[str, str], Set[Any]]] = {m: {} for m in pops}
    # v102.36 - why each rule counts against each number, for the breakdown.
    a_via: Dict[str, Dict[Tuple[str, str], str]] = {m: {} for m in pops}
    cw_uncounted: Set[Any] = set()
    b_rows: Dict[str, Set[Any]] = {m: set() for m in BUCKET_B_METRICS}
    b_causes: Dict[str, Dict[str, Dict[str, Any]]] = {m: {} for m in BUCKET_B_METRICS}
    not_in_headline: List[Dict[str, Any]] = []

    for f in in_headline:
        conf = int(f.get("confidence") or 0)
        rows = _usable_rows(f, df)
        if rows is None:
            if int(f.get("records_affected") or 0) > 0:
                not_in_headline.append({
                    "rule_id": f.get("rule_id"), "name": f.get("name"),
                    "records": int(f.get("records_affected") or 0),
                    "reason": ("its records could not be matched to rows of this "
                               "file, so they are shown under What stands out and not "
                               "counted here")})
            continue
        origin = "guardrail" if f.get("origin") == "guardrail" else "catalog"
        # v102.37 - only the number her saved level names (Emily, 12 Nov 2026:
        # "each guardrail should be traceable to ... business impact").
        # v102.37 (Vision) - Closed Won deals a Pipeline- or Forecast-level rule
        # flags are no longer counted in bookings; the bookings line says how
        # many, so bookings never reads clean in silence.
        f_metrics = _metrics_for_finding(f)
        if (BOOKINGS in pops and conf >= BUCKET_A_MIN_CONFIDENCE and BOOKINGS not in f_metrics
                and any(x in (PIPELINE, FORECAST) for x in f_metrics)):
            cw_uncounted.update(r for r in rows if r in pop_sets[BOOKINGS])
        for m in f_metrics:
            leftover = rows
            if m in pops and conf >= BUCKET_A_MIN_CONFIDENCE:
                inside = [r for r in rows if r in pop_sets[m]]
                leftover = [r for r in rows if r not in pop_sets[m]]
                if inside:
                    a_rows[m].update(inside)
                    key = (origin, str(f.get("rule_id")))
                    a_rule_rows[m].setdefault(key, set()).update(inside)
                    a_via[m].setdefault(key, _feeds_because(f, m, origin))
                    a_rules[m][key] = {"rule_id": f.get("rule_id"), "name": f.get("name"),
                                       "problem": problem_label(f.get("rule_id"), f.get("name"), origin),
                                       "origin": origin, "records": len(inside),
                                       "business_impact": int(f.get("business_impact") or 0),
                                       "suggested_fix": str(f.get("suggested_fix") or "")}
            # v102.37 - rows outside this metric's population (Closed Won against
            # a Forecast-level rule) are no longer moved into bookings: she saved
            # the rule at the Forecast level, not the Revenue level. They stay in
            # the issue log. (Was v88.07, Vision, Dr Strange DS-FH6.)
            # v88.07 (Dr Strange DS-FH6) - a metric with a dollar population
            # (pipeline, forecast) counts only rows inside it. Rows outside it,
            # e.g. Closed Won against forecast, are not "distorting forecast":
            # they stay in the issue log, never a second, different count.
            if (m in BUCKET_B_METRICS and m not in pops
                    and conf >= BUCKET_B_MIN_CONFIDENCE and leftover):
                b_rows[m].update(leftover)
                b_causes[m][f"{origin}:{f.get('rule_id')}"] = {
                    "id": f.get("rule_id"),
                    "label": _rule_phrase(origin, problem_label(f.get("rule_id"), f.get("name"), origin)),
                    "origin": origin, "records": len(leftover)}

    for s in live_signals:
        if not s["counted"] or not s["rows"]:
            continue
        for m in s["metrics"]:
            if m in b_rows:
                b_rows[m].update(s["rows"])
                b_causes[m][f"signal:{s['signal_id']}"] = {
                    "id": s["signal_id"], "label": s["label"], "origin": "gohvio_default",
                    "records": s["records"]}

    bucket_a = []
    provenance = ""
    # v113.54 - a list in more than one currency: counts, never a summed figure.
    mixed = bool(pa.get("mixed_currency"))
    file_codes = _ccy.codes(df) if mixed else []
    # v113.54 - the column each number reads, in the headline's metric order.
    used_cols: List[Tuple[Any, List[str]]] = []
    for m in sorted(pops, key=lambda x: METRIC_ORDER[x]):
        c = pops[m].get("column") or mcol
        hit = next((u for u in used_cols if u[0] == c), None)
        if hit:
            hit[1].append(METRIC_LABEL[m])
        else:
            used_cols.append((c, [METRIC_LABEL[m]]))
    if mixed and mcol is not None:
        cols = " and ".join(f"the {c} column" for c, _ in (used_cols or [(mcol, [])]))
        provenance = (f"The amounts come from {cols}, in {len(file_codes)} currencies. "
                      "Gohvio doesn't add them into one figure until they're converted to USD.")
    elif len(used_cols) > 1:
        provenance = "The dollars come from " + "; ".join(
            f"the {c} column for {' and '.join(ms)}" for c, ms in used_cols) + "."
    elif mcol is not None:
        col0 = used_cols[0][0] if used_cols else mcol
        priced = sum(1 for i in df.index if _amount(df.at[i, col0]) > 0)
        # v62.56 (Emily, 30 Sep: "no jargon") - was "Summed from <column>".
        provenance = (f"The dollars come from the {col0} column. {priced:,} of "
                      f"{n:,} rows have an amount.")
    # v113.54 (Vision) - bookings read from a column that equals TCV say so.
    if BOOKINGS in pops and provenance:
        _bc = pops[BOOKINGS].get("column") or mcol
        _bl = bookings_label(df, _bc, pops[BOOKINGS]["rows"])
        if _bl != str(_bc):
            provenance = provenance.replace(f"the {_bc} column", f"the {_bl} column", 1)
    # v88.07 (Dr Strange DS-FH19/21/23, Prof Xavier) - a deal whose copies sit
    # in two numbers her duplicate rule feeds (one Closed Won, one open): if one
    # copy is real, the other should not be in its number. Each number such a
    # deal touches says so in one sentence, including the one holding the
    # first copy, which the scan never flags. A copy in no number (Closed Lost)
    # or in a number the rule does not feed does not make a split.
    span_rows: Dict[str, Set[Any]] = {m: set() for m in pops}
    span_other: Dict[str, Set[str]] = {m: set() for m in pops}
    span_col: Dict[str, Set[str]] = {m: set() for m in pops}
    span_peer: Dict[str, Set[Any]] = {m: set() for m in pops}
    _saved_dups = {str(r.get("rule_id")): r for r in customer_rules or []
                   if isinstance(r, dict) and str(r.get("rule_type") or "").strip().lower() == "duplicate"}
    for f in in_headline:
        rule = _saved_dups.get(str(f.get("rule_id"))) if f.get("origin") == "guardrail" else None
        if rule is None or int(f.get("confidence") or 0) < BUCKET_A_MIN_CONFIDENCE:
            continue
        key = _dup_key(df, rule)
        # v102.37 (Prof Xavier) - a split is said only in the numbers this
        # rule's own level names. `fed` (with bookings) only locates the other
        # copy, so the pipeline line can say where it sits.
        own = [x for x in _metrics_for_finding(f) if x in pops]
        fed = list(own)
        if key is None or not own:
            continue
        if BOOKINGS in pops and BOOKINGS not in fed:
            fed.append(BOOKINGS)     # where a Closed Won copy sits (evidence only)

        def _home(j: Any) -> Optional[str]:
            if BOOKINGS in fed and j in pop_sets[BOOKINGS]:
                return BOOKINGS
            return next((x for x in fed if x != BOOKINGS and j in pop_sets[x]), None)
        groups = key[key != ""].groupby(key).groups
        # Customer text: one line, capped (Hulk N3).
        col = " ".join(" and ".join(str(c) for c in (rule.get("key_columns") or [])).split())
        for i in (_usable_rows(f, df) or []):
            members = list(groups.get(key.at[i], [i]))
            homes = {_home(j) for j in members} - {None}
            if len(homes) < 2:
                continue
            for j in members:
                h = _home(j)
                if h and h in own:
                    span_rows[h].add(j)
                    span_other[h] |= homes - {h}
                    span_col[h].add(col)
                    span_peer[h].update(x for x in members if _home(x) not in (h, None))
    def _split_sentence(m: str, one: str, many: str) -> str:
        k = len(span_rows[m])
        o = sorted(span_other[m], key=lambda x: METRIC_ORDER[x])[0]
        o_one, o_many = record_noun(df, lt, o)
        import textwrap
        # One cap on the whole phrase, at a word boundary (Hulk, Dr Strange).
        col = textwrap.shorten(" or ".join(sorted(span_col[m])), 80, placeholder="…")
        p = len(span_peer[m])   # the other side's own count (Prof Xavier)
        peer = (f"{'an' if o_one[:1] in 'aeiou' else 'a'} {o_one}" if p == 1 else o_many)
        # Copies of one deal: only one of them can be the real record (Hulk).
        real = (f"If the {o_one} is the real record" if p == 1
                else f"If one of those {o_many} is the real record")
        if k == 1:
            return (f"1 {one} in your {METRIC_LABEL[m]} has the same {col} as {peer} in your "
                    f"{METRIC_LABEL[o]}. {real}, this {one} should not be in your "
                    f"{METRIC_LABEL[m]}.")
        return (f"{k:,} {many} in your {METRIC_LABEL[m]} have the same {col} as {peer} in "
                f"your {METRIC_LABEL[o]}. {real}, these {many} should not be in your "
                f"{METRIC_LABEL[m]}.")

    _saved_by_id = {str(r.get("rule_id")): r for r in customer_rules or [] if isinstance(r, dict)}
    base_mcol = mcol
    for m, pop in pops.items():
        mcol = pop.get("column") or base_mcol   # v113.54 - this number's own column
        rows = a_rows[m]
        dollars = sum(_amount(df.at[i, mcol]) for i in rows)
        rules = sorted(a_rules[m].values(),
                       key=lambda r: (-r["records"], r["origin"], str(r["rule_id"])))
        one, many = record_noun(df, lt, m)
        priced_rows = sum(1 for i in rows if _amount(df.at[i, mcol]) > 0)
        if rows:
            line = (f"{money(dollars)} of your {money(pop['total'])} "
                    f"{METRIC_LABEL[m]} needs review.")
            if len(rules) == 1:
                detail = (f"{len(rows):,} {_plural(len(rows), one, many)} "
                          f"{_flag_phrase(rules[0]['origin'], rules[0]['problem'], len(rows))}.")
            else:
                detail = (f"{len(rows):,} {_plural(len(rows), one, many)} "
                          f"{_plural(len(rows), 'fails', 'fail')} at least one of {len(rules)} "
                          f"checks, led by {_rule_phrase(rules[0]['origin'], rules[0]['problem'])} "
                          f"({rules[0]['records']:,} records).")
        elif span_rows[m]:
            line = f"Your {METRIC_LABEL[m]} may be off: " + _split_sentence(m, one, many)
            detail = ""
        else:
            line = (f"None of your {money(pop['total'])} {METRIC_LABEL[m]} "
                    f"{'need' if m == BOOKINGS else 'needs'} review.")
            detail = ""
        explain = money_explain(m, len(rows), dollars, priced_rows, rules, one, many)
        dups = _duplicate_rules(a_rules[m], customer_rules)
        dup_rows = set().union(*(a_rule_rows[m].get(k, set()) for k, _r in dups)) if dups else set()
        # Emily, 5 Oct 2026 - flagged rows with $0 or no value in the money column.
        # An extra copy under her duplicate rule hides no money (the first copy
        # carries it), so it is never "no value" (DS-FH13, Prof Xavier, Hulk H3).
        no_value = sum(1 for i in rows if i not in dup_rows and _no_value(df.at[i, mcol]))
        underreported = bool(rows) and bool(rules) and dollars == 0 and no_value == len(rows)
        if underreported:
            line, detail, explain = underreported_text(
                m, len(rows), pop["total"], rules, one, many, str(mcol),
                _shared_stage(df, list(rows), rules[0], customer_rules))
        elif rows and dollars > 0 and no_value:
            gap = (f"{no_value:,} of them {_plural(no_value, 'has', 'have')} no value, "
                   "so the real figure may be higher.")
            explain = dict(explain, gap=gap)
            detail = f"{detail} {gap}"
        # Emily, 27 Oct 2026: "the headline for forecast should be dependent on
        # the analysis". Which way this reason moves the number, only where
        # these rows prove it: no value at all -> too low; the same record
        # counted more than once under her duplicate rule -> too high. Anything
        # else is not proven either way and stays "may be off".
        # Every extra copy across her duplicate rules, each row once: two rules
        # flagging the same copy count it once (Hulk H1), two rules flagging
        # different copies count both (Prof Xavier).
        excess = _duplicate_excess(df, dup_rows, mcol)
        if underreported:
            direction = "low"
        elif (excess > 0 and not no_value and len(dups) == len(a_rules[m])
              and all(_copies_equal(df, a_rule_rows[m].get(k, set()), r, mcol, pop_sets[m])
                      for k, r in dups)):
            # Every rule here is a duplicate rule, and every copy carries the
            # same amount as its first: the extra copies' dollars are then the
            # proven overstatement, whichever copy is the real one (Hulk H2,
            # Vision). Copies that differ prove no direction.
            direction = "high"
        else:
            direction = "unknown"
        if excess > 0:
            # Proven: rows repeat a key her rule says appears once (Vision).
            # "Overstated" only when the headline says inflated (Dr Strange
            # DS-FH10, Prof Xavier): never a net direction the code did not prove.
            # "extra copies", so it never reads as a second figure for the same
            # rows as the line above (Dr Strange DS-FH16).
            are = "are" if m == BOOKINGS else "is"
            says = "your rules say" if len(dups) > 1 else "your rule says"
            # Extra copies whose other copy sits in another number are not
            # "extra copies" of this one: the split sentence covers them.
            # "High" already proves every copy is equal and inside this number,
            # so the whole figure is its own (Hulk N1).
            own = excess if direction == "high" else _duplicate_excess(df, dup_rows - span_rows[m], mcol)
            why = (f"{money(own)} of your {money(pop['total'])} {METRIC_LABEL[m]} "
                   f"{are} extra copies of a key {says} should appear once") if own > 0 else ""
            if direction == "high":
                # One rule: exact. Several: the copies they share may be one
                # record or two, so a floor (Prof Xavier).
                # A group reaching into another number may hide more (DS-FH19).
                by = "by at least" if len(dups) > 1 or span_rows[m] else "by"
                rules_right = "those rules are" if len(dups) > 1 else "that rule is"
                why += (f", so {'they are' if m == BOOKINGS else 'it is'} overstated {by} "
                        f"{money(excess)} if {rules_right} right")
            if why:
                explain = dict(explain, why=why + ".")
        if rows and span_rows[m]:
            explain = dict(explain, why=" ".join(
                x for x in ((explain or {}).get("why"), _split_sentence(m, one, many)) if x))
        split_only = sorted(span_rows[m], key=_label_key) if not rows else []
        entry_extra: Dict[str, Any] = {}
        if mixed:
            line, detail, explain, entry_extra = _mixed_currency_entry(
                df, m, pop, rows, rules, mcol, one, many, line, detail, span_rows[m])
        bucket_a.append({
            "metric": m, "label": METRIC_LABEL[m],
            "provenance": provenance,
            "needs_review_dollars": round(dollars, 2),
            "needs_review_display": money(dollars),
            "total_dollars": round(pop["total"], 2),
            "total_display": money(pop["total"]),
            "records": len(rows), "population_records": len(pop["rows"]),
            # suggested_fix is read for the bullets and not published: the
            # catalog's fix text is not headline copy and may carry a "%".
            "money_column": str(mcol),
            "rules": [{k: v for k, v in r.items() if k != "suggested_fix"} for r in rules],
            "line": line, "detail": detail,
            "underreported": bool(underreported), "no_value_records": no_value,
            "direction": direction, "counted_twice_dollars": round(excess, 2),
            # A number with no flagged rows but a split deal: a reason, with
            # those records shown (Prof Xavier, Dr Strange DS-FH22).
            "split_records": len(split_only),
            # v102.37 - what this number is, and what it leaves out, on screen (Vision).
            "note": _metric_note(m, a_rows[m], cw_uncounted, df, lt),
            "explain": explain,
            "rows": sorted(rows, key=_label_key) or split_only,
            "sheet_rows": _sheet_rows(df, sorted(rows, key=_label_key) or split_only),
            # v102.36 (Emily, 12 Nov 2026) - how the figure was worked out, so
            # Lumi can answer "how did you get $53M" from code, not a guess.
            "breakdown": metric_breakdown(df, m, mcol, pop, rows, rules, a_rule_rows[m],
                                          a_via[m], include_defaults, lt,
                                          saved_rules=_saved_by_id, owners=owners,
                                          kept=frozenset(str(k) for k in kept_owner_ids or ()),
                                          titles=owner_titles),
        })
        if mixed:
            _strip_cross_currency(bucket_a[-1], entry_extra)
    mcol = base_mcol
    bucket_a.sort(key=lambda b: (-(b["needs_review_dollars"] or 0), METRIC_ORDER[b["metric"]]))
    # v88.10 (Dr Strange DS-FP2, Vision) - when Forecast-level and Pipeline-level
    # guardrails flag exactly the same rows and dollars, the card shows one
    # reason, not two that read as twice the money. The forecast entry stays
    # (Lumi, the headline) and says so.
    by_m = {x["metric"]: x for x in bucket_a}
    pl, fc = by_m.get(PIPELINE), by_m.get(FORECAST)
    # Only with flagged rows: a split-only pipeline has no dollars to name, so
    # it keeps its own "may be off" forecast reason (Prof Xavier).
    if (pl and fc and pl["records"]
            and pl["rows"] == fc["rows"]
            and pl["needs_review_dollars"] == fc["needs_review_dollars"]
            and pl["total_dollars"] == fc["total_dollars"]):
        fc["same_as"] = PIPELINE
        # v88.13 (Emily, 27 Oct 2026, Dr Strange DS-LF6): says why - the same
        # open records - without putting a second dollar figure on screen.
        # v102.37 - says what ties them: her Forecast-level guardrails flag the same records.
        _n_fc = len(fc.get("rules") or [])
        pl["also_forecast"] = (f"Your Forecast-level {_plural(_n_fc, 'guardrail flags', 'guardrails flag')} these same "
                               f"{record_noun(df, lt, PIPELINE)[1]}, so your forecast isn't "
                               f"accurate either.")
    # v102.37 - removed: v88.10 called a clean forecast "may be off" whenever
    # bookings needed review ("it builds on your bookings"). Nothing in her
    # rules or the file ties those bookings to this forecast, so the forecast
    # reports only what her Forecast-level guardrails found.

    bucket_b = []
    for m in BUCKET_B_METRICS:
        rows = b_rows[m]
        if not rows:
            continue
        causes = sorted(b_causes[m].values(),
                        key=lambda c: (-c["records"], str(c["id"])))
        line = (f"{len(rows):,} of {n:,} {noun} have errors that will distort "
                f"{METRIC_LABEL[m]}.")
        top = causes[0]
        detail = (f"Largest cause: {top['label']} ({top['records']:,} "
                  f"{_plural(top['records'], 'record', 'records')}).")
        bucket_b.append({"metric": m, "label": METRIC_LABEL[m], "records": len(rows),
                         "of": n, "line": line, "detail": detail, "causes": causes,
                         "rows": sorted(rows, key=_label_key),
                         "sheet_rows": _sheet_rows(df, sorted(rows, key=_label_key))})
    bucket_b.sort(key=lambda b: (-b["records"], METRIC_ORDER[b["metric"]]))

    needs_review = [b for b in bucket_a if b["records"]]

    # ── May not be buyers (never counted) ────────────────────────────────────
    mnb_rows: Set[Any] = set()
    mnb_causes = []
    for s in live_signals:
        if s["line"] == "may_not_be_buyers" and s["rows"]:
            mnb_rows.update(s["rows"])
            mnb_causes.append({"id": s["signal_id"], "label": s["label"],
                               "records": s["records"], "confidence": s["confidence"]})
    may_not_be_buyers = None
    if mnb_rows:
        k = len(mnb_rows)
        may_not_be_buyers = {
            "records": k,
            "line": (f"{k:,} {_plural(k, 'record', 'records')} may not be buyers. "
                     "Check before removing."),
            "causes": sorted(mnb_causes, key=lambda c: (-c["records"], c["id"])),
            "rows": sorted(mnb_rows, key=_label_key),
        }

    # ── Rules ran ────────────────────────────────────────────────────────────
    sup_ids = {str(s["rule_id"]) for s in superseded}
    defaults_ran = sorted({str(r) for r in ran_ids if str(r) not in sup_ids}) + \
        sorted(s["signal_id"] for s in live_signals)
    yours = int(customer_rules_ran or 0)
    total = yours + len(defaults_ran)
    rules_ran = {
        "total": total, "yours": yours, "defaults": len(defaults_ran),
        "default_ids": defaults_ran,
        "line": (f"{total:,} {_plural(total, 'rule', 'rules')} ran: {yours:,} yours, "
                 f"{len(defaults_ran):,} Gohvio {_plural(len(defaults_ran), 'default', 'defaults')}."
                 if include_defaults else
                 f"{yours:,} of your rules ran."),
    }

    # ── Lines, and the clean sentence only when enough was checked ──────────
    #
    # v62.56 (Dr Strange). "No records with errors ... 0 of N checked" on a file
    # Gohvio could not read as a list, with one or two checks run, is a false
    # all-clear. Unrecognised or thin: say how little ran instead.
    lines = [b["line"] for b in bucket_a] + [b["line"] for b in bucket_b]
    # A number that "may be off" because of a split deal is not "nothing
    # found": no "did not count it" line beside it (Hulk).
    nothing_found = not needs_review and not bucket_b and not any(span_rows.values())
    # v88.07 (Dr Strange DS-FH8) - rows her rules flagged that reach no money
    # bucket. "Found nothing to fix" would contradict the issue log.
    flagged_rows: Set[Any] = set()
    unmatched = False   # records flagged whose rows could not be matched (Prof Xavier)
    for f in in_headline:
        if int(f.get("records_affected") or 0) <= 0:
            continue
        _r = _usable_rows(f, df)
        if _r:
            flagged_rows |= set(_r)
        else:
            unmatched = True
    own_line = None
    if nothing_found and not include_defaults:
        if flagged_rows:
            own_line = flagged_no_money_line(yours, len(flagged_rows))
        elif unmatched:
            own_line = ("Your rules flagged records, but Gohvio could not match them to "
                        "rows in this file. They are listed under What stands out.")
    # v72.61 - with only her rules running, every rule that ran is one she
    # chose, so one is enough to call a clean result clean. The three-rule
    # floor was for Gohvio's own defaults on a list it could not read.
    thin = ((lt["type"] is None or total < THIN_CHECK_MIN) if include_defaults
            else total == 0)
    is_clean = nothing_found and not thin
    thin_line = None
    if nothing_found and thin:
        ran_txt = ("no rules ran" if total == 0 else
                   f"only {total:,} {_plural(total, 'rule', 'rules')} ran")
        if lt["type"] is None:
            thin_line = (f"Gohvio couldn't tell what kind of list this is, so {ran_txt}. "
                         + ("Nothing was checked." if total == 0 else
                            "Nothing was found, but not much was checked."))
        else:
            thin_line = (f"On this {lt['label']}, {ran_txt}. "
                         + ("Nothing was checked." if total == 0 else
                            "Nothing was found, but not much was checked."))
        lines.append(thin_line)
    elif is_clean:
        lines.append(clean_line(n) if include_defaults
                     else own_line or own_clean_line(yours, n))

    # ── Proposals: a default fired, and no customer rule covers its subject ──
    proposals: Dict[str, Dict[str, Any]] = {}
    for s in live_signals:
        if s["rows"] and s["_proposal"] is not None and s["line"] == "headline":
            p = dict(s["_proposal"])
            p.update({"for": s["signal_id"], "text": PROPOSAL_LINE,
                      "source": "gohvio_default"})
            proposals[s["signal_id"]] = p
    for f in in_headline:
        if f.get("origin") == "guardrail" or not int(f.get("records_affected") or 0):
            continue
        rid = str(f.get("rule_id"))
        if rid == "GR-315":
            sql_c = ce.resolve_col(df, "sql_date")
            ls_c = ce.resolve_col(df, "lifecyclestage")
            conds = ([_cond(sql_c, "<", f"today - {ce.STALE_SQL_DAYS}d")] if sql_c else []) + \
                    ([_cond(ls_c, "in", "salesqualifiedlead, SQL")] if ls_c else [])
            proposals[rid] = {"for": rid, "name": ce.GR315_NAME, "conditions": conds,
                              "match": "all", "rule_type": "flag", "severity": "warning",
                              "asks": f"SQL older than {ce.STALE_SQL_DAYS} days",
                              "key_columns": [], "text": PROPOSAL_LINE,
                              "source": "gohvio_default"}
        else:
            cols = _catalog_subject_columns(f, df)
            proposals[rid] = {"for": rid, "name": f.get("name") or rid,
                              "conditions": [], "columns": cols, "match": "all",
                              "rule_type": "validation", "severity": "warning",
                              "asks": f.get("rule_logic") or f.get("failure_mode") or "",
                              "key_columns": [], "text": PROPOSAL_LINE,
                              "source": "gohvio_default"}

    # ── Issue-log rows: every default signal that fired, plus coverage ───────
    issue_rows = []
    for s in live_signals:
        if not s["rows"]:
            continue
        issue_rows.append({
            "id": s["signal_id"],
            "what": (s["label"][:1].upper() + s["label"][1:] + ": "
                     + f"{s['records']:,} {_plural(s['records'], 'record', 'records')}"),
            "confidence": s["confidence"], "counted": s["counted"], "line": s["line"],
            "metrics": [METRIC_LABEL[m] for m in s["metrics"]],
            "columns": s["columns"], "records": s["records"],
            "sheet_rows": _sheet_rows(df, s["rows"])[:rs.ROW_LIST_CAP],
            "why": s["why"], "fix": s["fix"], "note": s["note"],
            "rule_source": "Gohvio default",
            "proposal": proposals.get(s["signal_id"]),
        })
    # v71.60 - the stale-SQL default added above (when the CRM catalog did not
    # run it) feeds the headline, so it gets an Issue Log row too. Everything
    # the revenue box names must be findable in the log (Emily, 4 Oct 2026).
    for f in in_headline:
        if (f.get("rule_id") == "GR-315" and f.get("origin") != "guardrail"
                and not f.get("risk_score") and f.get("affected_rows")):
            rows_315 = _usable_rows(f, df) or []
            if not rows_315:
                continue
            k = len(rows_315)
            issue_rows.append({
                "id": "GR-315",
                "what": (problem_label("GR-315", ce.GR315_NAME) + ": "
                         + f"{k:,} {_plural(k, 'record', 'records')}"),
                "confidence": STRONG, "counted": True, "line": "headline",
                "metrics": [METRIC_LABEL[m] for m in _metrics_for_finding(f)],
                "columns": [c for c in (f.get("reads_columns") or []) if c in df.columns],
                "records": k,
                "sheet_rows": _sheet_rows(df, rows_315)[:rs.ROW_LIST_CAP],
                "why": "", "fix": ce.GR315_FIX, "note": "",
                "rule_source": "Gohvio default",
                "proposal": proposals.get("GR-315"),
            })
    issue_rows.sort(key=lambda r: (not r["counted"], -r["records"], r["id"]))

    # ── Duplicate-email evidence (v66.58): record IDs, never the emails ─────
    dup_flagged: List[Any] = []
    for f in findings:
        if str(f.get("rule_id")) in DUP_EMAIL_RULE_IDS and f.get("origin") != "guardrail":
            dup_flagged += _usable_rows(f, df) or []
    for s in live_signals:
        if s["signal_id"] in DUP_EMAIL_RULE_IDS:
            dup_flagged += list(s["rows"] or [])
    dup_groups = duplicate_email_groups(df, dup_flagged)

    # ── Example records per finding (v66.58): only rows the check flagged ────
    examples: List[Dict[str, Any]] = []
    for f in in_headline:
        rows_f = _usable_rows(f, df) or []
        origin = "guardrail" if f.get("origin") == "guardrail" else "catalog"
        ids = example_ids(df, rows_f)
        if ids:
            examples.append({"id": str(f.get("rule_id")), "origin": origin,
                             "label": problem_label(f.get("rule_id"), f.get("name"), origin),
                             "records": len(rows_f), "ids": ids})
    for s in live_signals:
        ids = example_ids(df, s["rows"] or [])
        if ids:
            examples.append({"id": s["signal_id"], "origin": "gohvio_default",
                             "label": s["label"][:1].upper() + s["label"][1:],
                             "records": s["records"], "ids": ids})
    examples.sort(key=lambda e: (-e["records"], e["id"]))

    public_signals = []
    for s in signals:
        d = {k: v for k, v in s.items() if not k.startswith("_")}
        d["rows"] = [_jsonable(r) for r in d["rows"]]
        d["superseded"] = s not in live_signals
        public_signals.append(d)

    _cwa = closed_won_arr(df, (pa["populations"].get(BOOKINGS) or {}).get("column"))
    out = {
        "version": HEADLINE_VERSION,
        "list_type": {k: lt[k] for k in ("type", "label", "noun", "feeds",
                                           "matched", "assumed")},
        "list_type_line": (
            f"Read as: {lt['label']}." + (" Gohvio assumed this from the column names. "
                                           "If it is a different kind of list, say so."
                                           if lt["assumed"] else "")),
        "records_checked": n,
        "bucket_a": _strip_rows(bucket_a),
        "reasons_headline": reasons_headline(bucket_a, bucket_b),
        # v88.10 (Emily, 27 Oct 2026): "if there's no guardrails about
        # forecast, we should make a note about that". Only where the file has
        # a forecast to speak of. A forecast guardrail is a switched-on one
        # saved at the Forecast level (severity "error").
        "forecast_guardrail_note": (
            # v88.13 (Dr Strange DS-LF2) - says what is checked: the Forecast level.
            (("No forecast figure is shown: your guardrails saved at the Forecast level "
              "could not run on this file. Check the columns they read.")
             if _has_forecast_rule(customer_rules) else
             ("No forecast figure is shown: none of your guardrails are set at the Forecast "
              "level yet. Want to add one?"))
            if FORECAST in pa["populations"] and FORECAST not in pops
            else None),
        "forecast_rule_saved": bool(FORECAST in pa["populations"] and FORECAST not in pops
                                    and _has_forecast_rule(customer_rules)),
        # v102.37 (Dr Strange DS-GT2) - the definition, on the same screen as
        # every number it shapes.
        "level_line": ("Each guardrail counts only against the number its level names: "
                       "Pipeline, Forecast or Revenue.") if bucket_a else None,
        "bucket_b": _strip_rows(bucket_b),
        "lines": lines,
        "clean": is_clean,
        "clean_line": ((clean_line(n) if include_defaults
                        else own_line or own_clean_line(yours, n))
                       if is_clean else None),
        # v88.07 - the clean line reports flagged records (Dr Strange): the
        # card shows it first, since it answers "did my rule find anything?".
        "clean_flagged": bool(is_clean and not include_defaults and own_line),
        "thin_line": thin_line,
        "money_provenance": provenance or None,
        # v113.54 - the list's currencies when there is more than one: every
        # money figure above is then per currency or a count, never a sum.
        "currency_mix": ({"codes": file_codes, "column": str(_ccy.currency_column(df)),
                          "line": provenance, "options": _ccy.FIX_OPTIONS} if mixed else None),
        "closed_won_arr": _cwa,
        # v113.54 (Dr Strange B3) - Lumi's intro keeps one short money
        # sentence; the figures sit behind "Show closed-won ARR and bookings
        # by currency", a code answer in her chat (money_detail, 0 credits).
        "money_intro": _money_intro(mixed, file_codes, _cwa, BOOKINGS in pops),
        "money_detail": _money_detail(bucket_a, _cwa, mixed),
        "may_not_be_buyers": _strip_rows([may_not_be_buyers])[0] if may_not_be_buyers else None,
        "coverage": coverage,
        "footnotes": footnotes,
        "rules_ran": rules_ran,
        "template_line": STARTER_TEMPLATE_LINE if include_defaults else TEMPLATE_LINE,
        "superseded_by_your_rules": superseded,
        "not_in_headline": not_in_headline,
        "signals": public_signals,
        "proposals": proposals,
        "issue_rows": issue_rows,
        "exposure_unquantified_suppressed": bool(bucket_b) and not needs_review,
        "duplicate_email_groups": dup_groups,
        "examples": examples,
    }
    # v62.56 - a customer's own rule name is their text, like their column
    # headers: "Discount over 20%" is quoted as written, never a reason to drop
    # the headline. Gohvio's own sentences around it are still checked.
    own_names = {str(f.get(k) or "") for f in findings if f.get("origin") == "guardrail"
                 for k in ("name", "rule_id")}
    own_names |= {str(r.get("name") or "") for r in customer_rules if isinstance(r, dict)}
    # v102.36 - the column headers the breakdown quotes are her text too. Only
    # those, so a header named "50%" cannot pass a "50%" Gohvio wrote (Hulk).
    # v102.37 - a rule's logic is her rule in the engine's words ("Probability (%) < 30").
    own_names |= {str(r.get("logic") or "") for b in bucket_a
                  for r in (b.get("breakdown") or {}).get("reasons") or []}
    own_names |= {str(c) for c in (rs.find_money_columns(df)[:1]
                                   + [find_col(df, k) for k in ("stage", "close_date", "probability")])
                  if c}
    assert_no_percent(out, customer_text=own_names)
    return out


def _label_key(v: Any) -> Tuple[int, str]:
    """Sort index labels the same way every time, ints and strings alike."""
    if isinstance(v, (int, np.integer)):
        return (0, f"{int(v):020d}")
    return (1, str(v))


def _jsonable(v: Any) -> Any:
    if isinstance(v, np.integer):
        return int(v)
    if isinstance(v, np.floating):
        return float(v)
    return v


def _strip_rows(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for it in items:
        d = dict(it)
        if "rows" in d:
            d["rows"] = [_jsonable(r) for r in d["rows"]]
        out.append(d)
    return out


# Keys whose values are machine data, not words a customer reads.
_NON_COPY_KEYS = frozenset({"rows", "sheet_rows", "matched", "columns",
                            "columns_looked_for", "default_ids", "value"})


def assert_no_percent(obj: Any, _key: str = "", *,
                      customer_text: Iterable[str] = ()) -> None:
    """Raise if any customer-facing string in the payload contains '%'.

    Emily, 29 Sep 2026: no percentages. The check runs on every headline before
    it is returned, so a future edit that writes one fails loudly in the test
    suite instead of quietly on the results screen. Column names and values the
    customer's own file supplied are skipped: we do not rewrite their headers.
    `customer_text` (their own rule names) passes where it is the whole field or
    sits inside its own quotation marks, as every sentence quotes it. Anywhere
    else a "%" is Gohvio's, so a rule named "5%" cannot hide a "5%" we wrote.
    """
    if _key in _NON_COPY_KEYS:
        return
    own = sorted((t for t in customer_text if t and "%" in t), key=len, reverse=True)
    if isinstance(obj, str):
        text = "" if obj in own else obj
        for t in own:
            text = text.replace(f'"{t}"', "")
        if "%" in text:
            raise ValueError(f"percent sign in customer-facing headline text: {obj!r}")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            assert_no_percent(v, str(k), customer_text=own)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            assert_no_percent(v, _key, customer_text=own)


# ─── Wiring helper for main.py ───────────────────────────────────────────────

def findings_from_quality_score(qs: Dict[str, Any]) -> Tuple[List[Dict[str, Any]], int, List[str]]:
    """Pull (findings, customer_rules_ran, catalog_rules_ran) out of whatever
    shape a quality-score payload has. Every tier stores these differently; this
    is the one place that knows all of them, so main.py stays a one-liner.

    v72.61 (Emily, 4 Oct 2026, D-20261004-01) - the customer's own findings
    only. Catalog `per_rule` is never read, so `catalog_rules_ran` is always
    empty, and a finding not of origin "guardrail" is dropped.
    """
    findings: List[Dict[str, Any]] = []
    risk = qs.get("risk") if isinstance(qs, dict) else None
    if isinstance(risk, dict):
        findings += [f for f in (risk.get("findings") or [])
                     if isinstance(f, dict) and f.get("origin") == "guardrail"]
    catalog_ran: List[str] = []
    for r in (qs.get("custom_per_rule") or []) if isinstance(qs, dict) else []:
        if (isinstance(r, dict) and isinstance(r.get("risk"), dict)
                and r["risk"].get("origin") == "guardrail"):
            findings.append(r["risk"])
    if qs.get("custom_rules_evaluated") is not None:
        yours = int(qs.get("custom_rules_evaluated") or 0)
    elif qs.get("score_basis") == "guardrails" or qs.get("score_method") == "guardrails_v1":
        yours = int(qs.get("rules_evaluated") or
                    ((qs.get("guardrail_analysis") or {}).get("rules_evaluated") or 0))
    else:
        yours = 0
    return findings, yours, catalog_ran


# ─── Lumi ────────────────────────────────────────────────────────────────────
#
# v65.57 - the RevOps extract that used to live here moved into lumi/persona.py,
# the one shared block every Lumi prompt starts with. This module now supplies
# only the scan's own headline sentences, next to the numbers they talk about.


# v66.58 - every quoted rule above names records that FAILED it. A customer's
# own rule name says what should be true; Lumi read one as the passing state.
# v72.61 - only the user's own rules run now (D-20261004-01).
FLAGGED_NOTE = ("Every record counted above FAILED the check named. Each check "
                "is one of the user's own rules, named by what should be true, "
                "so its records are the ones where it is not.")
NO_DUP_EVIDENCE = ("Gohvio named no records that share an email. The sample's "
                   "emails are masked and hide characters, so never pair records "
                   "by email from them.")


def duplicate_evidence_line(dup: Optional[Dict[str, Any]]) -> str:
    """Lumi's only evidence that two records share an email: IDs Gohvio grouped
    by comparing the full values server side. No groups, the NO line. At most
    DUP_LINE_MAX_CHARS long, however many records share one email."""
    if not isinstance(dup, dict) or not dup.get("groups"):
        return NO_DUP_EVIDENCE
    groups = dup["groups"]
    total = int(dup.get("total_groups") or len(groups))
    recs = int(dup.get("total_records") or sum(g["size"] for g in groups))
    pairs = all(g["size"] == 2 for g in groups) and total == len(groups)
    count = (f"{total:,} {_plural(total, 'pair', 'pairs')} ({recs:,} {_plural(recs, 'record', 'records')})" if pairs
             else f"{total:,} {_plural(total, 'group', 'groups')} ({recs:,} {_plural(recs, 'record', 'records')})")
    head = (f"Records that share an email, found by Gohvio comparing the full "
            f"emails (IDs only): {count}. ")
    tail = " Only records named here share one; Lumi's sample carries no emails."

    def one(g: Dict[str, Any]) -> str:
        ids = list(g["ids"])
        if not ids:      # no safe ID and no known Excel row: count, never name
            return f"{g['size']:,} records with no ID Gohvio can show"
        more = g["size"] - len(ids)
        txt = " and ".join(ids) if len(ids) == 2 and not more else ", ".join(ids)
        return txt + (f" and {more:,} more" if more > 0 else "")

    parts: List[str] = []
    budget = DUP_LINE_MAX_CHARS - len(head) - len(tail) - 40
    for g in groups[:DUP_GROUPS_IN_PROMPT]:
        piece = one(g)
        if len("; ".join(parts + [piece])) > budget:
            break
        parts.append(piece)
    left = total - len(parts)
    body = "; ".join(parts) if parts else "too many to list"
    unit = ("pair", "pairs") if pairs else ("group", "groups")
    body += (f"; and {left:,} more {_plural(left, *unit)}." if left > 0 and parts
             else ".")
    return (head + body + tail)[:DUP_LINE_MAX_CHARS]


def examples_line(examples: Optional[Sequence[Dict[str, Any]]]) -> str:
    """'Example records each check flagged (cite only these): <problem>: IDs; ...'
    At most EXAMPLES_PER_FINDING IDs per problem and EXAMPLES_LINE_MAX_CHARS
    in all, so the prompt stays flat however large the file."""
    if not examples:
        return ""
    head = ("Example records each check flagged. Cite only these as examples "
            "of that problem: ")
    parts: List[str] = []
    budget = EXAMPLES_LINE_MAX_CHARS - len(head) - 30
    for e in examples:
        piece = f"{e['label']}: {', '.join(e['ids'][:EXAMPLES_PER_FINDING])}"
        if len("; ".join(parts + [piece])) > budget:
            break
        parts.append(piece)
    if not parts:
        return ""
    left = len(examples) - len(parts)
    return (head + "; ".join(parts)
            + (f"; {left:,} more not listed." if left else "."))


def share_pct(part: float, whole: float) -> str:
    """Whole percent, halves up, for Lumi's conversation only; "under 1" when a
    real amount rounds to 0. Never shown on the dashboard or results."""
    if not whole or whole <= 0 or not part or part <= 0:
        return ""
    # Decimal, so an exact half rounds up (float gave 11 for 11.5; Prof Xavier).
    from decimal import Decimal, ROUND_HALF_UP
    pct = int((Decimal(str(part)) * 100 / Decimal(str(whole))).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP))
    return "under 1" if pct == 0 else str(min(pct, 100))


# Data only: what Lumi may do with it is in main._LUMI_FORECAST_RULE, above
# the data fence, where instructions belong (Hulk C2).
SHARE_HEADER = "\nSHARE OF EACH NUMBER (computed by Gohvio from this file):"


def share_lines(headline: Optional[Dict[str, Any]]) -> List[str]:
    """v91.18 - Emily, 28 Oct 2026: "add another question about the bookings
    i.e. how much % will this impact my bookings? give me an estimate." The
    estimate is code's, not the model's: the dollars on flagged records as a
    share of that number's total in this file, per pipeline, forecast and
    bookings. Lumi quotes it; she never computes one (D-20261027-01)."""
    out: List[str] = []
    bucket = (headline or {}).get("bucket_a") or []
    # Error lines (bucket_b) also make a number "may be off" (Prof Xavier, 13 Nov):
    # such a number gets no dollar share, never "none".
    errs = {x.get("metric"): int(x.get("records") or 0)
            for x in (headline or {}).get("bucket_b") or [] if x.get("records")}
    for b in bucket:
        total = b.get("total_dollars") or 0
        word = METRIC_WORD.get(b.get("metric"), b.get("label", "this number"))
        # The forecast holding exactly the pipeline's (or bookings') rows gets
        # no share of its own, so two are never added (Prof Xavier), and a
        # pointer, so Lumi never says it has none (Dr Strange DS-LC22).
        if b.get("same_as") == PIPELINE:
            out.append(f"- Share: {word} is built from the same records as pipeline; "
                       "its share is that line. Never add the two.")
            continue
        # v113.54 - a list in several currencies has no dollar share (its
        # amounts are never added together); the count is the answer.
        mix = b.get("currency_mix")
        if mix:
            k = int(b.get("records") or 0)
            out.append(f"- Share: Gohvio has no dollar share for {word}: {mix['sentence']} "
                       f"{k:,} of those {int(b.get('population_records') or 0):,} records need review.")
            continue
        # v102.43 - removed: a forecast "built on bookings" line. v102.37 (D-20261113-06)
        # stopped the forecast borrowing bookings' status; same_as is pipeline only.
        if total <= 0:
            continue
        # Vision: the base is said, so a percent never reads as the
        # customer's reported bookings.
        n = b.get("population_records") or 0
        base = (f" (Base: {n:,} closed-won {'deal' if n == 1 else 'deals'} in this file, positive "
                "amounts as exported; not the customer's reported bookings.)"
                if b.get("metric") == BOOKINGS and n else "")
        # A split-only number (no rule hit, but records that may belong in another
        # number) gets no dollar share, never "none" beside its "may be off" line
        # (Prof Xavier BLOCKER, 29 Oct).
        if not b.get("records") and b.get("split_records"):
            k = b["split_records"]
            out.append(f"- Share: Gohvio has no dollar share for {word} from this file: "
                       f"{k:,} {'record' if k == 1 else 'records'} may not belong in it (see its line), "
                       f"and no dollars were put against {'it' if k == 1 else 'them'}.{base}")
            continue
        if not b.get("records") and errs.get(b.get("metric")):
            k = errs[b["metric"]]
            out.append(f"- Share: Gohvio has no dollar share for {word} from this file: "
                       f"{k:,} {'record has' if k == 1 else 'records have'} errors that may distort "
                       f"it (see its line), and no dollars were put against {'it' if k == 1 else 'them'}.{base}")
            continue
        pct = share_pct(b.get("needs_review_dollars") or 0, total)
        if not pct:
            if b.get("records"):
                # Flagged rows with no amount: not "none" (Prof Xavier).
                out.append(f"- Share: {b['records']:,} flagged "
                           f"{'record' if b['records'] == 1 else 'records'} in {word} "
                           f"{'has' if b['records'] == 1 else 'have'} no amount, so Gohvio has "
                           f"no dollar share for it from this file.{base}")
            else:
                # Every number with a total gets a line, so "give me an
                # estimate" always has an answer to quote (DS-LC21).
                # The headline's own words: a deal can fail a rule saved at another
                # level and still not count here (v102.37; Dr Strange DS-131-R2).
                out.append(f"- Share: none of {b['total_display']} in {word} needs review.{base}")
            continue
        # Measured, not a ceiling: what needs review, never "off by up to"
        # (Hulk C1, Prof Xavier).
        line = (f"- Share: {b['needs_review_display']} of {b['total_display']} in {word} "
                f"({pct}%) sits on records that break the customer's rules, so that much "
                f"of {word} needs review before you rely on it. It is not a measured error "
                "and the real gap can be higher or lower.")
        if b.get("no_value_records"):
            line += (f" {b['no_value_records']} flagged "
                     f"{'record has' if b['no_value_records'] == 1 else 'records have'} "
                     "no amount, so they are not in it.")
        out.append(line + base)
    return [SHARE_HEADER] + out if out else []


def lumi_context(headline: Optional[Dict[str, Any]], shares: bool = False) -> str:
    """The headline's own sentences, for a Lumi system prompt.

    Only sentences this module already wrote, copied verbatim, so every number
    Lumi can quote came from code. Empty headline, empty string. Who Lumi is
    and how she thinks come from lumi/persona.py, not from here.
    """
    parts: List[str] = []
    if isinstance(headline, dict) and headline.get("lines"):
        parts.append("\nSCAN HEADLINE (computed by Gohvio; quote exactly, never add "
                     "these figures together, never state a percentage"
                     + (" other than a Share line's" if shares else "") + "):")
        if headline.get("list_type_line"):
            parts.append("- " + headline["list_type_line"])
        if headline.get("reasons_headline"):
            parts.append("- Headline: " + headline["reasons_headline"] + ". (Inflated or "
                         "understated only where these rows prove it; \"may be off\" means the "
                         "file does not show which way. Explain the reasons below; never "
                         "call a direction the headline does not.)")
        if headline.get("level_line"):
            parts.append("- " + headline["level_line"])
        for b in headline.get("bucket_a") or []:
            parts.append("- " + b["line"] + (" " + b["detail"] if b.get("detail") else "")
                         + (" " + b["note"] if b.get("note") else "")
                         + (" " + b["explain"]["why"] if (b.get("explain") or {}).get("why") else "")
                         + (" " + b["also_forecast"] if b.get("also_forecast") else "")
                         # v88.13 (Prof Xavier) - the screen shows this money once.
                         + (f" (These are the same records as the {b['same_as']} line: "
                            "never add the two.)" if b.get("same_as") else ""))
            # v113.54 - per currency, never one figure.
            mix = b.get("currency_mix")
            if mix and mix.get("by_currency_line"):
                _n_cur = sum(int(x.get("records") or 0) for x in mix.get("by_currency") or [])
                parts.append(f"- {b['label'][:1].upper() + b['label'][1:]} by currency, the {_n_cur:,} "
                             f"{_plural(_n_cur, 'record', 'records')} with a positive amount (never add "
                             f"these together or convert them): {mix['by_currency_line']}.")
                if mix.get("needs_review_by_currency_line"):
                    parts.append(f"- {b['label'][:1].upper() + b['label'][1:]} needing review, by "
                                 f"currency: {mix['needs_review_by_currency_line']}.")
            # v102.36 (Emily, 12 Nov 2026) - "how did you get $53M?" The
            # definition, denominator and reasons behind the line above.
            parts.extend("- " + x for x in breakdown_lines(b))
        cwa = headline.get("closed_won_arr")
        if cwa and cwa.get("line"):
            parts.append("- " + cwa["line"])
        mix = headline.get("currency_mix")
        if mix:
            parts.append("- Currency: " + (mix.get("line") or "") + " " + (mix.get("options") or ""))
        for b in headline.get("bucket_b") or []:
            parts.append("- " + b["line"] + " " + b["detail"])
        if headline.get("clean_line"):
            parts.append("- " + headline["clean_line"])
        if headline.get("thin_line"):
            parts.append("- " + headline["thin_line"])
        mnb = headline.get("may_not_be_buyers")
        if mnb:
            parts.append("- " + mnb["line"])
        for c in headline.get("coverage") or []:
            parts.append("- Coverage: " + c["text"])
        rr = headline.get("rules_ran") or {}
        if rr.get("line"):
            parts.append("- " + rr["line"])
        parts.append("- " + (headline.get("template_line") or TEMPLATE_LINE))
        parts.append("- " + FLAGGED_NOTE)
        parts.append("- " + duplicate_evidence_line(headline.get("duplicate_email_groups")))
        ex = examples_line(headline.get("examples"))
        if ex:
            parts.append("- " + ex)
        # Only the question routes get Shares; the scan verdict is a results
        # task and keeps its no-percent rule (Hulk B1).
        if shares:
            parts.extend(share_lines(headline))
    # One line each, so a rule name with a line break cannot fake a line (Hulk).
    parts = [" ".join(p.split()) if p.startswith("- ") else p for p in parts]
    return ("\n" + "\n".join(parts)) if parts else ""
