"""
Gohvio Business Risk Score - the single scoring model.

    Business Risk Score = Business Impact x Financial Exposure x Confidence x Blast Radius

Each dimension is 1..5, so the score is 1..625. It is computed PER FINDING
(one rule failing across N rows is ONE finding), never per dataset.

Authoritative spec:
    02 Product/Scoring Framework/gohvio-business-risk-score-v1.md
Enforcement skill:
    02 Product/Claude-Skills/gohvio-business-risk-score/SKILL.md

This module REPLACES, as a customer-facing score:
  - the weighted rule score  MAX(0, 1 - 8 * violation_rate)  -> 0..100%
  - quality/detection.py :: calculate_quality_score()        -> 0..100%
  - the bands Trustworthy / Functional / At risk / Broken
  - the letter grades A..F

Both retired percentages may still be computed internally as a density
signal, but neither is ever surfaced to a human as "the score".

Design rules that must not be broken:
  1. Money is never hidden inside the score. Every finding carries both a
     risk score AND a dollar exposure, reported separately.
  2. A dollar figure is never invented. If the dataset has no amount field
     and nothing to roll up from, exposure_quantified is False and the
     finding says so in words.
  3. Severity floors only ever RAISE severity, never lower it. The raw
     score stays visible next to the floored tier so the number can be
     reverse-engineered.
  4. Dataset rollup takes the WORST finding, never an average, and
     de-duplicates dollars by record id.

Author: Gohvio (Emily, with Kian)
Version: risk_score v1.0 - 2026-08-31
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:  # pandas is present in the backend, but keep the module importable without it
    import pandas as pd
except Exception:  # pragma: no cover
    pd = None  # type: ignore


FRAMEWORK_VERSION = "business-risk-score-v1.0"

# ─── Dimension 1: Business Impact ────────────────────────────────────────────

IMPACT_LABELS: Dict[int, str] = {
    1: "Hygiene",
    2: "Reporting",
    3: "Pipeline",
    4: "Forecast",
    5: "Bookings / Revenue",
}

# What kind of money a finding at each impact level puts at risk. Drives the
# dollar-threshold severity floors. A rule may override with `exposure_kind`.
IMPACT_TO_EXPOSURE_KIND: Dict[int, str] = {
    1: "none",
    2: "none",
    3: "pipeline",
    4: "forecast",
    5: "bookings",
}

# ─── Dimension 2: Financial Exposure ─────────────────────────────────────────
# (upper bound of band, band score). Upper bound is exclusive at the top edge
# except for band 5, which is unbounded.
EXPOSURE_BANDS: List[Tuple[float, int]] = [
    (10_000.0, 1),
    (50_000.0, 2),
    (250_000.0, 3),
    (1_000_000.0, 4),
]
EXPOSURE_LABELS: Dict[int, str] = {
    1: "under $10,000",
    2: "$10,000 to $50,000",
    3: "$50,000 to $250,000",
    4: "$250,000 to $1,000,000",
    5: "over $1,000,000",
}

UNQUANTIFIED_PHRASE = (
    "financial exposure unquantified - no amount field in this dataset"
)

# v42.01 - the third unquantified case, added to the framework doc as v1.1.
# The money column exists; the affected rows are empty of money BECAUSE THAT IS
# WHAT THE FINDING IS. Summing them gives $0, and printing $0 as a confirmed
# exposure tells the customer the problem is worth nothing. That is the silent
# zero wearing a dollar sign. The wording has to differ from the phrase above,
# which would be untrue here: the field is present, it is empty, and that is
# the entire point of the finding.
NO_MONEY_ON_ROWS_PHRASE = (
    "financial exposure unquantified - these records have no amount recorded"
)

# v113.54 (Emily, 17 Nov 2026) - the fourth unquantified case. The list's
# currency column holds more than one code, so its amounts are never added
# into one dollar figure (guardrails/currency.py). Supersedes D-20261116-04.
MIXED_CURRENCY_PHRASE = (
    "financial exposure unquantified - amounts are in more than one currency"
)

# ─── Dimension 3: Confidence ─────────────────────────────────────────────────

CONFIDENCE_LABELS: Dict[int, str] = {
    1: "Possible",
    2: "Likely",
    3: "Strong",
    4: "Very Strong",
    5: "Certain",
}

# A POLICY rule the customer has not confirmed is never "Certain": Gohvio's
# opinion about how someone else's business should run tops out at Very Strong.
# A DETERMINISTIC rule is exempt - "this field is empty" and "this date is
# after that date" are facts about the data, not opinions about the business,
# so they may reach 5 without customer confirmation.
UNCONFIRMED_CONFIDENCE_CAP = 4
# Staleness / time-in-stage / volume-anomaly signals are never above "Likely".
# Unusual is not the same as wrong; it may be a strategic deal.
HEURISTIC_CONFIDENCE_CAP = 2

# ─── Dimension 4: Blast Radius ───────────────────────────────────────────────
# (upper bound of band inclusive, band score); 250+ is band 5.
BLAST_BANDS: List[Tuple[int, int]] = [
    (1, 1),
    (10, 2),
    (50, 3),
    (250, 4),
]
BLAST_LABELS: Dict[int, str] = {
    1: "Isolated",
    2: "Small",
    3: "Moderate",
    4: "Broad",
    5: "Systemic",
}

# Blast radius is records x teams x periods x systems. If at least this many
# spread conditions hold, the record-count band is escalated by exactly one.
SPREAD_ESCALATION_THRESHOLD = 2

# ─── Severity tiers ──────────────────────────────────────────────────────────

LOW, MEDIUM, HIGH, CRITICAL, SEVERE = "LOW", "MEDIUM", "HIGH", "CRITICAL", "SEVERE"

SEVERITY_ORDER: List[str] = [LOW, MEDIUM, HIGH, CRITICAL, SEVERE]
SEVERITY_RANK: Dict[str, int] = {s: i for i, s in enumerate(SEVERITY_ORDER)}

SEVERITY_EMOJI: Dict[str, str] = {
    LOW: "\U0001F7E2",       # green circle
    MEDIUM: "\U0001F7E1",    # yellow circle
    HIGH: "\U0001F7E0",      # orange circle
    CRITICAL: "\U0001F534",  # red circle
    SEVERE: "\U0001F6A8",    # rotating light
}

# (inclusive lower bound, tier). Checked high to low.
TIER_BANDS: List[Tuple[int, str]] = [
    (400, SEVERE),
    (200, CRITICAL),
    (75, HIGH),
    (25, MEDIUM),
    (1, LOW),
]


def tier_for_score(score: int) -> str:
    """Map a 1..625 risk score onto a severity tier (before floors)."""
    for lower, tier in TIER_BANDS:
        if score >= lower:
            return tier
    return LOW


def max_severity(a: str, b: str) -> str:
    """Return whichever severity is worse. Floors may only ever raise."""
    return a if SEVERITY_RANK.get(a, 0) >= SEVERITY_RANK.get(b, 0) else b


# ─── Severity floors ─────────────────────────────────────────────────────────
#
# Floors exist so a $750K forecast error is never a Medium just because it
# happened once. They override the arithmetic and only ever raise severity.
# `floor_class` is declared on the catalog rule; the dollar floors are derived
# at runtime from exposure_kind + the actual dollars.

FLOOR_CLASS_MINIMUMS: Dict[str, Tuple[str, str]] = {
    # floor_class: (minimum severity, human reason)
    "bookings_discrepancy": (HIGH, "any direct bookings discrepancy"),
    "revenue_recognition": (CRITICAL, "revenue-recognition-related issue"),
    "closed_won_contradiction": (
        CRITICAL,
        "Closed Won with contradictory commercial data",
    ),
    "duplicate_pipeline": (
        HIGH,
        "duplicate opportunity causing double-counted pipeline",
    ),
    "duplicate_bookings": (
        CRITICAL,
        "duplicate opportunity causing double-counted bookings",
    ),
    "exec_reporting": (
        CRITICAL,
        "systemic issue affecting executive reporting",
    ),
}

VALID_FLOOR_CLASSES = frozenset(FLOOR_CLASS_MINIMUMS)

# (exposure_kind, dollar threshold exclusive-above, minimum severity, reason)
DOLLAR_FLOORS: List[Tuple[str, float, str, str]] = [
    ("forecast", 500_000.0, HIGH, "forecast exposure > $500,000"),
    ("forecast", 1_000_000.0, CRITICAL, "forecast exposure > $1,000,000"),
    ("pipeline", 1_000_000.0, HIGH, "pipeline exposure > $1,000,000"),
    ("pipeline", 5_000_000.0, CRITICAL, "pipeline exposure > $5,000,000"),
    ("bookings", 500_000.0, CRITICAL, "bookings discrepancy > $500,000"),
]


def _dollar_floors(exposure_kind: str, dollars: float, quantified: bool
                   ) -> List[Tuple[str, str]]:
    """Dollar-threshold floors that fire for this finding.

    An unquantified finding cannot trip a dollar floor - we have not seen the
    money, so we do not get to claim it. Guessing here is how a tool loses an
    executive's trust.
    """
    if not quantified:
        return []
    out: List[Tuple[str, str]] = []
    for kind, threshold, minimum, reason in DOLLAR_FLOORS:
        if kind == exposure_kind and dollars > threshold:
            out.append((minimum, reason))
    return out


# ─── Money-column detection ──────────────────────────────────────────────────
#
# Exposure is never "opportunity amount" alone. Any of these count.
#
# DELIBERATELY ABSENT: firmographic account revenue (`annual_revenue`,
# `annualrevenue`, `AnnualRevenue`, `company_size_revenue`). That column is how
# big the customer's business is, not how much of Gohvio's customer's money a
# defect puts at risk. Counting it would make a duplicate-account rule on a
# 5,000-row company export report several billion dollars of exposure and turn
# every hygiene finding Severe. A company file with no deal amounts stays
# honestly unquantified, or inherits value from linked opportunities. Do not
# "fix" this by adding the pattern.

MONEY_FIELD_PATTERNS: List[str] = [
    r"^amount$",
    r"^deal[_ ]?amount$",
    r"^opportunity[_ ]?amount$",
    r"^expected[_ ]?value$",
    r"^forecast[_ ]?amount$",
    r"^line[_ ]?item[_ ]?amount$",
    r"^total[_ ]?line[_ ]?item",
    r"^contract[_ ]?value$",
    r"^tcv$",
    r"^acv$",
    r"^arr$",
    r"^annual[_ ]?recurring[_ ]?revenue$",
    r"^booked[_ ]?arr$",
    r"^mrr$",
    r"^bookings?$",
    r"^pipeline[_ ]?value$",
    r"^revenue$",
    r"^total[_ ]?revenue$",
    r"^hs_?(deal_?)?amount",
    r"^hs_?acv$",
    r"^hs_?arr$",
    r"^hs_?tcv$",
    r"^hs_?projected_?amount",
    # v39.01 - added after the MQL demo file reported "unquantified" while
    # holding $13.36M in a column called `pipeline_amount`. Every name below is
    # money attached to a deal or a contract, never firmographic account size.
    r"^pipeline[_ ]?amount$",
    r"^deal[_ ]?value$",
    r"^opportunity[_ ]?value$",
    r"^expected[_ ]?revenue$",
    r"^forecast[_ ]?value$",
    r"^weighted[_ ]?(pipeline[_ ]?|forecast[_ ]?)?amount$",
    r"^weighted[_ ]?(pipeline[_ ]?|forecast[_ ]?)?value$",
    r"^annual[_ ]?contract[_ ]?value$",
    r"^total[_ ]?contract[_ ]?value$",
    r"^booking[_ ]?(amount|value)$",
    # v113.54 (Dr Strange B2) - the plural, as Emily's demo file spells it.
    r"^bookings[_ ]?(amount|value)$",
    r"^closed?[_ ]?won[_ ]?(amount|value)$",
    r"^net[_ ]?new[_ ]?arr$",
]

# Columns that look like they carry money but whose exact name Gohvio does not
# recognise. These are NEVER summed - the framework forbids inventing a dollar
# figure, and a column called `discount_amount` or `target_revenue` would poison
# exposure if guessed at. They exist so the product can say the honest, useful
# thing instead of a dead end: "your file has a column called X that may hold
# money; confirm it and this finding will quantify."
MONEY_CANDIDATE_PATTERNS: List[str] = [
    r"amount",
    r"pipeline",
    r"bookings?",
    r"acv|arr|tcv|mrr",
    r"val",                                  # value, contract_val, deal_val
    r"deal[_ ]?size|opp(ortunity)?[_ ]?size",
    r"forecast",
    r"revenue",
    r"price|spend|budget",
    r"usd|eur|gbp|cad|aud|sgd",
]

# Firmographic size columns. Never money-at-risk, and never offered as a
# candidate either - suggesting them would invite the exact mistake the
# framework exists to prevent.
MONEY_CANDIDATE_EXCLUSIONS: List[str] = [
    r"annual[_ ]?revenue",
    r"company[_ ]?revenue",
    r"revenue[_ ]?range|revenue[_ ]?band|revenue[_ ]?bucket",
    r"employee|headcount|company[_ ]?size",
]

# Preference order when a frame carries several money columns. Contract/booked
# value beats a raw amount because it is the number that hits the P&L.
MONEY_FIELD_PRIORITY: List[str] = [
    "booked_arr", "bookings", "booking_amount", "booking_value",
    "closed_won_amount", "closed_won_value",
    "contract_value", "total_contract_value", "annual_contract_value",
    "tcv", "acv", "arr", "net_new_arr",
    "annual_recurring_revenue", "revenue", "total_revenue",
    "forecast_amount", "forecast_value", "expected_value", "expected_revenue",
    "amount", "deal_amount", "deal_value",
    "opportunity_amount", "opportunity_value",
    "line_item_amount",
    "pipeline_amount", "pipeline_value",
    "weighted_amount", "weighted_value",
    "mrr",
]

_MONEY_RE = [re.compile(p, re.IGNORECASE) for p in MONEY_FIELD_PATTERNS]
_MONEY_CANDIDATE_RE = [re.compile(p, re.IGNORECASE) for p in MONEY_CANDIDATE_PATTERNS]
_MONEY_EXCLUDE_RE = [re.compile(p, re.IGNORECASE) for p in MONEY_CANDIDATE_EXCLUSIONS]


def _norm_col(name: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")


def find_money_columns(df) -> List[str]:
    """Every column in `df` that plausibly carries money, best first."""
    if df is None or not hasattr(df, "columns"):
        return []
    hits: List[str] = []
    for col in df.columns:
        norm = _norm_col(col)
        if any(rx.match(norm) for rx in _MONEY_RE):
            hits.append(col)

    def rank(col: str) -> int:
        norm = _norm_col(col)
        for i, pref in enumerate(MONEY_FIELD_PRIORITY):
            if norm == pref or norm.endswith("_" + pref):
                return i
        return len(MONEY_FIELD_PRIORITY)

    hits.sort(key=rank)
    return hits


def find_money_candidate_columns(df) -> List[str]:
    """Columns that look like money but whose name Gohvio does not recognise.

    Never summed. Used only so an unquantified finding can name the column the
    user probably meant, instead of telling them their file has no money in it
    when they can plainly see that it does. That message is what sent this
    release back to the workshop.
    """
    if df is None or not hasattr(df, "columns"):
        return []
    known = {str(c) for c in find_money_columns(df)}
    out: List[str] = []
    for col in df.columns:
        if str(col) in known:
            continue
        norm = _norm_col(col)
        if any(rx.search(norm) for rx in _MONEY_EXCLUDE_RE):
            continue
        if not any(rx.search(norm) for rx in _MONEY_CANDIDATE_RE):
            continue
        # Must actually hold numbers. A `pipeline_stage` text column matches the
        # word "pipeline" and is not money.
        if not _column_is_numeric_ish(df, col):
            continue
        out.append(col)
    return out


def _column_is_numeric_ish(df, col) -> bool:
    """True when at least half the non-empty cells coerce to a non-zero number."""
    try:
        series = df[col]
    except Exception:
        return False
    def _is_blank(v: Any) -> bool:
        # NaN is blank, not "a cell that failed to be a number". Counting NaN
        # as a failure is what hid `deal_size_usd` on a file where only a third
        # of the rows carried a deal at all.
        if v is None:
            return True
        if isinstance(v, float) and math.isnan(v):
            return True
        return str(v).strip().lower() in ("", "nan", "none", "null", "-")

    try:
        values = [v for v in series.tolist() if not _is_blank(v)]
    except Exception:
        return False
    values = values[:500]
    if not values:
        return False
    numeric = sum(1 for v in values if _to_number(v) != 0.0)
    return numeric >= max(1, len(values) // 2)


_CURRENCY_STRIP = re.compile(r"[^0-9eE.\-+]")


def _to_number(v: Any) -> float:
    """Coerce a cell to a float. '$1,250.00' -> 1250.0. Junk -> 0.0."""
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return 0.0 if (isinstance(v, float) and math.isnan(v)) else float(v)
    s = str(v).strip()
    if not s:
        return 0.0
    negative = s.startswith("(") and s.endswith(")")  # accounting negatives
    s = _CURRENCY_STRIP.sub("", s)
    if s in ("", "-", "+", ".", "-.", "+."):
        return 0.0
    try:
        n = float(s)
    except ValueError:
        return 0.0
    return -n if negative else n


def sum_money(df, rows: Optional[Sequence] = None,
              money_col: Optional[str] = None,
              signed: bool = False) -> Tuple[float, Optional[str]]:
    """Sum the money on `rows` of `df`. Returns (dollars, column used).

    Returns (0.0, None) when the frame carries no money column at all - the
    caller must then mark the finding unquantified rather than reporting $0,
    because "no money here" and "we could not see the money" are different
    statements and only one of them is honest.

    `signed=True` returns the raw total instead of its magnitude. Exposure is
    always reported as a magnitude, but the caller needs the sign to tell a
    genuinely empty set of rows from a set that nets to zero, or one that is
    negative. v42.01: a total of -$24,000 across ten rows is not $24,000 of
    exposure and is not grounds for calling the finding quantified.
    """
    if df is None or len(df) == 0:
        return 0.0, None
    col = money_col or (find_money_columns(df) or [None])[0]
    if col is None:
        return 0.0, None
    sub = df if rows is None else df.loc[[r for r in rows if r in df.index]]
    if len(sub) == 0:
        return 0.0, col
    total = float(sum(_to_number(v) for v in sub[col].tolist()))
    return (total if signed else abs(total)), col


# ─── Exposure ────────────────────────────────────────────────────────────────

def exposure_band(dollars: float) -> int:
    for upper, band in EXPOSURE_BANDS:
        if dollars < upper:
            return band
    return 5


@dataclass
class ExposureResult:
    dollars: float
    band: int
    quantified: bool
    source_field: Optional[str] = None
    source: str = "none"        # "direct" | "linked" | "none"
    note: str = ""
    # v39.01 - when unquantified, why. "no_money_column" means the file really
    # has none. "unrecognised_column" means it probably does and Gohvio could
    # not confirm which, which is a question for the user, not a dead end.
    # v42.01 adds "no_money_on_affected_rows": the column is there and readable,
    # the affected rows are simply empty of money, which is usually the finding.
    reason: str = ""            # "" | "no_money_column" | "unrecognised_column"
                                #    | "no_money_on_affected_rows"
    candidate_fields: List[str] = field(default_factory=list)
    # v113.55 - the money on these rows per currency, for display only
    # (currency.money_on_rows). Never read by the score or the bands.
    by_currency: Optional[Dict[str, Any]] = None

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["plain"] = self.plain_english()
        return d

    def plain_english(self) -> str:
        """One sentence a non-technical reader can act on."""
        if self.quantified:
            where = f" (read from the {self.source_field} column)" if self.source_field else ""
            if self.source == "linked":
                return (f"{format_money(self.dollars)} of value, rolled up from the "
                        f"deals these records are linked to{where}.")
            return f"{format_money(self.dollars)} sits on the records involved{where}."
        if self.reason == "mixed_currency":
            return ("No dollar figure. This list's amounts are in more than one currency, so "
                    "Gohvio doesn't add them into one figure until they're converted to USD.")
        if self.reason == "no_money_on_affected_rows":
            where = f" in {self.source_field}" if self.source_field else ""
            return (f"No dollar figure. Your file does have an amount column{where}, "
                    "but the records this finding is about have nothing recorded in "
                    "it, which is usually the whole point of the finding. Gohvio "
                    "will not print $0 as though the problem were worth nothing.")
        if self.reason == "unrecognised_column" and self.candidate_fields:
            names = ", ".join(str(c) for c in self.candidate_fields[:3])
            return ("No dollar figure yet. Your file has a column called "
                    f"{names} that looks like it holds money, but Gohvio does not "
                    "recognise that name as a deal amount. Confirm it and this "
                    "finding will show a dollar figure. Gohvio never guesses at money.")
        return ("No dollar figure. This file has no deal amount, contract value or "
                "pipeline column to read from, so Gohvio cannot say how much money "
                "is at stake, and it will not invent a number.")


def compute_exposure(df, rows: Optional[Sequence] = None,
                     linked_frames: Optional[Dict[str, Any]] = None,
                     link_key: Optional[str] = None) -> ExposureResult:
    """compute_exposure_scored, plus the per-currency money on the same rows
    (v113.55, Emily 18 Nov 2026). Only on a list with a currency column: a list
    without one keeps its single-figure exposure as before. Display only - the
    dollars, band and quantified flag are exactly what the scorer returned."""
    res = _compute_exposure_scored(df, rows, linked_frames, link_key)
    try:
        from . import currency as _ccy
        if df is not None and len(df) and _ccy.currency_column(df) is not None:
            col = (find_money_columns(df) or [None])[0]
            res.by_currency = _ccy.money_on_rows(df, rows, col)
    except Exception as exc:
        import logging
        logging.getLogger(__name__).warning("per-currency money skipped: %s", exc)
        res.by_currency = None
    return res


def _compute_exposure_scored(df, rows: Optional[Sequence] = None,
                             linked_frames: Optional[Dict[str, Any]] = None,
                             link_key: Optional[str] = None) -> ExposureResult:
    """Financial exposure for a set of affected rows.

    Order of resolution, per the framework:
      1. A money column on the affected records themselves.
      2. Roll up from linked opportunity/deal/contract records, if those were
         uploaded. A contact-level defect inherits the value of the pipeline
         it touches.
      3. Otherwise band 1 and quantified=False, carrying the words
         "financial exposure unquantified - no amount field in this dataset".

    v42.01 adds a case between 1 and 2. Finding the column is not the same as
    finding money in it. A rule like "opportunities must carry a pipeline value"
    selects, by construction, exactly the rows where that column is empty. Sum
    them and the answer is $0, and $0 printed as a confirmed exposure tells the
    customer the problem does not matter. So when the column is readable but the
    affected rows hold nothing positive, the finding is unquantified, not zero.
    """
    # v113.54 - a list in more than one currency is never priced in one figure.
    from . import currency as _ccy
    if df is not None and len(df) and _ccy.is_mixed(df):
        col = (find_money_columns(df) or [None])[0]
        return ExposureResult(
            dollars=0.0, band=1, quantified=False,
            source_field=col, source="none",
            note=MIXED_CURRENCY_PHRASE, reason="mixed_currency",
        )
    total, col = sum_money(df, rows, signed=True)
    if col is not None and total > 0:
        return ExposureResult(
            dollars=abs(total), band=exposure_band(abs(total)), quantified=True,
            source_field=col, source="direct",
        )
    # The linked rollup now gets its turn even when a money column was found,
    # because a column that is empty on these rows has told us nothing. If the
    # customer uploaded the deals these records touch, that is a real answer and
    # it beats an honest shrug.
    linked = _rollup_from_linked(df, rows, linked_frames, link_key)
    if linked is not None:
        return linked

    if col is not None:
        # A negative total lands here too, deliberately. A sum of -$24,000
        # across ten rows is not $24,000 of exposure, and reporting it as
        # quantified would put a confident number on a column Gohvio has just
        # discovered it cannot trust.
        return ExposureResult(
            dollars=0.0, band=1, quantified=False,
            source_field=col, source="none",
            note=NO_MONEY_ON_ROWS_PHRASE,
            reason="no_money_on_affected_rows",
        )

    candidates = find_money_candidate_columns(df)
    return ExposureResult(
        dollars=0.0, band=1, quantified=False, source="none",
        note=UNQUANTIFIED_PHRASE,
        reason="unrecognised_column" if candidates else "no_money_column",
        candidate_fields=[str(c) for c in candidates[:5]],
    )


LINK_KEY_CANDIDATES: List[str] = [
    "record_id", "id", "contact_id", "company_id", "account_id",
    "associated_company", "company", "email",
]
LINK_BACKREF_CANDIDATES: List[str] = [
    "linked_record_id", "associated_contact_id", "associated_contact",
    "associated_company", "contact_id", "company_id", "account_id",
    "primary_contact", "company", "email",
]


def _rollup_from_linked(df, rows, linked_frames, link_key) -> Optional[ExposureResult]:
    """Sum money on opportunity-ish frames that reference the affected rows.

    Returns None when there is nothing to roll up, which is different from
    rolling up to zero.
    """
    if not linked_frames or df is None or len(df) == 0:
        return None

    sub = df if rows is None else df.loc[[r for r in rows if r in df.index]]
    if len(sub) == 0:
        return None

    key_col = link_key or _first_present(sub, LINK_KEY_CANDIDATES)
    if key_col is None:
        return None
    keys = {str(v).strip().lower() for v in sub[key_col].tolist()
            if v is not None and str(v).strip() != ""}
    if not keys:
        return None

    total = 0.0
    used_field: Optional[str] = None
    seen_ids: set = set()

    for frame_name, frame in linked_frames.items():
        if frame is None or len(frame) == 0 or frame is df:
            continue
        money_cols = find_money_columns(frame)
        if not money_cols:
            continue
        # v113.54 - a linked list in several currencies is never added up either.
        from . import currency as _ccy
        if _ccy.is_mixed(frame):
            continue
        back_col = _first_present(frame, LINK_BACKREF_CANDIDATES)
        if back_col is None:
            continue
        mask = [str(v).strip().lower() in keys for v in frame[back_col].tolist()]
        matched = frame[mask] if hasattr(frame, "__getitem__") else None
        if matched is None or len(matched) == 0:
            continue
        id_col = _first_present(matched, ["record_id", "id", "opportunity_id", "deal_id"])
        for idx in matched.index:
            uid = (frame_name,
                   str(matched.at[idx, id_col]) if id_col else f"__idx__{idx}")
            if uid in seen_ids:
                continue
            seen_ids.add(uid)
            total += abs(_to_number(matched.at[idx, money_cols[0]]))
        used_field = used_field or money_cols[0]

    if used_field is None or not seen_ids:
        return None

    # v42.01 - the docstring above has always said that nothing to roll up is
    # different from rolling up to zero. The code did not honour it: nine linked
    # records with empty amount fields produced a confident $0. Same silent zero,
    # one layer down. Returning None hands the finding back to the caller, which
    # will report it unquantified.
    if total <= 0:
        return None

    return ExposureResult(
        dollars=total, band=exposure_band(total), quantified=True,
        source_field=used_field, source="linked",
        note=(f"rolled up from {len(seen_ids)} linked record(s); this dataset "
              f"carries no amount field of its own"),
    )


def _first_present(df, candidates: Sequence[str]) -> Optional[str]:
    lookup = {_norm_col(c): c for c in df.columns}
    for cand in candidates:
        if _norm_col(cand) in lookup:
            return lookup[_norm_col(cand)]
    return None


# ─── Blast radius ────────────────────────────────────────────────────────────

@dataclass
class BlastResult:
    band: int
    label: str
    record_count: int
    base_band: int
    escalated: bool = False
    spread_reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def blast_band_from_count(record_count: int) -> int:
    if record_count <= 0:
        return 1
    for upper, band in BLAST_BANDS:
        if record_count <= upper:
            return band
    return 5


def compute_blast_radius(record_count: int,
                         owners: int = 0,
                         periods: int = 0,
                         exec_reports: int = 0,
                         source_systems: int = 0) -> BlastResult:
    """Record count is the floor, not the whole answer.

    Blast radius spans records x teams x periods x systems. 17 opportunities
    across 4 reps, 2 quarters and 3 executive reports is a bigger problem than
    "17 records". If at least two spread conditions hold, escalate by exactly
    one band, once, and record why.
    """
    base = blast_band_from_count(record_count)
    reasons: List[str] = []
    if owners >= 3:
        reasons.append(f"spans {owners} owners/teams")
    if periods >= 2:
        reasons.append(f"spans {periods} fiscal periods")
    if exec_reports >= 2:
        reasons.append(f"appears in {exec_reports} executive reports")
    if source_systems >= 2:
        reasons.append(f"originates in {source_systems} source systems")

    escalated = len(reasons) >= SPREAD_ESCALATION_THRESHOLD
    band = min(5, base + 1) if escalated else base
    return BlastResult(
        band=band, label=BLAST_LABELS[band], record_count=record_count,
        base_band=base, escalated=escalated and band != base,
        spread_reasons=reasons if escalated else [],
    )


def spread_from_frame(df, rows: Optional[Sequence] = None) -> Dict[str, int]:
    """Best-effort spread counts (owners, periods, source systems) from data.

    Executive-report spread cannot be inferred from a flat export - that is
    customer configuration - so it is left at 0 here and passed in by callers
    that know better.
    """
    out = {"owners": 0, "periods": 0, "exec_reports": 0, "source_systems": 0}
    if df is None or len(df) == 0:
        return out
    sub = df if rows is None else df.loc[[r for r in rows if r in df.index]]
    if len(sub) == 0:
        return out

    owner_col = _first_present(sub, ["hubspot_owner_id", "owner", "owner_id",
                                     "ownerid", "record_owner", "csm_owner"])
    if owner_col is not None:
        out["owners"] = len({str(v).strip().lower() for v in sub[owner_col].tolist()
                             if v is not None and str(v).strip() != ""})

    date_col = _first_present(sub, ["closedate", "close_date", "created_date",
                                    "createdate", "contract_start_date"])
    if date_col is not None and pd is not None:
        try:
            dts = pd.to_datetime(sub[date_col], errors="coerce")
            quarters = {f"{d.year}Q{(d.month - 1) // 3 + 1}"
                        for d in dts if d is not None and not pd.isna(d)}
            out["periods"] = len(quarters)
        except Exception:
            pass

    src_col = _first_present(sub, ["_source_system", "source_system", "_source_sheet",
                                   "crm_source", "system"])
    if src_col is not None:
        out["source_systems"] = len({str(v).strip().lower() for v in sub[src_col].tolist()
                                     if v is not None and str(v).strip() != ""})
    return out


# ─── Confidence ──────────────────────────────────────────────────────────────

def resolve_confidence(base_confidence: int,
                       deterministic: bool = False,
                       customer_confirmed: bool = False,
                       heuristic: bool = False) -> Tuple[int, str]:
    """Apply the confidence caps. Returns (confidence, note).

    Three kinds of rule, three ceilings:

      deterministic  - a fact about the data. The field is empty; this date is
                       after that one; these two numbers do not add up. May
                       reach 5 with no customer confirmation, because Gohvio
                       is not expressing an opinion, it is reading the file.
      policy         - Gohvio's default view of how a revenue org should run.
                       Capped at 4 unless the customer has confirmed the rule.
                       Our opinion about someone else's business is never
                       Certain.
      heuristic      - staleness, time-in-stage, volume anomaly, outlier.
                       Capped at 2. "In Negotiation 75 days" is not wrong; it
                       might be a strategic deal.

    Confidence is the dimension most easily inflated by accident, and
    inflating it is how Gohvio would become the Data Police. When torn, the
    framework says take the lower value - so do the caps.
    """
    c = max(1, min(5, int(base_confidence)))
    note = ""
    if heuristic and c > HEURISTIC_CONFIDENCE_CAP:
        note = (f"capped at {HEURISTIC_CONFIDENCE_CAP} - heuristic signal; "
                f"unusual is not the same as wrong")
        c = HEURISTIC_CONFIDENCE_CAP
    elif (not deterministic and not customer_confirmed
            and c > UNCONFIRMED_CONFIDENCE_CAP):
        note = (f"capped at {UNCONFIRMED_CONFIDENCE_CAP} - default policy rule "
                f"not confirmed by the customer")
        c = UNCONFIRMED_CONFIDENCE_CAP
    return c, note


# ─── Plain English ───────────────────────────────────────────────────────────
#
# v39.01. The dashboard used to print "impact 2 x exposure 1 x confidence 4 x
# blast 4" under every finding. That is the arithmetic, not the reasoning, and
# a revenue leader reading it learns nothing about their business. Every
# dimension now carries a sentence in the language the customer uses, and the
# sentences live here rather than in the UI so the app, the PDF and Lumi's chat
# answers cannot drift into three different explanations of the same number.

IMPACT_PLAIN: Dict[int, str] = {
    1: "It affects record tidiness only. No report or number you rely on depends on it.",
    2: "It distorts how your data reads in reports and segments, but not the money numbers.",
    3: "It affects pipeline: how much opportunity you think you have, and where it came from.",
    4: "It affects your forecast, the number you commit to.",
    5: "It affects booked revenue, the number that reaches your P&L.",
}

CONFIDENCE_PLAIN: Dict[int, str] = {
    1: "This is a weak signal and may well be fine.",
    2: "Something looks off, but unusual is not the same as wrong. This could be a deliberate exception.",
    3: "Your own business rules make this a clear error.",
    4: "More than one independent check agrees this is wrong.",
    5: "The data contradicts itself here, so it cannot be correct.",
}

BLAST_PLAIN: Dict[int, str] = {
    1: "It is confined to a single record.",
    2: "It touches a handful of records.",
    3: "It touches a moderate slice of the file.",
    4: "It is spread broadly across the file.",
    5: "It is systemic. It reaches far enough to move a report the whole team reads.",
}

# What the reader should understand a severity to mean, in one clause.
SEVERITY_PLAIN: Dict[str, str] = {
    LOW: "worth tidying up when you have time",
    MEDIUM: "worth fixing, because it is quietly distorting something you report on",
    HIGH: "fix this soon, because real pipeline or forecast money is riding on it",
    CRITICAL: "fix this now, because it is large enough to mislead an executive decision",
    SEVERE: "stop and fix this, because it can materially misstate revenue",
}


# ─── Finding ─────────────────────────────────────────────────────────────────

@dataclass
class Finding:
    """One rule's worth of risk. Never one row's worth."""
    rule_id: str
    name: str

    business_impact: int
    impact_label: str
    exposure_band: int
    exposure_label: str
    confidence: int
    confidence_label: str
    blast_radius: int
    blast_label: str

    risk_score: int
    arithmetic_severity: str
    severity: str
    floored: bool
    floor_reasons: List[str]

    # Money, always reported separately from the score.
    exposure_dollars: float
    exposure_quantified: bool
    exposure_source: str
    exposure_field: Optional[str]
    exposure_kind: str

    records_affected: int
    records_checked: int
    affected_rows: List[Any] = field(default_factory=list)
    record_ids: List[str] = field(default_factory=list)
    # v40.11 - the same rows, expressed as the row numbers a person sees when
    # they open the file. `affected_rows` holds pandas index labels, which start
    # at 0 at the first row of DATA; a spreadsheet starts at 1 and the header
    # eats a row, so a label of 0 is really sheet row 2, or row 4 on a file with
    # a title block above the header. The Issue Log was printing the labels, so
    # a customer told to inspect "Row 0" was looking at a row that does not
    # exist. These two fields are kept SEPARATE from affected_rows on purpose:
    # de-duplication, money summing and record identity all key off the labels,
    # and translating them in place would silently corrupt every one of those.
    sheet_rows: List[int] = field(default_factory=list)
    sheet_rows_known: bool = False

    spread_reasons: List[str] = field(default_factory=list)
    confidence_note: str = ""
    exposure_note: str = ""
    # v39.01 - why a finding is unquantified, and which column the user probably
    # meant. Carried on the finding so the UI can offer the fix in place.
    exposure_reason: str = ""
    exposure_candidates: List[str] = field(default_factory=list)
    exposure_plain: str = ""
    failure_mode: str = ""
    suggested_fix: str = ""
    object_type: str = ""
    department: str = ""
    dimension: str = "logic"
    # v40.1 - who wrote this rule. "guardrail" means the customer wrote it and
    # named it in their own language; "catalog" means it is Gohvio's opinion
    # about their business. The distinction drives the headline: a customer's
    # own definition of a broken record outranks ours, because they are the ones
    # who have to defend the number in their Monday pipeline review.
    origin: str = "catalog"     # "guardrail" | "catalog"
    status: str = "EVALUATED"   # EVALUATED | NOT_APPLICABLE | INCONCLUSIVE
    note: str = ""
    # v47.0 - how the money is spread across the records this finding caught.
    # Populated by `rollup()`, which is the only place holding both the finding
    # and the frame. None means it could not be worked out (no frame, no money
    # column, or the finding's dollars did not come from this file).
    #
    # A total is not a pattern. GR-125 reported "$11M at risk" on Emily's demo
    # file; four records, and two of them were $6.75M and $4.2M against a median
    # deal of $24,500. The number was arithmetically right and told the reader
    # something false - that a widespread problem was eating eleven million
    # dollars, when it was two large deals taking a normal length of time.
    exposure_concentration: Optional[Dict[str, Any]] = None
    # v47.0 - what a Gohvio default actually reads, so the customer can judge
    # whether to write it as a rule of their own. Empty on guardrails, where
    # the customer already knows: they wrote it.
    reads_columns: List[str] = field(default_factory=list)
    rule_logic: str = ""
    # v72.61 - for a duplicate rule: which records sit together (index labels,
    # one list per group). main.py labels them with Excel rows and CRM IDs.
    dup_groups: List[List[Any]] = field(default_factory=list)
    dup_group_sizes: List[int] = field(default_factory=list)   # full size of each group
    # v114.93 (Dr Strange B1) - the whole count for a duplicate rule: every record
    # that sits in a group, and how many groups. records_affected stays the
    # redundant copies (money is counted once); What stands out says both.
    dup_records: int = 0
    dup_group_count: int = 0
    # v113.55 (Emily, 18 Nov 2026) - the plain business headline ("250
    # opportunities have no Active Products"), built from the rule's typed
    # conditions by guardrails/plain_headline.py; "" falls back below. And the
    # money on the affected rows per currency (display only, never scored).
    business_headline: str = ""
    money: Optional[Dict[str, Any]] = None
    framework_version: str = FRAMEWORK_VERSION

    @property
    def emoji(self) -> str:
        return SEVERITY_EMOJI.get(self.severity, "")

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["emoji"] = self.emoji
        d["headline"] = self.headline()
        d["headline_plain"] = self.plain_english()
        d["exposure_display"] = (format_money(self.exposure_dollars)
                                 if self.exposure_quantified else "unquantified")
        d["why_this_severity"] = self.why_this_severity()
        d["dimension_breakdown"] = self.dimension_breakdown()
        d["what_plain"] = self.what_plain()
        d["headline_business"] = self.business_headline or self.business_fallback()
        d["impact_plain"] = IMPACT_PLAIN.get(self.business_impact, "")
        return d

    def business_fallback(self) -> str:
        """v113.55 - when no headline could be built from the rule's
        conditions: the count, the records and the rule's own name, with no
        "of the N checked" and no "break your guardrail"."""
        n = int(self.records_affected or 0)
        if self.origin == "guardrail" and self.name:
            verb = "doesn't" if n == 1 else "don't"
            return f'{n:,} record{"" if n == 1 else "s"} {verb} meet your rule "{self.name}".'
        return f"{n:,} record{'' if n == 1 else 's'} flagged: {self.name or self.rule_id}."

    def what_plain(self) -> str:
        """v71.60 - the Issue Log's one-line "what", in Emily's shape (4 Oct
        2026: "x out of 7 is against this rule, impact 12m forecast"). Every
        figure is already on the finding; nothing is computed here."""
        n = int(self.records_affected or 0)
        whose = "your rule" if self.origin == "guardrail" else "this Gohvio default"
        head = (f"{n:,} of {self.records_checked:,} records break {whose}."
                if self.records_checked else
                f"{n:,} record{'' if n == 1 else 's'} break{'s' if n == 1 else ''} {whose}.")
        money = (f"{format_money(self.exposure_dollars)} on these records"
                 if self.exposure_quantified else "no dollar amount on these records")
        return f"{head} Impact: {self.impact_label}, {money}."

    # ── v39.01 plain-English layer ────────────────────────────────────────────

    def exposure_plain_english(self) -> str:
        """One sentence about the money, or one honest sentence about its absence."""
        if self.exposure_plain:
            return self.exposure_plain
        if self.exposure_quantified:
            where = f" (read from the {self.exposure_field} column)" if self.exposure_field else ""
            if self.exposure_source == "linked":
                return (f"{format_money(self.exposure_dollars)} of value, rolled up from "
                        f"the deals these records are linked to{where}.")
            return (f"{format_money(self.exposure_dollars)} of "
                    f"{self.exposure_kind if self.exposure_kind != 'none' else 'value'} "
                    f"sits on the records involved{where}.")
        if self.exposure_reason == "mixed_currency":
            return ("No dollar figure. This list's amounts are in more than one currency, so "
                    "Gohvio doesn't add them into one figure until they're converted to USD.")
        if self.exposure_reason == "unrecognised_column" and self.exposure_candidates:
            names = ", ".join(self.exposure_candidates[:3])
            return ("No dollar figure yet. Your file has a column called "
                    f"{names} that looks like it holds money, but Gohvio does not "
                    "recognise that name as a deal amount. Confirm it and this "
                    "finding will show a dollar figure. Gohvio never guesses at money.")
        return ("No dollar figure. This file has no deal amount, contract value or "
                "pipeline column to read from, so Gohvio cannot say how much money "
                "is at stake, and it will not invent a number.")

    def why_this_severity(self) -> str:
        """Why this finding landed on this severity, with no arithmetic in it.

        Four clauses, one per dimension, in the order a person would ask them:
        what can it break, how much money, are we sure, how far does it spread.
        """
        parts = [
            f"Rated {self.severity}: {SEVERITY_PLAIN.get(self.severity, '')}.",
            IMPACT_PLAIN.get(self.business_impact, ""),
            self.exposure_plain_english(),
            CONFIDENCE_PLAIN.get(self.confidence, ""),
            BLAST_PLAIN.get(self.blast_radius, "").rstrip(".")
            + f": {self.records_affected:,} record"
            + ("" if self.records_affected == 1 else "s")
            + (f" out of {self.records_checked:,} checked" if self.records_checked else "")
            + ".",
        ]
        # v62.56 (Emily, 30 Sep: "no jargon"). This sentence is shown on the
        # results screen outside "Show how Gohvio scored this", so it says what
        # the cap, the spread and the minimum MEAN, not how they are computed.
        # The arithmetic stays in the four-factor panel inside that section.
        if self.confidence_note:
            if "heuristic" in self.confidence_note:
                parts.append("Gohvio is less sure here, because unusual is not "
                             "the same as wrong.")
            elif "not confirmed" in self.confidence_note:
                parts.append("Gohvio is less sure here, because this is one of "
                             "its starter rules and you have not confirmed it.")
            else:
                parts.append("Gohvio is less sure about this one.")
        if self.spread_reasons:
            parts.append("It reaches further because it "
                         + ", ".join(self.spread_reasons) + ".")
        if self.floored:
            plain = [r.replace(" exposure > ", " problem over ").replace(" > ", " over ")
                     for r in self.floor_reasons]
            parts.append(f"It is rated at least {self.severity} because of this: "
                         f"{'; '.join(plain)}.")
        return " ".join(p.strip() for p in parts if p and p.strip())

    def dimension_breakdown(self) -> List[Dict[str, Any]]:
        """The four dimensions, each with its own sentence. For the audit panel."""
        return [
            {
                "key": "business_impact",
                "label": "What it can break",
                "score": self.business_impact,
                "band": self.impact_label,
                "plain": IMPACT_PLAIN.get(self.business_impact, ""),
            },
            {
                "key": "financial_exposure",
                "label": "How much money",
                "score": self.exposure_band,
                "band": (self.exposure_label if self.exposure_quantified
                         else "not quantified"),
                "plain": self.exposure_plain_english(),
            },
            {
                "key": "confidence",
                "label": "How sure we are",
                "score": self.confidence,
                "band": self.confidence_label,
                "plain": CONFIDENCE_PLAIN.get(self.confidence, ""),
            },
            {
                "key": "blast_radius",
                "label": "How far it spreads",
                "score": self.blast_radius,
                "band": self.blast_label,
                "plain": BLAST_PLAIN.get(self.blast_radius, ""),
            },
        ]

    def headline(self) -> str:
        """The required output shape: severity, dollars, plain English, score.

        The score comes last on purpose. It is the least interesting line to
        the person reading it - they want to know how much money.
        """
        # v42.01 - the unquantified line is no longer a single fixed sentence.
        # "no amount field in this dataset" is false when the field is there and
        # empty, and a wrong explanation of a missing number is worse than the
        # missing number. exposure_note carries the right one; fall back only
        # when nothing set it.
        money = (format_money(self.exposure_dollars) + " " + self.exposure_kind_phrase()
                 if self.exposure_quantified
                 else (self.exposure_note or UNQUANTIFIED_PHRASE))
        lines = [
            f"{self.emoji} {self.severity}",
            money,
            self.plain_english(),
            f"Risk Score: {self.risk_score}",
        ]
        if self.floored:
            lines[-1] += f" (floored to {self.severity}: {'; '.join(self.floor_reasons)})"
        return "\n".join(lines)

    def exposure_kind_phrase(self) -> str:
        return {
            "pipeline": "pipeline exposure",
            "forecast": "forecast exposure",
            "bookings": "bookings exposure",
        }.get(self.exposure_kind, "exposure")

    def plain_english(self) -> str:
        """The third line of the headline. It has to be English.

        v42.01. On a customer guardrail this used to print `failure_mode`, which
        is `rule.describe()` - the rule's own logic, brackets and all:

            10 records: (lifecycle_stage equals opportunity AND pipeline_amount
            is_null) OR (pipeline_amount equals 0 AND lifecycle_stage equals
            opportunity)

        That is the definition of the rule, not a finding. The customer wrote
        the rule; they do not need it read back to them, and the one thing the
        required output shape asks of this line is plain English. So a guardrail
        finding is named by the rule's NAME, which the customer chose and which
        is already written in their own words. The logic is still carried on the
        finding as `failure_mode` and still surfaced next to the rule, so
        nothing is hidden - it is just no longer the headline.
        """
        n = self.records_affected
        noun = "record" if n == 1 else "records"
        if self.origin == "guardrail" and self.name:
            verb = "breaks" if n == 1 else "break"
            # The noun has to agree with whichever number it follows, so the
            # denominator gets its own. "1 of the 200 record checked" is the
            # kind of thing that makes a customer trust the rest of the page
            # slightly less, for no reason.
            checked_noun = "record" if self.records_checked == 1 else "records"
            where = (f"{n:,} of the {self.records_checked:,} {checked_noun} checked"
                     if self.records_checked else f"{n:,} {noun}")
            return f'{where} {verb} your guardrail "{self.name}".'
        if self.failure_mode:
            return f"{n:,} {noun}: {self.failure_mode}"
        return f"{n:,} {noun} fail {self.rule_id}: {self.name}"


def format_money(dollars: float) -> str:
    """$1,412,345 -> '$1,412,345'. The exact figure, never rounded to K, M or B.

    Emily, 29 Oct 2026: "lets use the accurate number. don't round them
    please". Whole dollars carry no cents; an amount with cents shows them
    ("$2,500.50"). Every money figure in the product goes through here
    (list_diagnostics.money and main._fmt_money call it), so one amount always
    reads one way.
    """
    from decimal import Decimal, ROUND_HALF_UP
    from math import isfinite
    try:
        d = float(dollars or 0)
    except (TypeError, ValueError):
        return "\u2014"
    if not isfinite(d):
        return "\u2014"
    # str(), not the binary float, so 2500.5 is 2500.50 and never 2500.49.
    cents = Decimal(str(abs(d))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if d < 0 and cents else ""
    if cents == cents.to_integral_value():
        return f"{sign}${int(cents):,}"
    return f"{sign}${cents:,.2f}"


# ─── The scorer ──────────────────────────────────────────────────────────────

# v61.56 - the most row numbers any one finding or scan issue lists. A payload
# ceiling, not a measurement: the screen and the CSV export say "N of M listed"
# when a list is cut here, so a cut list is never presented as the whole list.
ROW_LIST_CAP = 5000  # constant-by-design: payload size ceiling, not a count of anything


def sheet_offset_for(frame) -> Optional[int]:
    """The number to add to a pandas index label to get a spreadsheet row number.

    `sheet_row_offset` is stamped onto DataFrame.attrs by _promote_header_row()
    in connectors/file_connectors.py at the moment it knows where the header
    was. Returns None when the frame cannot vouch for it - most often because
    the evaluator built a working frame with pd.concat(..., ignore_index=True),
    which resets the index and drops attrs, so the labels no longer point at any
    row of any sheet.

    None is the honest answer there. A row number that is confidently wrong is
    worse than no row number, because the customer opens the file, looks at the
    row we named, sees nothing wrong with it, and stops believing the rest of
    the page.
    """
    try:
        attrs = getattr(frame, "attrs", None)
        if not attrs or "sheet_row_offset" not in attrs:
            return None
        off = int(attrs["sheet_row_offset"])
    except (TypeError, ValueError, AttributeError):
        return None
    return off if off > 0 else None


def _to_sheet_rows(rows: Optional[Sequence], offset: Optional[int]) -> List[int]:
    """Translate index labels to spreadsheet row numbers. Empty when unknown."""
    if offset is None or not rows:
        return []
    out: List[int] = []
    for r in rows:
        if isinstance(r, tuple):
            r = r[0]
        try:
            out.append(int(r) + offset)
        except (TypeError, ValueError):
            # A non-integer label means this frame is not a straight read of a
            # sheet. Publishing a partial list would imply the missing rows are
            # clean, so the whole translation is abandoned.
            return []
    return sorted(out)


def score_finding(*,
                  rule_id: str,
                  name: str,
                  business_impact: int,
                  base_confidence: int,
                  records_affected: int,
                  records_checked: int = 0,
                  exposure: Optional[ExposureResult] = None,
                  blast: Optional[BlastResult] = None,
                  exposure_kind: Optional[str] = None,
                  floor_class: Optional[str] = None,
                  deterministic: bool = False,
                  customer_confirmed: bool = False,
                  heuristic: bool = False,
                  affects_exec_reporting: bool = False,
                  affected_rows: Optional[Sequence] = None,
                  record_ids: Optional[Sequence[str]] = None,
                  sheet_offset: Optional[int] = None,
                  failure_mode: str = "",
                  suggested_fix: str = "",
                  object_type: str = "",
                  department: str = "",
                  dimension: str = "logic",
                  origin: str = "catalog",
                  note: str = "") -> Finding:
    """Score one finding end to end. This is the only way Gohvio makes a score.

    `business_impact` and `base_confidence` come from the catalog rule and are
    mandatory. A rule that declares neither cannot be scored - the caller must
    mark it INCONCLUSIVE rather than let a default sneak in.
    """
    impact = max(1, min(5, int(business_impact)))
    confidence, conf_note = resolve_confidence(
        base_confidence, deterministic=deterministic,
        customer_confirmed=customer_confirmed, heuristic=heuristic,
    )

    exp = exposure or ExposureResult(
        dollars=0.0, band=1, quantified=False, source="none",
        note=UNQUANTIFIED_PHRASE,
    )
    bl = blast or compute_blast_radius(records_affected)

    kind = exposure_kind or IMPACT_TO_EXPOSURE_KIND.get(impact, "none")

    raw = impact * exp.band * confidence * bl.band
    arithmetic = tier_for_score(raw)

    severity = arithmetic
    reasons: List[str] = []

    if floor_class:
        for fc in ([floor_class] if isinstance(floor_class, str) else list(floor_class)):
            if fc not in FLOOR_CLASS_MINIMUMS:
                continue
            minimum, reason = FLOOR_CLASS_MINIMUMS[fc]
            if SEVERITY_RANK[minimum] > SEVERITY_RANK[severity]:
                severity = minimum
                reasons.append(reason)

    for minimum, reason in _dollar_floors(kind, exp.dollars, exp.quantified):
        if SEVERITY_RANK[minimum] > SEVERITY_RANK[severity]:
            severity = minimum
            reasons.append(reason)

    if affects_exec_reporting and bl.band >= 5:
        minimum, reason = FLOOR_CLASS_MINIMUMS["exec_reporting"]
        if SEVERITY_RANK[minimum] > SEVERITY_RANK[severity]:
            severity = minimum
            reasons.append(reason)

    _rows = list(affected_rows or [])[:ROW_LIST_CAP]
    _sheet = _to_sheet_rows(_rows, sheet_offset)

    return Finding(
        rule_id=rule_id,
        name=name,
        business_impact=impact,
        impact_label=IMPACT_LABELS[impact],
        exposure_band=exp.band,
        exposure_label=EXPOSURE_LABELS[exp.band],
        confidence=confidence,
        confidence_label=CONFIDENCE_LABELS[confidence],
        blast_radius=bl.band,
        blast_label=bl.label,
        risk_score=int(raw),
        arithmetic_severity=arithmetic,
        severity=severity,
        floored=bool(reasons),
        floor_reasons=reasons,
        exposure_dollars=round(float(exp.dollars), 2),
        exposure_quantified=exp.quantified,
        exposure_source=exp.source,
        exposure_field=exp.source_field,
        exposure_kind=kind,
        records_affected=int(records_affected),
        records_checked=int(records_checked),
        affected_rows=_rows,
        record_ids=[str(r) for r in (record_ids or [])][:ROW_LIST_CAP],
        sheet_rows=_sheet,
        sheet_rows_known=bool(_sheet),
        spread_reasons=bl.spread_reasons,
        confidence_note=conf_note,
        exposure_note=exp.note,
        exposure_reason=getattr(exp, "reason", ""),
        exposure_candidates=list(getattr(exp, "candidate_fields", []) or []),
        exposure_plain=exp.plain_english() if hasattr(exp, "plain_english") else "",
        failure_mode=failure_mode,
        suggested_fix=suggested_fix,
        object_type=object_type,
        department=department,
        dimension=dimension,
        origin=("guardrail" if str(origin).strip().lower() == "guardrail"
                else "catalog"),
        note=note,
        money=getattr(exp, "by_currency", None),
    )


# ─── A finding's true size (v102.45) ─────────────────────────────────────────
#
# A finding's id list stops at ROW_LIST_CAP, but records_affected and
# exposure_dollars are measured on every failing row. Four counters read the
# list as if it were the whole finding, so a rule failing on 12,000 rows counted
# as 5,000 - the fourth time the cap turned a total into a sample. Every counter
# now asks this one helper instead of measuring the list itself.
#
# The rule: a raw list length >= ROW_LIST_CAP means the list was cut, and only
# then are rows missing from it. Duplicate or blank ids under the cap collapse
# when a caller de-duplicates, but they are never unlisted rows and never make a
# figure "up to".

@dataclass(frozen=True)
class FindingExtent:
    listed: List[str]          # the ids the finding carries, as strings, raw
    cut: bool                  # the list stopped at ROW_LIST_CAP
    records: int               # true failing-row count (listed + unlisted)
    unlisted_records: int      # failing rows the list could not carry
    # Money on those unlisted rows: exposure_dollars minus the listed rows'
    # amounts. 0.0 when nothing is unlisted; None when it cannot be priced from
    # this file (no row amounts, or the money was rolled up from linked records).
    unlisted_dollars: Optional[float]
    # The same money, signed: unlisted rows can net negative (credits). Floored
    # unlisted_dollars is what rollup() has added since v101.32; a caller
    # adding to a SIGNED listed sum uses this so the result can never exceed
    # the finding's own exposure_dollars.
    unlisted_net: Optional[float] = 0.0


def _ffield(f: Any, name: str, default: Any = None) -> Any:
    """Read a field from a Finding or from its to_dict() form."""
    if isinstance(f, dict):
        return f.get(name, default)
    return getattr(f, name, default)


def finding_extent(f: Any,
                   row_amount: Optional[Dict[Any, float]] = None) -> FindingExtent:
    """A finding's true row count and unlisted money, listed plus unlisted.

    `f` is a Finding or a finding dict. `row_amount` maps a frame's index label
    to the signed amount on that row (as rollup() builds it); without it the
    unlisted money is None whenever rows are unlisted.
    """
    ids = list(_ffield(f, "record_ids") or _ffield(f, "affected_rows") or [])
    listed = [str(r) for r in ids]
    try:
        n_aff = max(0, int(_ffield(f, "records_affected") or 0))
    except (TypeError, ValueError):
        n_aff = 0
    cut = len(ids) >= ROW_LIST_CAP
    unlisted = max(0, n_aff - len(ids)) if cut else 0
    # Never below records_affected (Prof Xavier): a list shorter than its count
    # under the cap is still that many failing rows, as rollup() floors it.
    records = max(n_aff, len(ids) + unlisted)

    unlisted_dollars: Optional[float] = 0.0
    unlisted_net: Optional[float] = 0.0
    if unlisted:
        rows = list(_ffield(f, "affected_rows") or [])
        priceable = (bool(row_amount) and bool(_ffield(f, "exposure_quantified"))
                     and _ffield(f, "exposure_source") == "direct"
                     and len(rows) == len(ids))
        if priceable:
            listed_money = sum(row_amount.get(r, 0.0) for r in rows)
            unlisted_net = float(_ffield(f, "exposure_dollars") or 0.0) - listed_money
            unlisted_dollars = max(0.0, unlisted_net)
        else:
            unlisted_dollars = unlisted_net = None
    return FindingExtent(listed=listed, cut=cut, records=records,
                         unlisted_records=unlisted,
                         unlisted_dollars=unlisted_dollars,
                         unlisted_net=unlisted_net)


def row_amounts(frame, money_col: Optional[str] = None) -> Dict[Any, float]:
    """{index label: signed amount} for a frame's money column ({} if none)."""
    if frame is None:
        return {}
    try:
        col = money_col or (find_money_columns(frame) or [None])[0]
        if col is None:
            return {}
        return {idx: _to_number(v) for idx, v in frame[col].items()}
    except Exception:
        return {}


# ─── Dataset rollup ──────────────────────────────────────────────────────────

@dataclass
class RiskAssessment:
    """What a whole scan produces. There is no single dataset-level score."""
    headline_severity: Optional[str]
    headline_score: Optional[int]
    headline_finding_id: Optional[str]
    total_exposure_dollars: float
    total_exposure_display: str
    exposure_quantified: bool
    findings: List[Finding]
    suppressed_findings: List[Finding]
    counts_by_severity: Dict[str, int]
    records_at_risk: int
    rules_evaluated: int
    rules_not_applicable: int
    rules_inconclusive: int
    catalog_version: str = ""
    evaluated_at: str = ""
    framework_version: str = FRAMEWORK_VERSION

    # ── v40.0 provenance for the headline dollars ────────────────────────────
    # The dashboard lists findings with their individual dollar figures, and
    # those figures add to more than the headline whenever a record is caught by
    # more than one rule. Without these fields the reader is left to assume
    # Gohvio cannot add up. With them the page can show its working.
    gross_exposure_dollars: float = 0.0   # findings summed, before de-duplication
    overlap_records: int = 0              # records counted by more than one rule
    exposure_field: Optional[str] = None  # the column the money was read from
    exposure_ceiling: Optional[float] = None   # total money present in the file
    exposure_clamped: bool = False        # the ceiling had to fire
    records_ceiling: Optional[int] = None      # rows in the file
    records_clamped: bool = False
    # v101.32 - True when a finding's id list was cut at ROW_LIST_CAP and other
    # rules also count records: records_at_risk is then an upper bound ("up to
    # N"). Duplicate or blank ids under the cap never set it.
    records_at_risk_approximate: bool = False
    # v102.45 - True when overlap_records is a floor: a priced finding ran past
    # ROW_LIST_CAP beside another priced finding, so overlap among its unlisted
    # rows cannot be seen. Shown as "at least N records".
    overlap_records_approximate: bool = False
    # v40.1 - which rule is doing the talking, and why it and not another one.
    headline_origin: str = ""   # "guardrail" | "catalog" | "catalog_escalated"
    headline_reason: str = ""
    headline_rule_link: str = ""  # v62.56 - the customer's rule the button opens

    exposure_dedup_method: str = "none"   # "actual" | "even_spread" | "none"
    exposure_rows_priced: int = 0         # rows carrying a readable amount
    exposure_rows_total: int = 0          # rows in the file

    def to_dict(self) -> Dict[str, Any]:
        d = asdict(self)
        d["drivers"] = self.drivers()
        d["spotlight"] = self.spotlight()
        d["exposure_meaning"] = self.exposure_meaning()
        d["exposure_composition"] = self.exposure_composition()
        d["findings"] = [f.to_dict() for f in self.findings]
        d["suppressed_findings"] = [f.to_dict() for f in self.suppressed_findings]
        d["headline"] = self.headline()
        d["summary_line"] = self.summary_line()
        d["why_this_severity"] = self.why_this_severity()
        d["exposure_reason"] = self.exposure_reason()
        d["exposure_candidates"] = self.exposure_candidates()
        d["dedup_note"] = self.dedup_note()
        return d

    def drivers(self) -> List[Dict[str, Any]]:
        """The findings grouped into the four things that go wrong with data.

        The Issue Log answers "what exactly is broken". This answers the
        question a revenue leader asks first, which is "what KIND of problem am
        I looking at, and which kind is costing me the most". Four buckets is a
        number a person can hold in their head; twenty-two rule ids is not.

        Dollars are de-duplicated WITHIN a bucket but not across buckets, for
        the same reason the Issue Log is not de-duplicated: a reader comparing
        two rows wants each row to be the true cost of that row's problem. The
        buckets therefore add to more than the headline, and dedup_note()
        exists to say so out loud rather than hoping nobody adds them up.

        A bucket with no money is reported as unquantified, never as $0. Those
        are different statements and the framework is explicit that conflating
        them makes an unmeasured problem look like a solved one.
        """
        labels = {
            "uniqueness":   ("Duplicate records",
                             "The same thing recorded more than once"),
            "logic":        ("Broken business rules",
                             "Records that contradict how your process works"),
            "completeness": ("Missing information",
                             "Fields your team needs that are empty"),
            "consistency":  ("Inconsistent values",
                             "The same fact written more than one way"),
        }
        # v40.1 - when the customer has written their own guardrails, each of
        # their rules is its own driver row instead of being folded into a
        # dimension bucket.
        #
        # Emily wrote a rule for leads marked MQL below the qualifying score,
        # worth $858K, and then could not find that $858K anywhere on the page.
        # It had not been lost: every guardrail rule she writes lands in the
        # `logic` dimension, so twenty distinct business problems collapsed into
        # a single bar labelled "Broken business rules". Grouping a customer's
        # own rules by our four dimensions throws away the only labelling that
        # matters to them, which is the name they gave the problem.
        #
        # Gohvio's catalog findings still group into the four dimensions,
        # because "GR-108" means nothing to a reader and "duplicate records"
        # does. The rule is: their words stay whole, ours get summarised.
        has_guardrails = any(f.origin == "guardrail" for f in self.findings)
        buckets: Dict[str, Dict[str, Any]] = {}
        for f in self.findings:
            if has_guardrails and f.origin == "guardrail":
                key = f"rule:{f.rule_id}"
                label, blurb = f.name, (f.failure_mode or "")
                dim = f.dimension or "logic"
            else:
                dim = (f.dimension or "logic").strip().lower()
                key = dim
                label, blurb = labels.get(dim, (dim.title(), ""))
            b = buckets.setdefault(key, {
                "dimension": dim, "label": label, "description": blurb,
                "origin": f.origin if has_guardrails else "catalog",
                "checks": 0, "dollars": 0.0, "quantified": False,
                "worst_severity": None, "worst_score": 0,
                "rule_ids": [], "_rows": set(),
                "_unlisted": 0, "_unidentified": 0, "_largest": 0, "_contrib": 0,
            })
            b["checks"] += 1
            b["rule_ids"].append(f.rule_id)
            # v102.45 - counted like records_at_risk, through finding_extent():
            # listed ids de-duplicated, plus rows a cut list could not carry,
            # plus findings with no row identity, never below the bucket's
            # largest finding. Until now a bucket holding a rule that failed on
            # 12,000 rows said 5,000.
            ext = finding_extent(f)
            b["_largest"] = max(b["_largest"], ext.records)
            if ext.listed:
                b["_contrib"] += 1
                b["_rows"].update(ext.listed)
                b["_unlisted"] += ext.unlisted_records
            elif ext.records:
                b["_contrib"] += 1
                b["_unidentified"] += ext.records
            if f.exposure_quantified and f.exposure_dollars > 0:
                b["quantified"] = True
                b["dollars"] += f.exposure_dollars
            if f.risk_score >= b["worst_score"]:
                b["worst_score"] = f.risk_score
                b["worst_severity"] = f.severity

        out = []
        for b in buckets.values():
            unlisted = b.pop("_unlisted")
            records = max(len(b.pop("_rows")) + unlisted + b.pop("_unidentified"),
                          b.pop("_largest"))
            if self.records_ceiling is not None:
                records = min(records, int(self.records_ceiling))
            b["records"] = records
            # An upper bound ("up to N") when a cut list sits beside another
            # finding in the same bucket, exactly as records_at_risk.
            contrib = b.pop("_contrib")
            b["records_approximate"] = unlisted > 0 and contrib > 1
            b["dollars"] = round(b["dollars"], 2)
            b["display"] = format_money(b["dollars"]) if b["quantified"] else "not priced"
            out.append(b)
        # Quantified buckets first and biggest first, then unquantified ones by
        # how many records they touch. An unpriced bucket is not a cheap bucket,
        # so it never outranks a priced one on a dollar comparison it cannot win.
        # The customer's own rules sit above Gohvio's, then quantified before
        # unquantified, then biggest first. An unpriced bucket is not a cheap
        # bucket, so it never outranks a priced one on a dollar comparison it
        # cannot win.
        out.sort(key=lambda b: (b.get("origin") == "guardrail", b["quantified"],
                                b["dollars"], b["records"]),
                 reverse=True)
        return out

    def spotlight(self) -> Optional[Dict[str, Any]]:
        """The single rule carrying the most money. Emily's option 3.

        The headline answers "what is the worst thing in this file". This
        answers a different question - "where is the money" - and on most files
        the two have different answers, because severity is impact, confidence
        and reach as well as dollars. A rule can be the most expensive thing
        here and still sit fourth in a table because Gohvio is less certain
        about it.

        Whichever finding it is gets pulled out of the driver table into its own
        box, because a number that is 45% of everything at risk should not have
        to be found by reading a table. The box says explicitly whether this is
        also the headline, so the reader is never left wondering why one number
        appears twice or why two different rules are shouting at them.

        Only priced findings can win it. An unquantified finding is not a cheap
        finding, but it cannot win a comparison that is measured in dollars.
        """
        priced = [f for f in self.findings
                  if f.exposure_quantified and f.exposure_dollars > 0]
        if not priced:
            return None
        top = max(priced, key=lambda f: (f.exposure_dollars, f.risk_score))

        total = self.total_exposure_dollars if self.total_exposure_dollars > 0 else 0.0
        share = min(1.0, top.exposure_dollars / total) if total > 0 else 0.0
        is_headline = (top.rule_id == self.headline_finding_id)

        if is_headline:
            why = ("This is both the most expensive single check on the file and "
                   "the one leading the page.")
        else:
            lead = next((f for f in self.findings
                         if f.rule_id == self.headline_finding_id), None)
            lead_name = lead.name if lead else "the finding above"
            why = (f"This is not what leads the page ({lead_name} scores higher "
                   f"on risk), but no other single check on this file carries "
                   f"more money.")

        return {
            "rule_id": top.rule_id,
            "name": top.name,
            "origin": top.origin,
            "severity": top.severity,
            "risk_score": top.risk_score,
            "dollars": round(top.exposure_dollars, 2),
            "display": format_money(top.exposure_dollars),
            "records": top.records_affected,
            "records_checked": top.records_checked,
            "share": round(share, 4),
            "share_display": f"{round(share * 100)}%",
            "is_headline": is_headline,
            "logic": top.failure_mode or "",
            "plain": top.plain_english(),
            "suggested_fix": top.suggested_fix or "",
            "sheet_rows": top.sheet_rows[:30],
            "why": why,
            "headline_display": self.total_exposure_display,
            # v47.0 - the spotlight is the loudest number on the page, so it is
            # the one that most needs to say when its money is two records.
            "concentration": top.exposure_concentration,
        }

    def exposure_meaning(self) -> str:
        """What the headline figure MEANS, in one sentence, before any arithmetic.

        Emily asked "explain why 1.9m pipe at risk" and wanted one sentence.
        There are two honest answers and they are not interchangeable. This is
        the first: what the money IS and what it breaks. exposure_composition()
        below is the second: how the figure was arrived at. Shown stacked, this
        one on top, because a reader who wants to know what a number means is
        not asking to be shown a subtraction.
        """
        if not self.exposure_quantified:
            return ""
        priced = [f for f in self.findings
                  if f.exposure_quantified and f.exposure_dollars > 0]
        if not priced:
            return ""

        mine = any(f.origin == "guardrail" for f in priced)
        ours = any(f.origin != "guardrail" for f in priced)
        if mine and not ours:
            whose = "the rules you wrote"
        elif ours and not mine:
            whose = "Gohvio's checks"
        else:
            whose = "the rules you wrote and Gohvio's own checks"

        kinds = {f.exposure_kind for f in priced}
        reports: List[str] = []
        if "bookings" in kinds:
            reports.append("any booked-revenue number")
        if "forecast" in kinds:
            reports.append("your forecast")
        if "pipeline" in kinds:
            reports.append("your pipeline number")
        if not reports:
            reports.append("anything you report off this file")
        if len(reports) == 1:
            listed, verb = reports[0], "is"
        elif len(reports) == 2:
            listed, verb = f"{reports[0]} and {reports[1]}", "are"
        else:
            listed = ", ".join(reports[:-1]) + f" and {reports[-1]}"
            verb = "are"

        lead = self.total_exposure_display
        lead = lead[:1].upper() + lead[1:]   # "Up to $1.3M is sitting on"
        return (f"{lead} is sitting on "
                f"{'up to ' if self.records_at_risk_approximate else ''}"
                f"{self.records_at_risk:,} record"
                f"{'' if self.records_at_risk == 1 else 's'} that fail {whose}, "
                f"so {listed} {verb} being built on records that should not be "
                f"in the count.")

    def exposure_composition(self) -> str:
        """Where the headline dollar figure came from, as one sentence.

        Emily asked "can you give a sentence to where the discrepancies came
        from". The honest answer is arithmetic: the rules add to one number, the
        overlap between them is subtracted, and the difference is the headline.
        Showing the subtraction is what makes the smaller number believable.
        Stating only the result invites the reader to add the column up, get a
        bigger figure, and conclude we cannot count.
        """
        if not self.exposure_quantified:
            return ""
        priced = [f for f in self.findings
                  if f.exposure_quantified and f.exposure_dollars > 0]
        if not priced:
            return ""
        top = sorted(priced, key=lambda f: f.exposure_dollars, reverse=True)[:3]
        named = ", ".join(f"{f.name} ({format_money(f.exposure_dollars)})"
                          for f in top)
        rest = len(priced) - len(top)
        if rest > 0:
            named += f", and {rest} other check{'' if rest == 1 else 's'}"
        gap = self.gross_exposure_dollars - self.total_exposure_dollars
        line = (f"The {len(priced)} priced check"
                f"{'' if len(priced) == 1 else 's'} are led by {named}.")
        if gap > 0.01 and self.overlap_records > 0:
            atleast = "at least " if self.overlap_records_approximate else ""
            line += (f" Together they name {format_money(self.gross_exposure_dollars)}, "
                     f"but {atleast}{self.overlap_records:,} record"
                     f"{'' if self.overlap_records == 1 else 's'} "
                     f"appear{'s' if self.overlap_records == 1 else ''} in more "
                     f"than one of them. Counting each record once removes "
                     f"{atleast}{format_money(gap)}, which leaves "
                     f"{self.total_exposure_display}.")
        return line

    def dedup_note(self) -> str:
        """Why the findings list adds to more than the headline.

        Shown under the risk drivers. It exists because a reader who adds the
        column up and gets a different number will trust the smaller number
        less, not more, unless someone explains the gap.
        """
        if not self.exposure_quantified or self.overlap_records <= 0:
            return ""
        if self.gross_exposure_dollars <= self.total_exposure_dollars + 0.01:
            return ""
        atleast = "at least " if self.overlap_records_approximate else ""
        note = (f"Listed separately the findings total "
                f"{format_money(self.gross_exposure_dollars)}, but {atleast}{self.overlap_records:,} "
                f"record{'' if self.overlap_records == 1 else 's'} "
                f"{'is' if self.overlap_records == 1 else 'are'} caught by more than one "
                f"check. Gohvio counts each record once, so the headline is "
                f"{self.total_exposure_display}.")
        if self.exposure_ceiling:
            note += (f" This file holds {format_money(self.exposure_ceiling)} in total"
                     + (f" in {self.exposure_field}" if self.exposure_field else "")
                     + ", and nothing here can exceed that.")
        return note

    # ── v39.01 plain-English layer ────────────────────────────────────────────

    def exposure_reason(self) -> str:
        """Why the total is unquantified, when it is. Empty when it is not."""
        if self.exposure_quantified or not self.findings:
            return ""
        reasons = {f.exposure_reason for f in self.findings if f.exposure_reason}
        # Ordered by how useful the explanation is to the reader. An
        # unrecognised column is a question they can answer in one click.
        # v42.01: "no amount field in this dataset" must not be the fallback
        # when a field is present, so no_money_on_affected_rows outranks it.
        # v113.54 - a mixed-currency list outranks all: no finding on it is priced.
        for candidate in ("mixed_currency", "unrecognised_column", "no_money_on_affected_rows"):
            if candidate in reasons:
                return candidate
        return "no_money_column"

    def exposure_candidates(self) -> List[str]:
        """Columns that look like money but that Gohvio did not recognise."""
        out: List[str] = []
        for f in self.findings:
            for c in f.exposure_candidates:
                if c not in out:
                    out.append(c)
        return out[:5]

    def summary_line(self) -> str:
        """The two sentences that sit at the very top of the dashboard.

        Money, then the single worst thing, then where to start. This is the
        only text on the page written for someone who will read one thing and
        then close the tab.
        """
        if not self.findings:
            return ("Nothing scoreable came back from this file. Tell Lumi in chat what "
                    "you want checked, or save a guardrail so it runs every time.")
        top = self.findings[0]
        kind = {"pipeline": "pipeline", "forecast": "forecast",
                "bookings": "booked revenue"}.get(top.exposure_kind, "value")

        upto = "up to " if self.records_at_risk_approximate else ""
        if self.exposure_quantified:
            lead = self.total_exposure_display
            lead = lead[:1].upper() + lead[1:]
            money = (f"{lead} of {kind} sits behind records with "
                     f"data problems.")
        elif self.exposure_reason() == "mixed_currency":
            money = (f"Gohvio found problems across {upto}{self.records_at_risk:,} records. "
                     f"This list's amounts are in more than one currency, so Gohvio doesn't "
                     f"add them into one dollar figure until they're converted to USD.")
        elif self.exposure_reason() == "unrecognised_column":
            names = ", ".join(self.exposure_candidates()[:2])
            money = (f"Gohvio found problems across {upto}{self.records_at_risk:,} records but "
                     f"cannot price them yet. Confirm whether {names} holds deal amounts "
                     f"and every figure below fills in.")
        elif self.exposure_reason() == "no_money_on_affected_rows":
            money = (f"Gohvio found problems across {upto}{self.records_at_risk:,} records. "
                     f"The records involved have no amount recorded, which is usually "
                     f"the point of the finding, so there is no dollar figure to put "
                     f"on them yet.")
        else:
            money = (f"Gohvio found problems across {upto}{self.records_at_risk:,} records. "
                     f"This file carries no amount column, so there is no dollar figure "
                     f"to put on them.")

        # v42.0 - the "biggest single issue" sentence used to live here. It is
        # gone because the spotlight box directly below now says the same thing
        # with more room and its own colour, and saying it twice made the top of
        # the page read like a stutter. This box is the money; the box under it
        # is the worst finding. One idea each.
        # v61.49 - the trailing "Start with the issue highlighted below: <fix>"
        # clause is GONE, and the comment above is the reason. This line becomes
        # the page <h1> and the Dashboard card. For a customer's own guardrail
        # `suggested_fix` was always "" until v61.47 gave them a box to write one,
        # so the clause was dormant; the moment it filled in, the customer's own
        # sentence became Gohvio's 32px headline and then repeated ~12px below it
        # in DoThisFirst, which is the box that exists to say what to do. Hulk
        # reproduced it through this function. Two things wrong at once: the
        # stutter this comment already warns about, and a verdict headline partly
        # written by the customer and read in Gohvio's voice by everyone else in
        # the workspace. This box is the money. One idea each.
        return money.strip()

    def why_this_severity(self) -> str:
        """Plain English for the headline severity - it is the worst finding's."""
        if not self.findings:
            return ""
        top = self.findings[0]
        return (f"This scan is rated {self.headline_severity} because that is the worst "
                f"single thing in the file, never an average. Averaging would bury one "
                f"expensive problem under a pile of small ones. "
                f"{top.why_this_severity()}")

    def headline(self) -> str:
        if not self.findings:
            return "No findings."
        top = self.findings[0]
        money = (f"{self.total_exposure_display} total exposure"
                 if self.exposure_quantified
                 else (NO_MONEY_ON_ROWS_PHRASE
                       if self.exposure_reason() == "no_money_on_affected_rows"
                       else MIXED_CURRENCY_PHRASE
                       if self.exposure_reason() == "mixed_currency"
                       else UNQUANTIFIED_PHRASE))
        return (f"{SEVERITY_EMOJI.get(self.headline_severity or LOW, '')} "
                f"{self.headline_severity}\n{money}\n{top.plain_english()}\n"
                f"Risk Score: {self.headline_score}")


def concentration_of(amounts: List[float]) -> Optional[Dict[str, Any]]:
    """How much of a finding's money sits in how few of its records.

    v47.0. Emily, on a finding reading "$11M at risk": four records, of which
    two were $6.75M and $4.2M. The other two were $12,000 and nothing. Median
    deal in that file: $24,500. The total was correct and the impression it
    gave was false, because a big number implies a broad problem and a reader
    acts on breadth that is not there.

    So every priced finding now carries the shape of its money, not only the
    sum. `k` is the fewest records needed to reach 80% of the total. A finding
    is called concentrated when `k` is at most two, or at most a fifth of the
    records - either way, most of the money is a handful of rows and the
    finding should say so out loud rather than leave it to be discovered.

    Deliberately NOT a suppression rule. Emily chose "show all, with evidence":
    a concentrated finding is still a finding, and two large deals sitting in
    it may be exactly what someone needs to look at. This only refuses to let
    the total speak for a pattern it does not have.

    Returns None when there is nothing meaningful to say - fewer than three
    priced records, or no money at all. Two records splitting a sum are not a
    concentration, they are just two records.
    """
    vals = sorted((float(a) for a in amounts if a and float(a) > 0), reverse=True)
    n = len(vals)
    total = sum(vals)
    if n < 3 or total <= 0:
        return None

    running, k = 0.0, 0
    for v in vals:
        running += v
        k += 1
        if running >= 0.8 * total:
            break

    top_share = vals[0] / total
    k_share = sum(vals[:k]) / total
    concentrated = k <= 2 or k <= max(2, n // 5)

    part, whole = format_money(sum(vals[:k])), format_money(total)
    return {
        "priced_records": n,
        "records_carrying_most": k,
        "share": round(k_share, 4),
        "share_display": f"{k_share * 100:.1f}%",
        "top_record_share": round(top_share, 4),
        "concentrated": concentrated,
        "plain": (
            # v62.56 - dollars, not a percent: this sentence is printed on the
            # results screen, where Part 2 allows records and dollars only.
            # `share_display` above stays as machine data; nothing renders it.
            # v62.56 (Emily, 30 Sep: "no jargon") - "priced records" became
            # "records with an amount".
            f"{k} of the {n} records with an amount {'holds' if k == 1 else 'hold'} {part} of "
            f"this {whole}, so the total describes a few large "
            f"records rather than a widespread pattern."
            if concentrated else
            f"The money is spread across the {n} records with an amount; no "
            f"single record dominates the total."
        ),
    }


def rollup(findings: Iterable[Finding],
           *,
           frame=None,
           suppress_confidence_1: bool = True,
           catalog_version: str = "",
           evaluated_at: str = "",
           rules_not_applicable: int = 0,
           rules_inconclusive: int = 0) -> RiskAssessment:
    """Aggregate findings into a scan result.

    Three things this deliberately does NOT do:
      - average severity (that buries a Severe finding under hygiene noise)
      - double-count a record's money because three rules caught it
      - headline a count of flags

    Pass `frame` whenever the caller has it. Without it this function can only
    approximate de-duplication and cannot enforce a ceiling, so it degrades to
    the v39.01 behaviour and says so in the assessment.
    """
    all_findings = [f for f in findings if f.status == "EVALUATED"]

    suppressed: List[Finding] = []
    kept: List[Finding] = []
    for f in all_findings:
        if suppress_confidence_1 and f.confidence <= 1:
            suppressed.append(f)   # available on request; Gohvio does not cry wolf
        else:
            kept.append(f)

    kept.sort(key=lambda f: (SEVERITY_RANK.get(f.severity, 0), f.risk_score,
                             f.exposure_quantified, f.exposure_dollars),
              reverse=True)

    # ── Money, de-duplicated by record ───────────────────────────────────────
    #
    # One opportunity caught by three rules contributes its amount once,
    # otherwise Gohvio claims $12M of exposure on a $4M pipeline.
    #
    # v40.0 changes how the "once" is valued. Until now each finding's dollars
    # were spread evenly across its records and the average was what a repeat
    # record contributed. That is an approximation, and it drifts in both
    # directions: a finding covering one $900K deal and forty $1K deals valued
    # every one of them at $22K. Where the frame is available the actual amount
    # on the record is used instead. The even spread survives only as the
    # fallback for callers that cannot pass a frame.
    money_col = None
    row_amount: Dict[Any, float] = {}
    if frame is not None:
        try:
            money_col = (find_money_columns(frame) or [None])[0]
            if money_col is not None:
                for idx, val in frame[money_col].items():
                    # v47.02 - signed, not abs(). This line and
                    # compute_exposure() both value the same rows and they were
                    # using different arithmetic: compute_exposure sums the
                    # money column with signed=True, this pass took the absolute
                    # value of every row. On Emily's file one flagged record
                    # carried -$12,000, so her fake-MQL finding declared $858K
                    # while the headline valued the same 82 rows at $882K, and
                    # the page showed a $936K headline over findings of $858K
                    # and $54K. Emily: "the number 936 doesnt even add up to the
                    # 858k and 54k." Two valuations of one set of rows can only
                    # disagree, and the finding's own number is the one the
                    # customer can click through and check, so this one moves.
                    row_amount[idx] = _to_number(val)
        except Exception:
            money_col, row_amount = None, {}

    # How much of the file actually carries a price. A reader who is told
    # "$905K at risk" deserves to know it was read from 68 of 200 rows and not
    # from all 200, because the other 132 are not proven safe, only unpriced.
    rows_total = len(frame) if frame is not None else 0
    rows_priced = sum(1 for v in row_amount.values() if v > 0)

    # v47.0 - the shape of each finding's money, before de-duplication touches
    # it. Done here because this is the only place holding both the findings and
    # the frame. Only for findings whose dollars were read from THIS file:
    # a "linked" exposure describes money living in another file, and this
    # frame's row amounts are not its amounts.
    for f in kept:
        if not (row_amount and f.exposure_quantified
                and f.exposure_source == "direct" and f.affected_rows):
            continue
        try:
            f.exposure_concentration = concentration_of(
                [row_amount.get(r, 0.0) for r in f.affected_rows])
        except Exception:
            f.exposure_concentration = None

    seen: set = set()
    money_unlisted = False  # v101.32: a capped finding's unlisted rows were priced
    overlap_unknown = 0     # v102.45: priced findings with rows past the cap
    quantified_with_ids = 0
    total = 0.0
    gross = 0.0            # what the findings add to before de-duplication
    any_quantified = False
    for f in kept:
        if not f.exposure_quantified:
            continue
        any_quantified = True
        gross += f.exposure_dollars
        # v40.0 - the fallback key used to be rule-scoped ("GR-108#14"), which
        # meant any finding without record_ids escaped cross-rule de-duplication
        # entirely and its money was counted again by the next rule. Row indices
        # are shared across rules on one frame, so they de-duplicate correctly.
        ids = f.record_ids or [f"row#{r}" for r in f.affected_rows]
        if not ids:
            total += f.exposure_dollars
            continue
        # Substitute the real per-row amount only when this finding's dollars
        # were read from THIS frame. A finding whose exposure was rolled up
        # from linked records is describing money that lives in another file,
        # so this frame's row amounts are not its exposure - swapping them in
        # would quietly replace a $5M linked figure with the $2K of contact
        # rows that pointed at it.
        actual = None
        if (row_amount and f.exposure_source == "direct"
                and len(f.affected_rows) == len(ids)):
            actual = [row_amount.get(r, 0.0) for r in f.affected_rows]
        per_record = f.exposure_dollars / len(ids)
        for i, rid in enumerate(ids):
            if rid in seen:
                continue
            seen.add(rid)
            total += actual[i] if actual is not None else per_record
        # v101.32 - a list cut at ROW_LIST_CAP priced only the first 5,000
        # rows, so a $1.2M finding on 12,000 rows added $500K. Add the money on
        # the rows the list could not carry. Like the records count below, it
        # may overlap other rules (an upper bound, clamped to the file total).
        # v102.45: measured by finding_extent(), the one helper every counter uses.
        ext = finding_extent(f, row_amount)
        if ext.unlisted_dollars:
            total += ext.unlisted_dollars
            money_unlisted = True
        if ext.unlisted_records:
            overlap_unknown += 1
        quantified_with_ids += 1

    # ── Records at risk ──────────────────────────────────────────────────────
    #
    # Identified records de-duplicate across rules. Findings carrying no row
    # identity (aggregate signals, e.g. LinkedIn posting cadence) cannot be
    # de-duplicated, so their count is added on top rather than dropped:
    # reporting 0 records next to "3 records affected" is worse than a small
    # possible overlap. v40.0 keeps that choice but no longer lets it run past
    # the end of the file - see the ceiling below.
    #
    # v101.32 - the 5,000 cap. A finding's id list stops at ROW_LIST_CAP (a
    # payload ceiling), but its records_affected is the true count. Counting
    # only the ids turned a rule failing on 12,000 rows into "5,000 records at
    # risk" - the third time the cap turned a total into a sample. Now the
    # rows a capped finding could not list are added on top of the union. We
    # cannot know whether those unlisted rows overlap other rules, so when
    # another finding also contributes the total is an upper bound (marked
    # records_at_risk_approximate, shown as "up to N"), still clamped to the
    # file's rows below. It is never below the largest finding's own count.
    at_risk_rows: set = set()
    unidentified_at_risk = 0
    unlisted_at_risk = 0
    contributing = 0
    largest_finding = 0
    for f in kept:
        n_aff = max(0, int(f.records_affected or 0))
        largest_finding = max(largest_finding, n_aff)
        # Only a list the cap cut short has unlisted rows; finding_extent()
        # compares the raw list, not the set, so duplicate or blank ids never
        # read as "up to".
        ext = finding_extent(f)
        if ext.listed:
            contributing += 1
            at_risk_rows.update(ext.listed)
            unlisted_at_risk += ext.unlisted_records
        else:
            if n_aff:
                contributing += 1
            unidentified_at_risk += n_aff
    records = max(len(at_risk_rows) + unidentified_at_risk + unlisted_at_risk,
                  largest_finding)
    records_approximate = unlisted_at_risk > 0 and contributing > 1

    # ── The ceiling ──────────────────────────────────────────────────────────
    #
    # Gohvio must never report more money at risk than the file contains, or
    # more records at risk than the file has rows. Emily caught a mockup
    # claiming $14.3M on a file holding $13.36M, and the reason nobody caught it
    # sooner is that nothing in the code made it impossible. Now something does.
    #
    # The money ceiling only applies when every quantified finding read its
    # dollars directly from this frame. A finding that rolled up from linked
    # records is describing money that lives in another file, and clamping it to
    # this file's total would be its own kind of lie.
    exposure_ceiling = None
    exposure_clamped = False
    records_ceiling = None
    records_clamped = False
    if frame is not None:
        try:
            records_ceiling = int(len(frame))
            if records > records_ceiling:
                records_clamped = True
                records = records_ceiling
            quantified = [f for f in kept if f.exposure_quantified]
            if quantified and all(f.exposure_source == "direct" for f in quantified):
                file_total, _ = sum_money(frame, money_col=money_col)
                if file_total > 0:
                    exposure_ceiling = round(file_total, 2)
                    if total > file_total + 0.01:
                        exposure_clamped = True
                        total = file_total
        except Exception:
            pass

    counts = {s: 0 for s in SEVERITY_ORDER}
    for f in kept:
        counts[f.severity] = counts.get(f.severity, 0) + 1

    # ── Which finding gets the headline ──────────────────────────────────────
    #
    # v40.1. Until now this was simply kept[0], the worst thing in the file
    # whoever wrote the rule. That is the right default for a customer who has
    # written no rules, and the wrong one for a customer who has, because it
    # means the first sentence they read is Gohvio's opinion about their
    # business rather than their own definition of a broken record.
    #
    # Emily's instruction: her guardrails lead, unless one of Gohvio's own
    # checks is Critical or Severe, in which case that takes over. The escape
    # hatch exists because a bookings discrepancy we find and she has not
    # written a rule for is still worth interrupting her about. Whichever way it
    # lands, the page says WHY that finding is the one talking - a headline that
    # changes voice without explanation reads like a bug.
    top = kept[0] if kept else None
    headline_origin = ""
    headline_reason = ""
    headline_rule_link = ""
    # v62.56 (Emily, 30 Sep): "keep this simple and just say 'This is based on
    # your own guardrail.'" One short sentence per case, no rule ids, no
    # severity words. The screen puts a "View in Guardrails" button beside it,
    # and `headline_rule_link` tells that button which of the customer's rules
    # to point at ("" when the headline is not one of theirs).
    if kept:
        guardrails = [f for f in kept if f.origin == "guardrail"]
        catalog = [f for f in kept if f.origin != "guardrail"]
        loud = [f for f in catalog if f.severity in (CRITICAL, SEVERE)]
        if guardrails and not loud:
            top = guardrails[0]
            headline_origin = "guardrail"
            headline_rule_link = top.rule_id
            headline_reason = "This is based on your own guardrail."
        elif guardrails and loud:
            top = loud[0]
            headline_origin = "catalog_escalated"
            headline_rule_link = guardrails[0].rule_id
            headline_reason = ("This is based on Gohvio's starter rules. It is "
                               "serious enough to show first. Your own guardrail "
                               "is next.")
        elif not guardrails:
            headline_origin = "catalog"
            headline_reason = ("This is based on Gohvio's starter rules, not "
                               "yours yet.")
    return RiskAssessment(
        headline_severity=top.severity if top else None,
        headline_score=top.risk_score if top else None,
        headline_finding_id=top.rule_id if top else None,
        headline_origin=headline_origin,
        headline_reason=headline_reason,
        headline_rule_link=headline_rule_link,
        total_exposure_dollars=round(total, 2),
        # v101.32: money priced on a capped finding's unlisted rows may overlap
        # other quantified rules, so the headline is then an upper bound and
        # says so in the figure itself, everywhere it is shown.
        total_exposure_display=(
            # v102.45 (Dr Strange DS-1): also when a priced finding's unlisted
            # rows could not be priced from this frame (linked money, no frame).
            # Its money was spread over the listed ids, so hidden overlap is
            # double counted just the same - the figure is an upper bound and
            # must say so, or "removes at least $X, which leaves $Y" contradicts
            # itself. Numbers unchanged; only the label.
            ("up to " if (money_unlisted or overlap_unknown > 0)
             and sum(1 for f in kept if f.exposure_quantified) > 1 else "")
            + format_money(total)) if any_quantified else "unquantified",
        exposure_quantified=any_quantified,
        findings=kept,
        suppressed_findings=suppressed,
        counts_by_severity=counts,
        records_at_risk=records,
        records_at_risk_approximate=records_approximate,
        rules_evaluated=len(all_findings),
        rules_not_applicable=rules_not_applicable,
        rules_inconclusive=rules_inconclusive,
        catalog_version=catalog_version,
        evaluated_at=evaluated_at,
        gross_exposure_dollars=round(gross, 2),
        # v102.45 - overlap is the true counts summed minus the true union. A
        # cut list's unlisted rows appear on both sides (each finding's own
        # count, and the union as an upper bound), so they cancel and the figure
        # below is unchanged - but it is then only the overlap Gohvio can SEE.
        # When a priced finding ran past the cap beside another priced finding,
        # the real overlap may be larger: overlap_records_approximate says so and
        # the sentences read "at least N". gross_exposure_dollars needs no
        # change: exposure_dollars is measured on every failing row, not the list.
        overlap_records=max(0, sum(
            len(f.record_ids or f.affected_rows) for f in kept if f.exposure_quantified
        ) - len(seen)),
        overlap_records_approximate=(overlap_unknown > 0 and quantified_with_ids > 1),
        exposure_field=money_col,
        exposure_ceiling=exposure_ceiling,
        exposure_clamped=exposure_clamped,
        records_ceiling=records_ceiling,
        records_clamped=records_clamped,
        exposure_dedup_method=("actual" if row_amount else
                               ("even_spread" if any_quantified else "none")),
        exposure_rows_priced=rows_priced,
        exposure_rows_total=rows_total,
    )


# ─── Pretty print ────────────────────────────────────────────────────────────

def format_assessment(a: RiskAssessment, limit: int = 25) -> str:
    lines: List[str] = []
    lines.append(f"Gohvio Business Risk Score - {a.framework_version}")
    if a.catalog_version:
        lines.append(f"Catalog v{a.catalog_version}   evaluated {a.evaluated_at}")
    lines.append("")
    lines.append(a.headline())
    lines.append("")
    lines.append(f"Records at risk: {a.records_at_risk}")
    lines.append("Findings by severity: " + ", ".join(
        f"{s} {a.counts_by_severity.get(s, 0)}" for s in reversed(SEVERITY_ORDER)
    ))
    lines.append("")
    lines.append(f"{'RULE':<9} {'SEVERITY':<9} {'SCORE':>5}  "
                 f"{'I':>1} {'E':>1} {'C':>1} {'B':>1}  {'EXPOSURE':>10}  RECS  NAME")
    for f in a.findings[:limit]:
        money = format_money(f.exposure_dollars) if f.exposure_quantified else "unquant."
        lines.append(
            f"{f.rule_id:<9} {f.severity:<9} {f.risk_score:>5}  "
            f"{f.business_impact:>1} {f.exposure_band:>1} {f.confidence:>1} "
            f"{f.blast_radius:>1}  {money:>10}  {f.records_affected:>4}  {f.name}"
        )
        if f.floored:
            lines.append(f"{'':>9} floored from {f.arithmetic_severity}: "
                         f"{'; '.join(f.floor_reasons)}")
    if len(a.findings) > limit:
        lines.append(f"... and {len(a.findings) - limit} more")
    if a.suppressed_findings:
        lines.append("")
        lines.append(f"{len(a.suppressed_findings)} Confidence-1 finding(s) suppressed "
                     f"(available on request).")
    return "\n".join(lines)
