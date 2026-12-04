"""
Configurable guardrails/rules engine.
Define and execute data quality rules.

v43.0 - timeframe offsets
-------------------------
v37.12 let a condition compare two columns, but only to each other. That
answers "is the SAL date before the MQL date" and nothing else. Almost every
real SLA question has a window in it: "did SQL happen more than 30 days after
SAL", "has this MQL gone 30 days with no activity". Expressing those needed a
third piece - how far apart is too far apart.

A condition that names a second column may now shift it:

    conditions:
      - column: last_activity_date
        operator: ">"
        compare_to_column: mql_created_date
        offset_days: 30
        offset_basis: calendar        # or "business"

Read it as written: `last_activity_date > mql_created_date + 30 days`.
Negative offsets shift the other way, so `offset_days: -30` with `<` says
"more than 30 days BEFORE". All six comparison operators take an offset, which
is what makes "within 30 days" (`<=`) as expressible as "later than 30 days"
(`>`) - the SLA-met question and the SLA-breached question are the same
mechanism, not two features.

`offset_basis: business` counts Mon-Fri only and rolls a weekend date forward
to Monday first. There is no holiday calendar and there deliberately is not
one: holidays are per-country and per-customer, and a wrong holiday list moves
a deadline by a day without anyone noticing.

Three deliberate refusals:

  * An offset without `compare_to_column` is dropped. "30 days after" needs
    something to be 30 days after; shifting a literal date is just a different
    literal, and the author should type the one they meant.
  * An offset on non-date columns is ignored and the plain comparison runs.
    The API rejects this at creation time, so reaching it means the customer's
    export changed shape under a working rule.
  * A blank on either side is still not reported, exactly as in v37.12. An MQL
    with no activity date at all is a completeness defect and the completeness
    rules already say so; counting it here as well would double-count the same
    record in two findings and inflate the dollar exposure of both.

v37.12 - column-to-column comparison
------------------------------------
Until this release a condition could only compare a column to a fixed value.
That made the most common CRM date defect impossible to express: "the SAL
date is earlier than the MQL date" needs the two columns compared to each
other, and there is no literal you can type that means "whatever is in
mql_date on this row".

A condition may now name a second column instead of a value:

    conditions:
      - column: sal_date
        operator: "<"
        compare_to_column: mql_date

`compare_to_column` is a separate key rather than a magic string in `value`,
so no existing rule can start behaving differently because a customer happens
to have a column named the same as a value they typed. When it is set, `value`
is ignored.

Only the six comparison operators accept it: equals, not_equals, >, <, >=, <=.
`in`, `contains` and the regex operators take a pattern or a list, not a
second column, and `is_null` takes nothing at all. The API rejects the other
combinations at rule-creation time rather than silently ignoring them.

A row where either side is blank is NOT reported. A missing date is a
completeness problem, and the completeness rules already say so; counting it
again here would make every rule that touches an optional column look broken.

v37.10 - date-aware ordering operators
--------------------------------------
`>` `<` `>=` `<=` now compare dates when the rule's value is a date, and
accept `today` (plus `today - 6m`, `today + 30d`) as that value. Before this
they ran every column through `pd.to_numeric`, so a date rule matched nothing
and reported a clean pass. Numeric comparisons are untouched - see
`_as_date_scalar`, which refuses anything that parses as a number.

v37.06 - composite rules (AND / OR)
-----------------------------------
A rule used to be one column, one operator, one value. It is now a *list* of
conditions plus a match mode:

    match: "all"                      # AND - every condition must hold
    conditions:
      - column: stage                 operator: equals  value: "Closed Won"
      - column: marketing_originated  operator: equals  value: true

`match: "any"` is OR. That is the whole feature - there is no nesting, because
a nested tree needs a tree-shaped UI and nobody has asked for one. If a rule
genuinely needs mixed AND/OR, split it into two rules.

Backward compatibility is the point of `_normalise_conditions`: a rule created
before this release carries `column` / `operator` / `value` at the top level
and no `conditions`. It is wrapped into a one-condition composite on the way
in, so it evaluates to exactly the same boolean series it always did. Nothing
was migrated in the database and nothing needs to be.

Rule type - `validation` vs `definition`
----------------------------------------
This changes nothing about how conditions are evaluated. It changes what the
result *means*, which is the difference between a number that reads as an
error and a number someone actually asked for.

  validation  reports rows that FAIL the conditions  → these are defects
  definition  reports rows that MATCH the conditions → these are the members

`sales_customer_closed_won` on 60 deals reports 46 "violations" as a
validation, which is noise: it is counting the deals that are not customers.
As a definition the same rule reports 14 customers. Default stays
`validation`, because that is what every existing rule is.
"""

import re
import json
import weakref
from .safe_regex import RegexTimeout, regex_match_series  # v69.58
import difflib
import pandas as pd
import numpy as np
from typing import Dict, List, Any, Callable, Optional
from datetime import datetime, date
from enum import Enum

try:
    from gohvio_core.guardrails.risk_score import ROW_LIST_CAP as _ROW_LIST_CAP
except ImportError:  # imported from inside guardrails/
    from risk_score import ROW_LIST_CAP as _ROW_LIST_CAP


# ---------------------------------------------------------------------------
# Column names: tolerate spelling, never tolerate ambiguity.
#
# Emily, 28 Sep 2026: "can you make it so the case and underscores do not
# impact the column. doesnt need to be the exact."
#
# The defect she hit: a rule whose column is not an EXACT string match for a
# column in the file is silently dropped from the run - not failed, not
# flagged, removed, as if the rule had never been written. So "MQL Score" in a
# rule and "mql_score" in the file meant the guardrail quietly did not run, and
# the results screen showed nothing at all for it. A rule that silently does not
# execute is worse than one that fails, because you demo it believing it passed.
#
# WHAT THIS DOES: lowers the name and turns every run of punctuation, spaces
# and underscores into ONE space, so `MQL Score`, `mql_score`, `MQL-SCORE` and
# `  MQL   Score ` are one name. Deterministic, and reversible by eye.
#
# WORD BOUNDARIES SURVIVE ON PURPOSE. The first version of this deleted
# separators entirely, which made `leadscore` match `Lead Score` - and also made
# `leads_core` match it, because both collapse to `leadscore`. That is a FALSE
# match: a rule silently evaluated against a column the customer never chose.
# The test file caught it. A missed match is reported on screen and a human
# fixes it in seconds; a false match puts a wrong number in front of a customer
# and nothing ever says so. So `leadscore` does NOT match `Lead Score`, and that
# is the correct trade.
#
# WHAT IT DELIBERATELY DOES NOT DO: guess. `lead_score` and `mql_score` are
# different names and stay different names. No fuzzy matching, no edit distance
# and no synonym list IN THIS RESOLVER - a product that quietly decides two
# differently-named columns are the same one cannot be trusted with the number
# it produces from them.
#
# Said precisely, because it is not true of the whole product and it would be
# easy to read it that way. `backend/guardrails/doc_import.py` already matches
# column names with `difflib.get_close_matches(..., cutoff=0.88)` and accepts
# the winner silently, so the guardrail-import path DOES guess. Hulk measured
# it: `amount` matches `amounts`, `mql_date` matches `mql_dates`. He also
# confirmed `lead_score` and `mql_score` stay apart on both paths, so it is not
# producing a wrong number today. Making that path ask instead of guess is its
# own change; this comment is scoped to this function so nobody quotes it as a
# promise about Gohvio.
#
# AMBIGUITY IS NOT A MATCH. If two columns in a file normalise to the same
# name - `Total $` and `total` both becoming `total` - this returns None rather
# than picking one. Guessing there would put a number on screen that came from
# a column nobody chose.

def normalise_column_name(name: Any) -> str:
    """`MQL Score` -> `mql score`. Case folds; separators become one space.

    SEPARATORS ONLY. Spaces, underscores, hyphens and dots collapse to one
    space. Everything else - including `%`, `$`, `+`, `-` as a sign, brackets and
    every accented letter - is left exactly as it is.

    Two agents took a run at the earlier, greedier versions and both were right.

    Hulk: stripping ALL non-alphanumerics made `Revenue %` resolve to
    `Revenue $`, `Discount %` to `Discount $`, and `Days +30` to `Days -30`. The
    ambiguity guard does not save you there, because the realistic path is a
    rule saved this quarter meeting next quarter's export that contains only the
    dollar variant - one candidate, unique match, confident wrong number. A
    symbol on a column name is usually the only thing carrying its meaning.

    Prof Xavier: an ASCII-only class deleted accented letters outright, turning
    `Montant Realise` (with its accents) into `montant r alis`, so European
    headers mangled into each other. He found it because the test's independent
    reimplementation used `str.isalnum()` and therefore disagreed with this
    function outside ASCII - they had only looked equal because no test case had
    an accent in it.

    Narrowing to separators answers both at once, and is less code than either.
    `MQL Score`, `mql_score`, `MQL-SCORE` and `  MQL   Score ` still collapse to
    one name, which is all Emily asked for. `leadscore` still does not match
    `Lead Score`. Accents are preserved and never folded.
    """
    # A hyphen is a separator only BETWEEN word characters. `MQL-SCORE` and
    # `lead-score` are one word split by punctuation; `Days -30` and `Margin -5%`
    # are a number with a sign, and deleting that sign made `Days -30` match
    # `Days +30`. Hulk found it after I had already narrowed this class once for
    # `%`, `$`, `+` and brackets and left `-` behind - AR aging and delta headers
    # are exactly where it lives.
    #
    # And all whitespace, not just the space character. A header wrapped in Excel
    # arrives with a newline in it; a paste from the web brings a non-breaking
    # space. `MQL\nScore` matched `MQL Score` before this function narrowed, and
    # silently stopped. That was a regression I introduced, not an old bug.
    s = re.sub(r"(?<=\w)-(?=\w)", " ", str(name).strip().lower())
    return re.sub(r"[\s_.]+", " ", s).strip()


def resolve_column(name: Any, columns) -> Optional[str]:
    """The real column in `columns` that `name` refers to, or None.

    Exact match first, so a file containing both `Score` and `score` keeps
    working exactly as it did. Then a UNIQUE normalised match. An ambiguous
    normalised match returns None on purpose: see the note above.
    """
    cols = list(columns)
    if name in cols:
        return name
    target = normalise_column_name(name)
    if not target:
        return None
    hits = [c for c in cols if normalise_column_name(c) == target]
    return hits[0] if len(hits) == 1 else None


def resolve_columns(names, columns) -> Dict[Any, Optional[str]]:
    """Every name mapped to its real column, or to None when it does not resolve."""
    return {n: resolve_column(n, columns) for n in (names or [])}


# v94.20 - a condition can name a column in another loaded file or tab as
# "[HR roster.xlsx] Status". guardrails/linked_files.py adds that column to the
# rows being checked, joined on the key the customer confirmed, plus one
# True/False column per linked file saying which rows found their match.
# A row with no match is never checked by a rule that reads the linked file:
# a blank Status is not "not terminated" (see RulesEngine._linked_gate).
_LINKED_REF = re.compile(r"^\[(.+?)\] (.+)$")


def linked_ref(label: str, column: str) -> str:
    return f"[{label}] {column}"


def parse_linked_ref(name: Any) -> Optional[tuple]:
    """("HR roster.xlsx", "Status") for "[HR roster.xlsx] Status", else None."""
    m = _LINKED_REF.match(str(name or ""))
    return (m.group(1), m.group(2)) if m else None


def linked_matched_column(label: str) -> str:
    # The invisible separator keeps it from ever colliding with a real header.
    return f"\u2063matched:{label}"


# Each linked column's FULL values in its own file, kept against the joined
# frame (same weakref pattern as _REGEX_MASKS). The "value never appears"
# check reads these: "Terminated" is in the HR file even when no pipeline
# owner is terminated, and that is a finding, not a typo.
_LINKED_VALUES: Dict[int, Any] = {}


def register_linked_values(df: pd.DataFrame, values: Dict[str, pd.Series]) -> None:
    _LINKED_VALUES[id(df)] = (weakref.ref(df, lambda _r, i=id(df): _LINKED_VALUES.pop(i, None)),
                              values)


def _linked_values_for(df: pd.DataFrame) -> Dict[str, pd.Series]:
    slot = _LINKED_VALUES.get(id(df))
    return slot[1] if slot and slot[0]() is df else {}


# v69.58 review - per-dataframe answers for "matches pattern" rules (see
# RulesEngine.reported_mask). Keyed by id(df), checked against a weakref so a
# reused address never returns another frame's answer.
_REGEX_MASKS: Dict[int, Any] = {}


def _rule_cache_key(rule) -> str:
    # "d": a rule can also say "Close < today", so the same dataframe answers
    # differently on another day (Prof Xavier final check, HIGH).
    return json.dumps({"c": [{k: (v.value if hasattr(v, "value") else v) for k, v in c.items()}
                             for c in (rule.conditions or [])],
                       "m": getattr(rule.match, "value", rule.match),
                       "t": getattr(rule.rule_type, "value", rule.rule_type),
                       "d": _today().isoformat()},
                      sort_keys=True, default=str)


LITERAL_CONTAINS_META = "|()[]*+?"
LITERAL_CONTAINS_NOTE = ("This rule now matches the text exactly. If you meant 'any of these', "
                         "change it to 'is one of'.")


class RuleOperator(str, Enum):
    """Operators for rule conditions."""
    EQUALS = "equals"
    NOT_EQUALS = "not_equals"
    GREATER_THAN = ">"
    LESS_THAN = "<"
    GREATER_EQUAL = ">="
    LESS_EQUAL = "<="
    IN = "in"
    NOT_IN = "not_in"
    CONTAINS = "contains"
    NOT_CONTAINS = "not_contains"
    MATCHES_REGEX = "matches_regex"
    IS_NULL = "is_null"
    IS_NOT_NULL = "is_not_null"


class RuleSeverity(str, Enum):
    """Severity levels for rule violations."""
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


class RuleMatch(str, Enum):
    """How a rule's conditions combine. ALL is AND, ANY is OR."""
    ALL = "all"
    ANY = "any"


class RuleType(str, Enum):
    """What a rule's result means.

    VALIDATION - every row must satisfy the conditions. Rows that fail are
                 violations. This is what every rule written before v37.06 is,
                 and it stays the default.
    FLAG       - rows that MATCH the conditions are the problem. "Tagged MQL
                 and scoring under 70" is a flag: nobody is claiming every
                 contact must be an MQL, they are claiming these particular
                 rows are broken.
    DEFINITION - rows that match are the members of a set. The count is an
                 answer, not a defect. This is what feeds the conflict panel.

    FLAG and DEFINITION evaluate identically - both report matching rows. They
    differ in what the number means, which is why they are separate: a flag
    carries a severity and lands in the issues list, a definition carries a
    count and lands in the conflict panel.

    Without FLAG, "flag MQLs scoring under 70" could only be written as a
    validation by negating both halves - "lifecycle is not MQL OR score >= 70,
    match any" - which is correct, unreadable, and the kind of thing a customer
    gets wrong silently.
    """
    VALIDATION = "validation"
    FLAG = "flag"
    DEFINITION = "definition"
    DUPLICATE = "duplicate"


# Rule types whose reported rows are the rows that MATCH the conditions.
_MATCH_REPORTING = (RuleType.FLAG, RuleType.DEFINITION, RuleType.DUPLICATE)


# ── v54.0 - duplicate detection ──────────────────────────────────────────────
#
# Every operator in RuleOperator is row-level: it looks at one row in isolation
# and asks a question about a value in that row. "Is this value duplicated" is a
# question about the whole column, so no combination of those operators can
# express it, and there is no workaround the customer can type.
#
# The obvious fix is wrong. A per-column `is_duplicate` operator combined with
# AND does NOT mean "these columns together identify a duplicate". Given
# (John, Smith), (John, Jones), (Mary, Smith): "John" is duplicated and "Smith"
# is duplicated, so row 1 satisfies both conditions and gets flagged, and there
# is no duplicate person in the file. Conditions are evaluated independently and
# then combined, so the composite key has to be built BEFORE the comparison, not
# assembled from the results of separate comparisons.
#
# Hence a rule TYPE rather than an operator: a duplicate rule carries
# `key_columns` (joined into one value per row) and `corroborator_columns`
# (independent signals, any one of which confirms a group).

# Joins the parts of a composite key. ASCII unit separator - it cannot appear in
# a CRM field, so "ab" + "c" can never collide with "a" + "bc".
_KEY_SEP = "\x1f"

# Strings that mean "no value" once a column has been through astype(str).
# Deliberately short: these are pandas and CSV artefacts, not names. "na" is NOT
# in the list, because it is a real surname and a real company abbreviation.
_BLANK_TOKENS = frozenset({"", "nan", "none", "null", "nat", "<na>"})

# How a corroborator is compared. "exact" is the whole normalised value.
# "domain" is the part of an email address after the @, which is what makes
# two records at the same company corroborate each other when one holds a work
# address and the other a personal one on the same corporate domain.
CORROBORATOR_MODES = ("exact", "domain")


# Maximum conditions in one rule. Not a technical limit - past this a rule is
# harder to reason about than two rules, and the person debugging it at 6pm on
# a Friday is the customer, not us.
MAX_CONDITIONS = 8


# ── v37.10 - date-aware ordering ─────────────────────────────────────────────
#
# `>` `<` `>=` `<=` used to run every column through pd.to_numeric first. On a
# date column that yields NaN for every row and NaN compares False to
# everything, so `mql_date > 2026-08-31` reported zero violations on a file
# full of future-dated MQLs. Silent, and worse than an error: the rule looked
# green.
#
# Numbers still win. `_as_date_scalar` refuses anything that parses as a
# number before it attempts a date, so an existing rule comparing a column
# against 70 or 0 behaves exactly as it did - this is why the numeric path is
# tried first rather than sniffing the column's dtype, which would silently
# change the meaning of a rule when a customer's export changed shape.

_ORDERED_OPERATORS = (
    RuleOperator.GREATER_THAN, RuleOperator.LESS_THAN,
    RuleOperator.GREATER_EQUAL, RuleOperator.LESS_EQUAL,
)

# Operators whose `value` is a literal the customer typed, and which therefore
# can be typed wrong. Used by RulesEngine.value_mismatches() to catch a rule
# that silently matches nothing because the word is not in the column.
_LITERAL_VALUE_OPERATORS = (
    RuleOperator.EQUALS, RuleOperator.NOT_EQUALS,
    RuleOperator.IN, RuleOperator.NOT_IN,
)


def _text_equals(data: pd.Series, value: Any) -> pd.Series:
    """Equality that ignores letter case and surrounding whitespace on text.

    v42.0. Until this release `equals` was raw pandas `data == value`, which is
    exact. A customer whose export spells the stage "Opportunity" and who typed
    "opportunity" in the rule builder matched ZERO rows, and a rule matching
    zero rows renders as "Passed". Three separate rules on the 31 Aug MQL demo
    file failed this way, each one reading as a clean bill of health on data
    that was not clean. Exactness here buys nothing a customer wants and costs
    them the finding.

    Numbers, booleans and dates are untouched - they go down the raw `==` path,
    because "0" and 0 are genuinely different questions and coercing them would
    be the opposite mistake. Only a string on the right-hand side turns this
    into a text comparison.

    A blank cell never equals anything, including the empty string.

    v95.22 (Dr Strange): the rule builder sends a typed "false" as the boolean
    False, but a CRM pull holds yes/no fields as the text "true"/"false". A
    boolean now ALSO matches a cell whose text is "true"/"false", so "Is Deal
    Closed? equals false" finds the open deals instead of matching nothing and
    reading as Passed. Only added matches: a 0/1 number column still matches
    False on 0, as before (Prof Xavier).
    """
    if isinstance(value, bool):
        as_text = data.astype(str).str.strip().str.casefold().eq(str(value).casefold()) & data.notna()
        return (data == value) | as_text
    if not isinstance(value, str):
        return data == value
    left = data.astype(str).str.strip().str.casefold()
    return left.eq(value.strip().casefold()) & data.notna()


def _text_isin(data: pd.Series, value: Any) -> pd.Series:
    """`in` / `not in` with the same case and whitespace tolerance as equals."""
    vals = value if isinstance(value, list) else [value]
    # A boolean also matches its text, as in _text_equals (v95.22).
    vals = vals + [str(v) for v in vals if isinstance(v, bool)]
    texts = {str(v).strip().casefold() for v in vals if isinstance(v, str)}
    others = [v for v in vals if not isinstance(v, str)]

    mask = data.isin(others) if others else pd.Series(False, index=data.index)
    if texts:
        left = data.astype(str).str.strip().str.casefold()
        mask = mask | (left.isin(texts) & data.notna())
    return mask

# "today", "today - 6m", "today+30d". Units: d(ays) w(eeks) m(onths) y(ears).
_RELATIVE_DATE_RE = re.compile(
    r"^\s*(?:today|now)\s*(?:([+-])\s*(\d+)\s*([dwmy]))?[a-z]*\s*$", re.IGNORECASE
)

# Set by tests (and by any caller that needs a fixed reference date) so a
# date rule is reproducible instead of drifting with the wall clock.
TODAY_OVERRIDE: Optional[date] = None


def _today() -> date:
    return TODAY_OVERRIDE if TODAY_OVERRIDE is not None else date.today()


def _as_date_scalar(value: Any) -> Optional[pd.Timestamp]:
    """Return a midnight Timestamp when `value` names a date, else None.

    None means "this is not a date comparison" and the caller falls back to
    the numeric path it has always used.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, np.integer, np.floating)):
        return None                      # 70 is seventy, never a date
    if isinstance(value, (datetime, date, pd.Timestamp)):
        return pd.Timestamp(value).normalize()
    if not isinstance(value, str):
        return None

    s = value.strip()
    if not s:
        return None
    try:
        float(s.replace(",", ""))
        return None                      # "30" is thirty, never a date
    except ValueError:
        pass

    m = _RELATIVE_DATE_RE.match(s)
    if m:
        base = pd.Timestamp(_today())
        if m.group(1) is None:
            return base
        n = int(m.group(2)) * (1 if m.group(1) == "+" else -1)
        unit = m.group(3).lower()
        if unit == "d":
            return base + pd.Timedelta(days=n)
        if unit == "w":
            return base + pd.Timedelta(weeks=n)
        if unit == "m":
            return base + pd.DateOffset(months=n)
        return base + pd.DateOffset(years=n)

    if not re.search(r"\d", s):
        return None                      # "TBC", "n/a" - not a date
    try:
        parsed = pd.to_datetime(s, errors="coerce")
    except Exception:
        return None
    return None if pd.isna(parsed) else pd.Timestamp(parsed).normalize()


def _coerce_for_ordering(data: pd.Series, value: Any):
    """Return (series, scalar) ready for <, >, <=, >=.

    Both sides are normalised to midnight on the date path, so a contact
    stamped today at 14:00 is not counted as "in the future". Unparseable
    cells become NaT/NaN, which compare False to everything - a missing date
    is a completeness problem, not a violation of a date comparison, and the
    completeness rules already report it.
    """
    scalar = _as_date_scalar(value)
    if scalar is None:
        # The rule builder posts JSON from a text input, so `lead_score > 70`
        # arrives as the STRING "70". Comparing a float64 series to a str
        # raises TypeError in pandas, which surfaced as a rule that crashed
        # instead of a rule that ran. Coerce both sides. A value that is not
        # a number at all becomes NaN, and NaN compares False everywhere -
        # the rule reports nothing rather than taking down the request.
        num = pd.to_numeric(value, errors="coerce")
        return pd.to_numeric(data, errors="coerce"), num
    series = pd.to_datetime(data, errors="coerce", utc=False)
    try:
        if getattr(series.dtype, "tz", None) is not None:
            series = series.dt.tz_localize(None)
        series = series.dt.normalize()
    except (AttributeError, TypeError):
        pass
    return series, scalar


# v37.12 - the only operators that can take a second column. Everything else
# either needs a pattern, a list, or nothing at all.
COMPARABLE_OPERATORS = (
    RuleOperator.EQUALS, RuleOperator.NOT_EQUALS,
    RuleOperator.GREATER_THAN, RuleOperator.LESS_THAN,
    RuleOperator.GREATER_EQUAL, RuleOperator.LESS_EQUAL,
)

# v43.0 - the two ways of counting the days in an offset.
OFFSET_BASES = ("calendar", "business")

# An offset large enough to be a typo rather than a policy. 3650 days is ten
# years; a rule that means it can be split, but a rule that meant 30 and got
# 30000 should be told so at creation rather than reporting zero violations
# forever.
MAX_OFFSET_DAYS = 3650


def _shift_business_days(s: pd.Series, n: int) -> pd.Series:
    """Shift a datetime series by n WORKING days (Mon-Fri), keeping NaT as NaT.

    No holiday calendar. Holidays are per-country and per-customer, and a
    wrong holiday list would silently move a deadline by a day, which is worse
    than not offering the feature. Weekends only, and the docs say so.

    A date that lands ON a weekend is rolled forward to the following Monday
    first (numpy's `busday_offset` with roll="forward"), so a Saturday MQL and
    a Monday MQL both give the same working deadline. That is the behaviour a
    person means by "4 working days from Saturday".
    """
    if n == 0:
        return s
    present = s.notna()
    out = s.copy()
    if not present.any():
        return out
    days = s[present].values.astype("datetime64[D]")
    roll = "forward" if n > 0 else "backward"
    shifted = np.busday_offset(days, n, roll=roll)
    out.loc[present] = pd.to_datetime(shifted)
    return out


def _looks_numeric(s: pd.Series) -> bool:
    """True when this column is a number column.

    Checked before dates because `pd.to_datetime` will happily read the
    integer 70 as 70 nanoseconds past the epoch. Numbers win, for the same
    reason they win in `_as_date_scalar`.
    """
    if pd.api.types.is_bool_dtype(s):
        return False
    if pd.api.types.is_numeric_dtype(s):
        return True
    nn = s.dropna()
    if nn.empty:
        return False
    return float(pd.to_numeric(nn, errors="coerce").notna().mean()) >= 0.9


def _looks_datelike(s: pd.Series) -> bool:
    if pd.api.types.is_datetime64_any_dtype(s):
        return True
    nn = s.dropna()
    if nn.empty:
        return False
    try:
        parsed = pd.to_datetime(nn, errors="coerce")
    except Exception:
        return False
    return float(parsed.notna().mean()) >= 0.9


def _normalise_dates(s: pd.Series) -> pd.Series:
    out = pd.to_datetime(s, errors="coerce", utc=False)
    try:
        if getattr(out.dtype, "tz", None) is not None:
            out = out.dt.tz_localize(None)
        out = out.dt.normalize()
    except (AttributeError, TypeError):
        pass
    return out


def _coerce_pair(left: pd.Series, right: pd.Series):
    """Return (left, right) with both sides on the same comparable scale.

    Dates against dates, numbers against numbers, otherwise trimmed lowercase
    text. Anything that will not convert becomes NaT/NaN, and NaT compares
    False to everything, which is what keeps a blank cell out of the count.
    """
    if _looks_numeric(left) and _looks_numeric(right):
        return pd.to_numeric(left, errors="coerce"), pd.to_numeric(right, errors="coerce")
    if _looks_datelike(left) and _looks_datelike(right):
        return _normalise_dates(left), _normalise_dates(right)
    return (left.astype(str).str.strip().str.lower(),
            right.astype(str).str.strip().str.lower())


def _normalise_offset(days: Any, basis: Any) -> tuple:
    """Return (offset_days:int, offset_basis:str) from whatever was stored.

    v43.0. Anything unreadable becomes (0, "calendar") - i.e. the plain
    column-to-column comparison this engine already did. Falling back to "no
    offset" is safe in a way that guessing a number is not: the rule still
    compares the two dates the author named, it just does not shift one of
    them, and `describe()` will print exactly what it is doing.

    The API rejects a bad offset outright at rule-creation time. This function
    is the second line of defence, for a rule already sitting in the database.
    """
    try:
        n = int(days)
    except (TypeError, ValueError):
        n = 0
    if abs(n) > MAX_OFFSET_DAYS:
        n = 0
    b = str(basis or "calendar").strip().lower()
    if b not in OFFSET_BASES:
        b = "calendar"
    return n, b


def _norm_key_series(s: pd.Series) -> pd.Series:
    """A column reduced to its comparable form: trimmed, collapsed, lowercased.

    Blank becomes the empty string, and the empty string never matches anything
    - that is enforced by the caller, not here. Fifty contacts with no last name
    are not fifty duplicates, and a rule that said otherwise would bury the real
    duplicates under noise on its first run.

    The same normalisation GR-108 has always applied to email
    (`catalog_evaluator.gr108_no_duplicate_email`), so the author-written
    duplicate-email rule and the built-in one agree row for row.
    """
    out = s.where(s.notna(), "").astype(str)
    out = out.str.replace(r"\s+", " ", regex=True).str.strip().str.lower()
    return out.mask(out.isin(_BLANK_TOKENS), "")


def _email_domain_series(s: pd.Series) -> pd.Series:
    """The part of an email address after the @, normalised. Blank if there
    isn't one, so a malformed address corroborates nothing rather than
    corroborating everything that is equally malformed."""
    norm = _norm_key_series(s)
    dom = norm.str.rsplit("@", n=1).str[-1]
    # No "@" means rsplit returned the whole string - that is not a domain.
    return dom.where(norm.str.contains("@", regex=False), "")


def _normalise_key_columns(raw: Any) -> List[str]:
    """Clean list of key column names, order preserved, no duplicates."""
    out: List[str] = []
    for c in (raw or []):
        name = (c or "").strip() if isinstance(c, str) else str(c or "").strip()
        if name and name not in out:
            out.append(name)
    return out


def _normalise_corroborators(raw: Any) -> List[Dict[str, str]]:
    """Clean corroborator list of {column, mode}.

    Accepts a bare string, which is what the builder sends for a column the
    author picked without thinking about comparison mode. The mode is resolved
    HERE and stored on the rule rather than inferred at evaluation time, so the
    rule records what it will actually do and a customer reading it back sees
    the same thing the engine will run.
    """
    out: List[Dict[str, str]] = []
    seen = set()
    for c in (raw or []):
        if isinstance(c, str):
            col, mode = c.strip(), None
        else:
            col = (c.get("column") or "").strip()
            mode = (c.get("mode") or "").strip().lower() or None
        if not col:
            continue
        if mode not in CORROBORATOR_MODES:
            # Default by column name. An email column corroborates on its
            # domain, because two people at the same company frequently hold
            # different addresses on it and comparing the whole address would
            # confirm nothing.
            mode = "domain" if "email" in col.lower() else "exact"
        key = (col, mode)
        if key in seen:
            continue
        seen.add(key)
        out.append({"column": col, "mode": mode})
    return out


def _normalise_conditions(
    conditions: Optional[List[Dict]] = None,
    column: Optional[str] = None,
    operator: Any = None,
    value: Any = None,
) -> List[Dict[str, Any]]:
    """Return a clean condition list from either the new or the legacy shape.

    A rule authored before v37.06 arrives as column/operator/value with no
    `conditions`, and is wrapped into a single-condition list. This is the
    whole of the backward-compatibility story - there is no migration.

    v41.0 - a condition may also carry `join`, which is how it combines with
    everything written above it. `join` on the FIRST condition is meaningless
    and is always discarded: there is nothing above it to combine with. A
    condition with no `join` leaves the decision to the rule-level `match`,
    which is every rule written before this release.
    """
    out: List[Dict[str, Any]] = []
    for c in (conditions or []):
        col = c.get("column")
        if not col:
            continue
        op = c.get("operator")
        op = RuleOperator(op) if not isinstance(op, RuleOperator) else op
        # v37.12 - a second column, when the rule compares two fields. Blank
        # or absent means this is an ordinary compare-to-a-value condition,
        # which is every rule written before this release.
        other = (c.get("compare_to_column") or "").strip() or None
        if other and op not in COMPARABLE_OPERATORS:
            other = None
        # v43.0 - the timeframe offset. Only meaningful alongside a second
        # column: "30 days after" needs something to be 30 days after. An
        # offset with no `compare_to_column` is dropped rather than applied to
        # a literal, because shifting a literal is just a different literal
        # and the author should type the one they meant.
        offset_days, offset_basis = 0, "calendar"
        if other:
            offset_days, offset_basis = _normalise_offset(
                c.get("offset_days"), c.get("offset_basis")
            )
        join = (c.get("join") or "").strip().lower() or None
        if join not in ("and", "or"):
            # Anything unrecognised is dropped rather than guessed at. A join
            # we invent could quietly change which rows a customer's rule
            # catches, and they would have no way to see that we did it.
            join = None
        out.append({
            "column": col,
            "operator": op,
            "value": None if other else c.get("value"),
            "compare_to_column": other,
            "offset_days": offset_days,
            "offset_basis": offset_basis,
            "join": join,
        })
    if not out and column:
        out.append({
            "column": column,
            "operator": RuleOperator(operator) if not isinstance(operator, RuleOperator) else operator,
            "value": value,
            "compare_to_column": None,
            "offset_days": 0,
            "offset_basis": "calendar",
            "join": None,
        })
    if out:
        # The first condition never joins to anything.
        out[0]["join"] = None
    if len(out) > MAX_CONDITIONS:
        raise ValueError(
            f"a rule may hold at most {MAX_CONDITIONS} conditions; "
            f"got {len(out)}. Split it into two rules."
        )
    return out


class DataQualityRule:
    """Represents a single data quality rule.

    Holds a list of conditions combined by `match` (all = AND, any = OR).
    `column`, `operator` and `value` remain as attributes describing the FIRST
    condition, so every existing caller and every existing response shape keeps
    working unchanged.
    """

    def __init__(
        self,
        rule_id: str,
        name: str,
        description: str,
        column: str = None,
        operator: RuleOperator = None,
        value: Any = None,
        severity: RuleSeverity = RuleSeverity.WARNING,
        enabled: bool = True,
        auto_fix: bool = False,
        fix_action: Callable = None,
        conditions: Optional[List[Dict]] = None,
        match: RuleMatch = RuleMatch.ALL,
        rule_type: RuleType = RuleType.VALIDATION,
        key_columns: Optional[List[str]] = None,
        corroborator_columns: Optional[List[Any]] = None,
        remediation: str = "",
    ):
        """
        Initialize a data quality rule.

        Args:
            rule_id: Unique rule identifier
            name: Human-readable rule name
            description: Rule description
            column: Column to apply rule to (legacy single-condition form)
            operator: Comparison operator (legacy single-condition form)
            value: Value to compare against (legacy single-condition form)
            severity: Violation severity level
            enabled: Whether rule is active
            auto_fix: Whether to automatically fix violations
            fix_action: Function to fix violations
            conditions: List of {column, operator, value} dicts (v37.06)
            match: RuleMatch.ALL (AND) or RuleMatch.ANY (OR)
            rule_type: RuleType.VALIDATION (count failures) or DEFINITION
                       (count members)
            remediation: v61.47 - what someone should DO when this rule fires,
                       in the customer's own words. Optional and empty on every
                       rule written before this release, so nothing in Supabase
                       needs migrating. Gohvio's own catalog rules carry a
                       written fix; a rule the customer wrote carried nothing,
                       so the results screen had no next step to show for it -
                       it printed the same "N records broke this" sentence twice
                       instead. Emily's call, 28 Sep 2026: ask for it, keep it
                       optional, never invent one.
            key_columns: v54.0 - DUPLICATE rules only. The columns joined into
                       one key per row. Two rows sharing a key are a duplicate
                       group.
            corroborator_columns: v54.0 - DUPLICATE rules only. Independent
                       signals, ANY one of which confirms a group. Each is
                       {column, mode} with mode "exact" or "domain"; a bare
                       string is accepted and its mode resolved.
        """
        self.rule_id = rule_id
        self.name = name
        self.description = description
        self.match = match if isinstance(match, RuleMatch) else RuleMatch(match or "all")
        self.rule_type = (
            rule_type if isinstance(rule_type, RuleType)
            else RuleType(rule_type or "validation")
        )
        # v54.0 - resolved before the conditions check, because a duplicate rule
        # legitimately has no conditions. Its logic lives in the key.
        self.key_columns = _normalise_key_columns(key_columns)
        self.corroborators = _normalise_corroborators(corroborator_columns)
        # Stored stripped so that a box containing only whitespace is the same
        # as an empty box. Every reader tests truthiness, and " " is truthy.
        self.remediation = (remediation or "").strip()
        if self.rule_type == RuleType.DUPLICATE:
            # The flat column/operator/value are a LABEL on a duplicate rule,
            # never logic, so they are not offered to the condition builder.
            # Feeding them in would turn a round trip through to_dict() into a
            # crash: the operator on a duplicate rule is None, and None is not
            # a RuleOperator.
            self.conditions = _normalise_conditions(conditions, None, None, None)
        else:
            self.conditions = _normalise_conditions(conditions, column, operator, value)

        if self.rule_type == RuleType.DUPLICATE:
            if not self.key_columns:
                raise ValueError(
                    f"duplicate rule {rule_id!r} needs at least one key column"
                )
            if self.conditions:
                # Not merged, not ignored. A duplicate rule carrying conditions
                # is half-written in two different languages, and guessing which
                # half the author meant is how a rule ends up reporting a number
                # nobody can account for.
                raise ValueError(
                    f"duplicate rule {rule_id!r} cannot also carry conditions; "
                    f"its logic is the key columns"
                )
            # Legacy mirror. Nothing evaluates these on a duplicate rule, but
            # plenty of code reads rule.column for a label.
            self.column = self.key_columns[0]
            self.operator = None
            self.value = None
        else:
            if not self.conditions:
                raise ValueError(f"rule {rule_id!r} has no conditions")
            if self.key_columns or self.corroborators:
                raise ValueError(
                    f"rule {rule_id!r} is a {self.rule_type.value} rule and "
                    f"cannot carry key columns; set rule_type='duplicate'"
                )
            # First condition mirrored onto the legacy attributes. Everything
            # that read rule.column before this release still reads something
            # sensible.
            first = self.conditions[0]
            self.column = first["column"]
            self.operator = first["operator"]
            self.value = first["value"]
        self.severity = severity
        self.enabled = enabled
        self.auto_fix = auto_fix
        self.fix_action = fix_action
        self.created_at = datetime.utcnow()
        self.violation_count = 0

    @property
    def is_composite(self) -> bool:
        return len(self.conditions) > 1

    @property
    def uses_per_condition_joins(self) -> bool:
        """True when the author set AND/OR on individual conditions.

        v41.0. Before this release a rule had one `match` for the whole thing,
        so every condition was joined the same way. Emily asked to pick the
        operator each time she adds a condition, which lets one rule say
        `A AND B OR C`. When no condition carries a join this is False and the
        rule evaluates through `match` exactly as it always did, which is what
        keeps every stored rule answering the same as yesterday.
        """
        return any(c.get("join") for c in self.conditions[1:])

    @property
    def joins(self) -> List[str]:
        """The operator above each condition. Index 0 is always "".

        Falls back to the rule-level `match` when the author did not set them,
        so callers never have to ask which era a rule came from.
        """
        default = "and" if self.match == RuleMatch.ALL else "or"
        out = [""]
        for c in self.conditions[1:]:
            out.append(c.get("join") or default)
        return out

    @property
    def logic_mode(self) -> str:
        """"uniform" when one operator covers the rule, "mixed" when not.

        The builder uses this to decide whether to show one dropdown for the
        whole rule or one above each condition, and the reader uses it to know
        whether brackets are worth printing.
        """
        js = [j for j in self.joins[1:]]
        return "mixed" if len(set(js)) > 1 else "uniform"

    def _condition_groups(self) -> List[List[int]]:
        """Condition indices, bracketed the way they will be evaluated.

        AND binds tighter than OR, as it does in SQL, in Excel and in Python,
        so `A AND B OR C` is `(A AND B) OR C`. Each inner list is one AND run;
        the runs are OR-ed together. This is the single place that precedence
        is decided, so the evaluator and the English sentence can never drift
        apart and tell the customer two different stories.
        """
        js = self.joins
        groups: List[List[int]] = [[0]]
        for i in range(1, len(self.conditions)):
            if js[i] == "or":
                groups.append([i])
            else:
                groups[-1].append(i)
        return groups

    @property
    def columns(self) -> List[str]:
        """Every column this rule touches, in order, without duplicates.

        v37.12 - this includes `compare_to_column`. It has to: a rule whose
        second column is missing from the export has not been checked, and
        `satisfied_mask` reads this list to decide that.

        v54.0 - for a duplicate rule this is the KEY columns only. Corroborators
        are deliberately excluded: a missing key column means the rule was never
        evaluated, but a missing corroborator only means nothing could be
        confirmed, which is a result the rule reports rather than a reason to
        refuse to run.
        """
        if self.rule_type == RuleType.DUPLICATE:
            return list(self.key_columns)
        seen: List[str] = []
        for c in self.conditions:
            for col in (c["column"], c.get("compare_to_column")):
                if col and col not in seen:
                    seen.append(col)
        return seen

    def describe(self) -> str:
        """Plain-English rendering, e.g.
        'stage equals Closed Won AND marketing_originated equals true'.

        v41.0 - when a rule mixes AND and OR the brackets are printed, because
        `A AND B OR C` is only unambiguous to someone who already knows that
        AND binds tighter. Writing `(A AND B) OR C` means the customer reads
        the same grouping the engine is about to apply, instead of assuming a
        different one and disbelieving the count.

        v54.0 - a duplicate rule reads as a sentence about its key, because it
        has no conditions to render and because printing "first_name AND
        last_name" would wrongly suggest two independent tests rather than one
        joined key.
        """
        if self.rule_type == RuleType.DUPLICATE:
            key = " + ".join(self.key_columns)
            if not self.corroborators:
                return f"Duplicate when {key} match"
            conf = " or ".join(
                f"{c['column']} domain" if c["mode"] == "domain" else c["column"]
                for c in self.corroborators
            )
            return f"Duplicate when {key} match, confirmed by {conf}"

        parts = []
        for c in self.conditions:
            op = c["operator"].value if hasattr(c["operator"], "value") else str(c["operator"])
            v = c["value"]
            if c.get("compare_to_column"):
                # v37.12 - name the column, and say so, otherwise
                # "sal_date < mql_date" reads as a comparison to the literal
                # text "mql_date".
                # v43.0 - and spell out the offset, because "sql_date >
                # sal_date (column)" printed on a rule that actually allows a
                # 30-day grace period is a sentence the customer will
                # reasonably disbelieve when they see the count.
                target = f"{c['compare_to_column']} (column)"
                n = c.get("offset_days") or 0
                if n:
                    unit = "business days" if c.get("offset_basis") == "business" else "days"
                    target += f" {'+' if n > 0 else '-'} {abs(n)} {unit}"
                parts.append(f"{c['column']} {op} {target}")
            elif op in ("is_null", "is_not_null") or v is None:
                parts.append(f"{c['column']} {op}")
            elif isinstance(v, list):
                parts.append(f"{c['column']} {op} {', '.join(str(x) for x in v)}")
            else:
                parts.append(f"{c['column']} {op} {v}")

        groups = self._condition_groups()
        if len(groups) == 1:
            # One AND run, so no OR anywhere and no brackets to draw.
            return " AND ".join(parts[i] for i in groups[0])

        rendered = []
        for g in groups:
            inner = " AND ".join(parts[i] for i in g)
            # A single condition needs no bracket around it; a run of two or
            # more does, because that is where the reader's assumption and the
            # engine's grouping can differ.
            rendered.append(f"({inner})" if len(g) > 1 else inner)
        return " OR ".join(rendered)

    def to_dict(self) -> Dict[str, Any]:
        """Convert rule to dictionary."""
        return {
            'rule_id': self.rule_id,
            'name': self.name,
            'description': self.description,
            # Legacy keys, always the first condition. Kept so that anything
            # still reading rule['column'] does not break.
            'column': self.column,
            # v54.0 - None stays None. A duplicate rule has no operator, and
            # str(None) would put the text "None" where clients expect either an
            # operator or nothing.
            'operator': (
                self.operator.value if hasattr(self.operator, "value")
                else (str(self.operator) if self.operator is not None else None)
            ),
            'value': self.value,
            # v37.06
            'conditions': [
                {
                    'column': c['column'],
                    'operator': c['operator'].value if hasattr(c['operator'], "value") else str(c['operator']),
                    'value': c['value'],
                    # v37.12 - always emitted, None on an ordinary condition,
                    # so a client can render the builder without guessing.
                    'compare_to_column': c.get('compare_to_column'),
                    # v43.0 - always emitted, 0/"calendar" on a condition with
                    # no timeframe, for the same reason as compare_to_column:
                    # the builder should not have to infer a default.
                    'offset_days': c.get('offset_days') or 0,
                    'offset_basis': c.get('offset_basis') or 'calendar',
                    # v41.0 - the RESOLVED join, not the raw stored one. A rule
                    # written before this release stored nothing, and the
                    # builder would then have to know that "nothing" means
                    # "read the rule-level match instead". Sending the answer
                    # rather than the puzzle keeps that knowledge in one place.
                    'join': self.joins[i] or None,
                }
                for i, c in enumerate(self.conditions)
            ],
            'match': self.match.value,
            # v41.0 - "mixed" when the conditions do not all use the same
            # operator. The builder shows one dropdown per condition in that
            # case, and one for the whole rule otherwise.
            'logic_mode': self.logic_mode,
            'rule_type': self.rule_type.value,
            # v54.0 - always emitted, empty on every rule that is not a
            # duplicate, for the same reason compare_to_column is: the builder
            # should read the answer, not infer it from an absent key.
            'key_columns': list(self.key_columns),
            'corroborator_columns': [dict(c) for c in self.corroborators],
            # v61.47 - always emitted, "" when the customer has not written one,
            # for the same reason key_columns is: the builder reads the answer
            # rather than inferring it from a missing key.
            'remediation': self.remediation,
            'logic': self.describe(),
            'severity': self.severity.value,
            'enabled': self.enabled,
            'auto_fix': self.auto_fix,
            'violation_count': self.violation_count,
            'created_at': self.created_at.isoformat(),
        }


class RulesEngine:
    """Executes data quality rules against dataframes."""

    def __init__(self):
        """Initialize rules engine."""
        self.rules: Dict[str, DataQualityRule] = {}
        self.execution_history = []

    def add_rule(self, rule: DataQualityRule) -> None:
        """Add a rule to the engine."""
        self.rules[rule.rule_id] = rule

    def add_rule_from_dict(self, rule_dict: Dict) -> DataQualityRule:
        """Create and add a rule from a dictionary.

        Accepts both shapes. A dict with `conditions` is a v37.06 composite;
        a dict with `column`/`operator`/`value` and no `conditions` is a rule
        written before this release and is wrapped into a one-condition
        composite by the constructor.
        """
        op = rule_dict.get('operator')
        rule = DataQualityRule(
            rule_id=rule_dict['rule_id'],
            name=rule_dict['name'],
            description=rule_dict.get('description', ''),
            column=rule_dict.get('column'),
            operator=RuleOperator(op) if op else None,
            value=rule_dict.get('value'),
            severity=RuleSeverity(rule_dict.get('severity', 'warning')),
            enabled=rule_dict.get('enabled', True),
            auto_fix=rule_dict.get('auto_fix', False),
            conditions=rule_dict.get('conditions'),
            match=rule_dict.get('match') or 'all',
            rule_type=rule_dict.get('rule_type') or 'validation',
            # v54.0 - absent on every rule written before this release, which is
            # why nothing in Supabase needs migrating.
            key_columns=rule_dict.get('key_columns'),
            corroborator_columns=rule_dict.get('corroborator_columns'),
            # v61.47 - absent on every rule written before this release.
            remediation=rule_dict.get('remediation'),
        )
        self.add_rule(rule)
        return rule

    def remove_rule(self, rule_id: str) -> bool:
        """Remove a rule."""
        if rule_id in self.rules:
            del self.rules[rule_id]
            return True
        return False

    def get_rule(self, rule_id: str) -> DataQualityRule:
        """Get a rule by ID."""
        return self.rules.get(rule_id)

    def list_rules(self) -> List[Dict]:
        """List all rules."""
        return [rule.to_dict() for rule in self.rules.values()]

    def _evaluate_condition(
        self,
        data: pd.Series,
        operator: RuleOperator,
        value: Any,
        other: Optional[pd.Series] = None,
        offset_days: int = 0,
        offset_basis: str = "calendar",
    ) -> pd.Series:
        """
        Evaluate condition and return boolean series.

        Args:
            data: Data to evaluate
            operator: Comparison operator
            value: Value to compare against
            other: v37.12 - a second COLUMN to compare against, instead of
                   `value`. When supplied, `value` is ignored.
            offset_days: v43.0 - shift `other` by this many days before
                   comparing, so "more than 30 days after the MQL date" is
                   `last_activity > mql_date + 30`. Negative shifts backwards.
            offset_basis: v43.0 - "calendar" or "business" days.

        Returns:
            Boolean series with violations marked as True
        """
        if other is not None:
            # v37.12 - column against column. Both sides are put on the same
            # scale first (dates with dates, numbers with numbers), and a row
            # where either side is blank drops out, because comparing to a
            # missing date cannot be true or false.
            left, right = _coerce_pair(data, other)
            # v43.0 - the offset. Applied only when BOTH sides really are
            # dates: `_coerce_pair` falls back to lowercase text when they are
            # not, and "30 days after a piece of text" is not a question with
            # an answer. Rather than inventing one, the offset is ignored and
            # the rule degrades to the plain comparison it would have been
            # before this release. The API refuses the combination up front, so
            # reaching this branch means the customer's export changed shape
            # under a rule that used to work - and a plain comparison is the
            # honest reading of it, not a silent zero.
            if offset_days and pd.api.types.is_datetime64_any_dtype(right):
                if offset_basis == "business":
                    right = _shift_business_days(right, offset_days)
                else:
                    right = right + pd.Timedelta(days=offset_days)
            present = data.notna() & other.notna() & left.notna() & right.notna()
            if operator == RuleOperator.EQUALS:
                res = left == right
            elif operator == RuleOperator.NOT_EQUALS:
                res = left != right
            elif operator == RuleOperator.GREATER_THAN:
                res = left > right
            elif operator == RuleOperator.LESS_THAN:
                res = left < right
            elif operator == RuleOperator.GREATER_EQUAL:
                res = left >= right
            elif operator == RuleOperator.LESS_EQUAL:
                res = left <= right
            else:
                return pd.Series([False] * len(data), index=data.index)
            return res.fillna(False) & present

        if operator == RuleOperator.EQUALS:
            return _text_equals(data, value)
        elif operator == RuleOperator.NOT_EQUALS:
            # A blank cell is "not equal to Opportunity", which is what the
            # pre-v42.0 `data != value` also said. Kept deliberately.
            return ~_text_equals(data, value)
        elif operator in _ORDERED_OPERATORS:
            series, scalar = _coerce_for_ordering(data, value)
            if operator == RuleOperator.GREATER_THAN:
                return series > scalar
            if operator == RuleOperator.LESS_THAN:
                return series < scalar
            if operator == RuleOperator.GREATER_EQUAL:
                return series >= scalar
            return series <= scalar
        elif operator == RuleOperator.IN:
            return _text_isin(data, value)
        elif operator == RuleOperator.NOT_IN:
            return ~_text_isin(data, value)
        # v69.58 (Prof Xavier) - "contains" is the literal text, never a
        # pattern: "Inc." matched "Incx" and "(UK)" matched "UK" (a group), and
        # a value like "(a+)+" could hang the scan.
        elif operator == RuleOperator.CONTAINS:
            return data.astype(str).str.contains(str(value), case=False, na=False, regex=False)
        elif operator == RuleOperator.NOT_CONTAINS:
            return ~data.astype(str).str.contains(str(value), case=False, na=False, regex=False)
        elif operator == RuleOperator.MATCHES_REGEX:
            # v69.58 review - the `regex` engine with a per-cell timeout and a
            # per-rule budget. A pattern that runs out of time raises
            # RegexTimeout, and the rule is reported "not evaluated".
            return regex_match_series(data, value)
        elif operator == RuleOperator.IS_NULL:
            return data.isnull()
        elif operator == RuleOperator.IS_NOT_NULL:
            return data.notnull()
        else:
            return pd.Series([False] * len(data))

    def duplicate_breakdown(
        self,
        df: pd.DataFrame,
        rule: DataQualityRule,
    ) -> Optional[Dict[str, Any]]:
        """Everything a duplicate rule reports, in one pass.

        Returns None when a key column is absent, which means the rule was not
        evaluated. Otherwise a dict of:

          confirmed    - boolean mask. Rows in a duplicate group where at least
                         one corroborator agrees with another member. EVERY copy
                         is True, including the first: the customer needs to see
                         the whole group to decide what to merge.
          unconfirmed  - boolean mask. Rows whose key is duplicated but where no
                         corroborator could confirm it, usually because the
                         corroborator columns are blank on those rows. Reported
                         as its own number and never folded into `confirmed`. A
                         name match nobody could verify is not the same claim as
                         a duplicate, and silently dropping it is the failure
                         mode where a rule that matched nothing looks exactly
                         like a rule that found nothing wrong.
          redundant    - Index of the copies BEYOND the first in each confirmed
                         group. This, not `confirmed`, is what money is summed
                         over. Three records at $50k are $100k of double-counted
                         pipeline, not $150k - there is one real record in there
                         and reporting its value as exposure would claim more
                         money at risk than the group actually represents.
          groups       - how many confirmed duplicate groups there are.

        Confirmation is pairwise, not group-wide. A row is confirmed when ANOTHER
        row shares both its key and a non-blank value on the same corroborator.
        In a group of three where two share a company and the third does not,
        the two are confirmed and the third is not - which is the truth, and is
        what a group-level test would get wrong in the customer's favour.
        """
        missing = [c for c in rule.key_columns if c not in df.columns]
        if missing:
            return None

        # ── the key ──────────────────────────────────────────────────────────
        # Built by joining the normalised key columns BEFORE any comparison.
        # This is the whole reason duplicate is a rule type and not an operator.
        has_key = pd.Series(True, index=df.index)
        parts: List[pd.Series] = []
        for col in rule.key_columns:
            s = _norm_key_series(df[col])
            has_key &= (s != "")
            parts.append(s)
        key = parts[0]
        for p in parts[1:]:
            key = key + _KEY_SEP + p
        # A row missing any part of its key has no key at all, and rows with no
        # key must not group with each other. Blanking them out of the series is
        # not enough - pandas would happily call two empty keys duplicates - so
        # the mask is ANDed in at every step below.
        dup = has_key & key.where(has_key, other="").duplicated(keep=False) & has_key

        if not dup.any():
            empty = pd.Series(False, index=df.index)
            return {"confirmed": empty, "unconfirmed": empty.copy(),
                    "redundant": df.index[[]], "groups": 0,
                    "corroborated_by": []}

        # ── corroboration ────────────────────────────────────────────────────
        # No corroborators configured means the key IS the whole test. That is
        # the duplicate-email rule: an address matching another address needs no
        # second opinion.
        present = [c for c in rule.corroborators if c["column"] in df.columns]
        if not rule.corroborators:
            confirmed = dup.copy()
            used: List[str] = []
        else:
            confirmed = pd.Series(False, index=df.index)
            used = []
            for c in present:
                raw = df[c["column"]]
                vals = (_email_domain_series(raw) if c["mode"] == "domain"
                        else _norm_key_series(raw))
                usable = dup & (vals != "")
                pair = (key + _KEY_SEP + vals).where(usable, other="")
                hit = usable & pair.duplicated(keep=False) & usable
                if hit.any():
                    used.append(c["column"])
                confirmed |= hit
            # Every corroborator column absent from the export leaves every
            # group unconfirmed. That is a reported result, not an error: the
            # rule ran, and it is telling the customer it could not verify
            # anything. It must never read as "no duplicates found".

        unconfirmed = dup & ~confirmed

        # ── redundant copies, for money only ─────────────────────────────────
        # One survivor per key group, taken as the first occurrence in file
        # order. Arbitrary but deterministic and explainable; the alternative is
        # inventing a rule about which copy is "real", which we cannot know.
        conf_idx = df.index[confirmed]
        if len(conf_idx):
            conf_keys = key.loc[conf_idx]
            survivors = ~conf_keys.duplicated(keep="first")
            redundant = conf_idx[~survivors.to_numpy()]
            groups = int(conf_keys.nunique())
            # v72.61 - which records sit together, so the screen can say "these
            # three IDs share one key" (Emily, 4 Oct 2026). Fixed order: each
            # group in file order, groups by their first record.
            _by_key: Dict[Any, List[Any]] = {}
            for _i, _k in zip(conf_keys.index, conf_keys.to_numpy()):
                _by_key.setdefault(_k, []).append(_i)
            members = list(_by_key.values())
        else:
            redundant = df.index[[]]
            groups = 0
            members = []

        return {
            "confirmed": confirmed,
            "unconfirmed": unconfirmed,
            "redundant": redundant,
            "groups": groups,
            "members": members,
            "corroborated_by": used,
        }

    def satisfied_mask(
        self,
        df: pd.DataFrame,
        rule: DataQualityRule,
    ) -> Optional[pd.Series]:
        """Boolean series: True where the row SATISFIES the rule's conditions.

        Returns None when the rule cannot be evaluated against this dataframe
        because one or more of its columns is absent. None means "not
        evaluated" and must never be treated as "passed" - a composite rule
        whose second column is missing from the export has not been checked,
        and saying otherwise would be a claim we cannot support.
        """
        missing = [c for c in rule.columns if c not in df.columns]
        if missing:
            return None

        # v54.0 - a duplicate rule is a MATCH-reporting type, so the rows it
        # "satisfies" are the rows it reports: the confirmed duplicates. The
        # unconfirmed ones are reached through duplicate_breakdown, because they
        # are a second number rather than a second half of this one.
        if rule.rule_type == RuleType.DUPLICATE:
            bd = self.duplicate_breakdown(df, rule)
            return None if bd is None else bd["confirmed"]

        masks: List[pd.Series] = []
        for cond in rule.conditions:
            other_col = cond.get("compare_to_column")
            m = self._evaluate_condition(
                df[cond["column"]], cond["operator"], cond["value"],
                other=df[other_col] if other_col else None,
                offset_days=cond.get("offset_days") or 0,
                offset_basis=cond.get("offset_basis") or "calendar",
            )
            masks.append(m.fillna(False).astype(bool))
        if not masks:
            return None

        # v41.0 - the grouping comes from rule._condition_groups(), which is
        # also what describe() prints. One source for precedence means the
        # sentence on screen and the rows in the count cannot disagree.
        #
        # A rule with no per-condition joins resolves every join to its
        # rule-level `match`, which collapses to a single AND run or a chain of
        # single-condition OR groups - the same two shapes this method produced
        # before v41.0, and therefore the same answer on every stored rule.
        combined: Optional[pd.Series] = None
        for group in rule._condition_groups():
            run: Optional[pd.Series] = None
            for i in group:
                run = masks[i] if run is None else (run & masks[i])
            combined = run if combined is None else (combined | run)
        return combined

    def reported_mask(
        self,
        df: pd.DataFrame,
        rule: DataQualityRule,
    ) -> Optional[pd.Series]:
        """v69.58 review (Prof Xavier) - a "matches pattern" rule is answered
        ONCE per dataframe: the run, the guardrails score and the catalog
        blend each ask, and each used to run the pattern again (three times
        the time, three chances to time out differently). The answer - a mask,
        or the RegexTimeout - is kept against this dataframe object for as long
        as it lives. Rules without a pattern are not cached."""
        if not any(c.get("operator") == RuleOperator.MATCHES_REGEX for c in (rule.conditions or [])):
            return self._reported_mask(df, rule)
        key = _rule_cache_key(rule)
        slot = _REGEX_MASKS.get(id(df))
        if slot is None or slot[0]() is not df:
            slot = (weakref.ref(df, lambda _r, i=id(df): _REGEX_MASKS.pop(i, None)), {})
            _REGEX_MASKS[id(df)] = slot
        if key in slot[1]:
            hit = slot[1][key]
            if hit is True:                     # it timed out before
                raise RegexTimeout()
            return None if hit is None else hit.copy()
        try:
            mask = self._reported_mask(df, rule)
        except RegexTimeout:
            slot[1][key] = True                 # remember the timeout, not the object
            raise
        slot[1][key] = mask
        return None if mask is None else mask.copy()

    def _reported_mask(
        self,
        df: pd.DataFrame,
        rule: DataQualityRule,
    ) -> Optional[pd.Series]:
        """Boolean series: True for the rows this rule actually reports.

        For a validation that is the rows that FAIL the conditions. For a flag
        or a definition it is the rows that MATCH them. Returns None when the
        rule cannot be evaluated.
        """
        sat = self.satisfied_mask(df, rule)
        if sat is None:
            return None
        reported = sat if rule.rule_type in _MATCH_REPORTING else ~sat
        gate = self._linked_gate(df, rule)
        return reported if gate is None else (reported & gate)

    @staticmethod
    def _linked_gate(df: pd.DataFrame, rule: DataQualityRule) -> Optional[pd.Series]:
        """v94.20 - True for the rows that found their match in every linked
        file this rule reads, or None when it reads no linked file. The
        unmatched rows are reported apart by the caller, never as a pass or a
        failure."""
        gate: Optional[pd.Series] = None
        for col in rule.columns:
            ref = parse_linked_ref(col)
            flag = linked_matched_column(ref[0]) if ref else None
            if flag and flag in df.columns:
                m = df[flag].astype(bool)
                gate = m if gate is None else (gate & m)
        return gate

    def missing_columns(self, df: pd.DataFrame, rule: DataQualityRule) -> List[str]:
        """Columns the rule needs that this dataframe does not have."""
        return [c for c in rule.columns if c not in df.columns]

    def value_mismatches(
        self,
        df: pd.DataFrame,
        rule: DataQualityRule,
    ) -> List[Dict[str, Any]]:
        """Conditions whose typed value never occurs in the column at all.

        v42.0. This exists because of the most dangerous failure this product
        can have: a rule that matches nothing renders as "Passed". The customer
        reads a clean result and concludes their data is fine, when what
        actually happened is that Gohvio never looked. Silence and safety are
        indistinguishable on screen, and only one of them is true.

        Three rules on the 31 Aug MQL demo file failed exactly this way. One
        compared a column to the literal string "mql_date" instead of to the
        column. One asked for lifecycle_stage == "MQL" against a file that
        spells it "Marketing Qualified Lead". One asked for "opportunity"
        against a file that spells it "Opportunity". Every one of them reported
        a clean pass on 200 rows of deliberately broken data.

        Case and whitespace are now handled in _text_equals, so this method is
        for what is left: a real typo, a value from a different system, or a
        stage the customer renamed last quarter. It reports the mismatch and,
        where the column holds something close, what they probably meant.

        Runs on every rule, not only on rules that matched nothing. A four
        condition rule can return rows while one of its conditions is dead, and
        that rule is under-reporting without any outward sign.
        """
        out: List[Dict[str, Any]] = []
        for cond in rule.conditions:
            if cond.get("compare_to_column"):
                continue                        # compares columns, not literals
            op = cond.get("operator")
            if op not in _LITERAL_VALUE_OPERATORS:
                continue
            col = cond.get("column")
            if col not in df.columns:
                continue                        # missing_columns already says so

            raw = cond.get("value")
            wanted = [v for v in (raw if isinstance(raw, list) else [raw])
                      if isinstance(v, str) and v.strip()]
            if not wanted:
                continue                        # numbers and blanks cannot be misspelt

            series = _linked_values_for(df).get(col)
            series = (df[col] if series is None else series).dropna()
            if series.empty:
                continue                        # an empty column is a different problem
            texts = series.astype(str).str.strip()
            present = set(texts.str.casefold())

            absent = [w for w in wanted if w.strip().casefold() not in present]
            if not absent:
                continue

            # Most common first, so the suggestion offered is the spelling the
            # file actually uses rather than a rare one-off.
            actual = [str(v) for v in texts.value_counts().index[:50]]
            for w in absent:
                out.append({
                    "column": col,
                    "value": w,
                    "operator": op.value if hasattr(op, "value") else str(op),
                    "did_you_mean": difflib.get_close_matches(w, actual, n=3, cutoff=0.6),
                    "column_values": actual[:8],
                })
        return out

    def column_reference_mistakes(
        self,
        df: pd.DataFrame,
        rule: DataQualityRule,
    ) -> List[Dict[str, Any]]:
        """Conditions that compare a column against the NAME of another column.

        v46.0. The other half of the failure `value_mismatches` was written for.
        That method only inspects operators whose value is a literal the
        customer typed - equals, not equals, in, not in. It never looks at
        <, >, <=, >=, and that is exactly where this mistake lands.

        The rule builder has two separate boxes: a value box and a "compare to
        column" picker. Type `mql_date` into the value box and the condition is
        stored as `last_activity_date <= "mql_date"` with `compare_to_column`
        empty. The engine then does what it was told: `_as_date_scalar`
        rejects "mql_date" because it holds no digits, execution falls to the
        numeric branch, `pd.to_numeric("mql_date")` is NaN, the date column
        coerces to NaN, and NaN compares False to every row.

        Zero violations, and zero renders as "Passed".

        This is not a typo and it is not ambiguous. Nobody compares a date to
        the literal text "mql_date". If the typed value is the name of a column
        in the file, the author meant the column.

        The mistake is REPORTED, never silently corrected. Promoting the value
        to `compare_to_column` on the customer's behalf would change which rows
        their rule catches without telling them, which is the same sin as the
        silent zero wearing a helpful face.

        Found on Emily's saved `mqls_with_30days_past_activity` rule, 2 Sep
        2026. As stored it flagged 0 of 200 rows; with the picker set correctly
        the identical rule flags 58 rows carrying $929,000.
        """
        out: List[Dict[str, Any]] = []
        by_fold = {}
        for c in df.columns:
            by_fold.setdefault(str(c).strip().casefold(), str(c))

        for cond in rule.conditions:
            if cond.get("compare_to_column"):
                continue                        # already pointed at a column
            op = cond.get("operator")
            if op not in _ORDERED_OPERATORS:
                # equals / in / not in are covered by value_mismatches, which
                # gives a better message for those. No double-reporting.
                continue
            col = cond.get("column")
            if col not in df.columns:
                continue                        # missing_columns already says so

            raw = cond.get("value")
            if not isinstance(raw, str) or not raw.strip():
                continue                        # a number is a number

            hit = by_fold.get(raw.strip().casefold())
            if hit is None or hit == col:
                continue

            out.append({
                "column": col,
                "value": raw,
                "operator": op.value if hasattr(op, "value") else str(op),
                "meant_column": hit,
            })
        return out

    def execute_rule(
        self,
        df: pd.DataFrame,
        rule: DataQualityRule
    ) -> Dict[str, Any]:
        """
        Execute a single rule against a dataframe.

        Args:
            df: DataFrame to check
            rule: Rule to execute

        Returns:
            Dict with violation details
        """
        if not rule.enabled:
            return {
                'rule_id': rule.rule_id,
                'rule_name': rule.name,
                'column': rule.column,
                'columns': rule.columns,
                'evaluated': False,
                'passed': True,
                'violations': 0,
                'match_count': None,
                'violation_indices': [],
                'severity': rule.severity.value,
                'rule_type': rule.rule_type.value,
                'match': rule.match.value,
                'logic': rule.describe(),
                'message': f"{rule.name}: disabled",
            }

        # v69.58 - a "matches pattern" rule that runs out of time on this file
        # is not evaluated, and says so. Never a silent pass.
        try:
            reported = self.reported_mask(df, rule)
        except RegexTimeout as e:
            return {
                'rule_id': rule.rule_id,
                'rule_name': rule.name,
                'column': rule.column,
                'columns': rule.columns,
                'evaluated': False,
                'passed': True,
                'violations': 0,
                'match_count': None,
                'violation_indices': [],
                'severity': rule.severity.value,
                'rule_type': rule.rule_type.value,
                'match': rule.match.value,
                'logic': rule.describe(),
                'message': f"{rule.name}: not evaluated - {e}",
            }
        if reported is None:
            missing = self.missing_columns(df, rule)
            # Not evaluated. `passed` stays True so nothing downstream starts
            # reporting a failure, but `evaluated: False` and the named missing
            # columns are what callers should key off - see _guardrails_score_
            # payload, which excludes these from the score entirely.
            return {
                'rule_id': rule.rule_id,
                'rule_name': rule.name,
                'column': rule.column,
                'columns': rule.columns,
                'evaluated': False,
                'passed': True,
                'violations': 0,
                'match_count': None,
                'violation_indices': [],
                'severity': rule.severity.value,
                'rule_type': rule.rule_type.value,
                'match': rule.match.value,
                'logic': rule.describe(),
                'missing_columns': missing,
                'message': (
                    # v94.20 (Dr Strange) - "[HR.xlsx] Status" is missing because
                    # that file is not linked, not because it lacks the column.
                    f"{rule.name}: not evaluated - "
                    + (f"{', '.join(sorted({parse_linked_ref(c)[0] for c in missing}))} "
                       f"is not linked to this file yet"
                       if missing and all(parse_linked_ref(c) and linked_matched_column(parse_linked_ref(c)[0])
                              not in df.columns for c in missing) else
                       f"this dataset has no {', '.join(missing)} column"
                       + ("s" if len(missing) > 1 else ""))
                ),
            }

        # v94.20 (Prof Xavier) - a rule reading a linked file where no row
        # found its match checked nothing. Not evaluated, never "Passed".
        gate = self._linked_gate(df, rule)
        if gate is not None and not bool(gate.any()):
            files = []
            for c in rule.columns:
                ref = parse_linked_ref(c)
                if ref and linked_matched_column(ref[0]) in df.columns and ref[0] not in files:
                    files.append(ref[0])
            return {
                'rule_id': rule.rule_id,
                'rule_name': rule.name,
                'column': rule.column,
                'columns': rule.columns,
                'evaluated': False,
                'passed': True,
                'violations': 0,
                'match_count': None,
                'violation_indices': [],
                'severity': rule.severity.value,
                'rule_type': rule.rule_type.value,
                'match': rule.match.value,
                'logic': rule.describe(),
                'message': (f"{rule.name}: not evaluated - no row found its match in "
                            f"{', '.join(files)}. Check the link uses the right columns."),
            }

        violation_indices = df[reported].index.tolist()
        violation_count = len(violation_indices)

        # Auto-fix if enabled. Composite rules do not auto-fix: there is no
        # single column to correct, so there is no defensible fix action.
        df_fixed = df.copy()
        if rule.auto_fix and rule.fix_action and violation_count > 0 and not rule.is_composite:
            df_fixed = rule.fix_action(df_fixed, violation_indices)

        rule.violation_count = violation_count
        is_definition = rule.rule_type == RuleType.DEFINITION

        # v54.0 - the duplicate rule's second number. `violations` above is the
        # confirmed count; this is the name matches nothing could verify. It is
        # carried separately all the way to the screen.
        dup_extra: Dict[str, Any] = {}
        if rule.rule_type == RuleType.DUPLICATE:
            bd = self.duplicate_breakdown(df, rule)
            if bd is not None:
                unconf_idx = df.index[bd["unconfirmed"]].tolist()
                dup_extra = {
                    'duplicate_groups': bd["groups"],
                    'redundant_count': int(len(bd["redundant"])),
                    'redundant_indices': list(bd["redundant"])[:100],
                    'unconfirmed_count': len(unconf_idx),
                    'unconfirmed_indices': unconf_idx[:100],
                    'corroborated_by': bd["corroborated_by"],
                    'key_columns': list(rule.key_columns),
                    # Named so the UI can say WHY nothing could be confirmed
                    # rather than leaving the customer to guess.
                    'missing_corroborators': [
                        c["column"] for c in rule.corroborators
                        if c["column"] not in df.columns
                    ],
                }
                # v54.0 - the silent zero, in its duplicate-rule form. A rule
                # that confirmed nothing because it had nothing to confirm
                # against has not passed, and a rule whose corroborator columns
                # are missing from the export cannot support its own number
                # either. Both set `trustworthy: False`, which is what the UI's
                # RULE_SUSPECT helper (v46.0) already keys off to withhold the
                # pass badge. Ordinary blank data on a few rows does not: the
                # rule ran, it confirmed what it could, and the second number
                # says the rest out loud.
                dup_extra['duplicate_unverifiable'] = bool(
                    dup_extra['missing_corroborators']
                    or (dup_extra['unconfirmed_count'] and not violation_count)
                )

        # v42.0 - a value the customer typed that is nowhere in the column.
        # Checked before the message is written, because a rule with a dead
        # condition must never be allowed to print the word "Passed".
        mismatches = self.value_mismatches(df, rule)

        # v46.0 - a condition comparing a column to the NAME of another column.
        # Checked first: it is a certainty, not an inference, and its fix is a
        # different one (use the picker, not retype the value).
        col_refs = self.column_reference_mistakes(df, rule)

        if col_refs:
            r = col_refs[0]
            more = (f" ({len(col_refs) - 1} other condition"
                    f"{'' if len(col_refs) == 2 else 's'} too.)"
                    if len(col_refs) > 1 else "")
            message = (
                f'{rule.name}: check this rule - "{r["value"]}" is a column in '
                f'this file, not a value. This condition compares '
                f'{r["column"]} against the text "{r["value"]}", which is never '
                f'true, so it matched nothing. Choose {r["meant_column"]} in '
                f'the "compare to column" box instead of typing it as the '
                f'value.{more}'
            )
        elif mismatches:
            m = mismatches[0]
            hint = (f' Did you mean "{m["did_you_mean"][0]}"?'
                    if m["did_you_mean"] else
                    f' {m["column"]} contains: {", ".join(m["column_values"][:4])}.')
            more = (f" ({len(mismatches) - 1} other condition"
                    f"{'' if len(mismatches) == 2 else 's'} too.)"
                    if len(mismatches) > 1 else "")
            message = (f'{rule.name}: check this rule - "{m["value"]}" never '
                       f'appears in {m["column"]}, so that condition matched '
                       f'nothing.{hint}{more}')
        elif is_definition:
            message = f"{rule.name}: {violation_count} match this definition"
        elif rule.rule_type == RuleType.DUPLICATE:
            g = dup_extra.get('duplicate_groups', 0)
            unconf = dup_extra.get('unconfirmed_count', 0)
            if violation_count:
                message = (
                    f"{rule.name}: {violation_count} record(s) across {g} "
                    f"duplicate group(s); {dup_extra.get('redundant_count', 0)} "
                    f"are redundant copies"
                )
            elif unconf:
                # Never the word "Passed" here. Nothing was confirmed because
                # nothing could be checked, which is a different statement from
                # "this file has no duplicates" and must not read like one.
                message = f"{rule.name}: no duplicates confirmed"
            else:
                message = f"{rule.name}: Passed"
            if unconf:
                # Appended to BOTH the passed and failed sentence. A rule that
                # confirmed nothing but could not check anything either has not
                # passed, and must not be allowed to print the word alone.
                missing = dup_extra.get('missing_corroborators') or []
                why = (f" - {', '.join(missing)} not in this file"
                       if missing else " - nothing to confirm them against")
                message += (
                    f". {unconf} further name match(es) could not be "
                    f"confirmed{why}"
                )
        elif violation_count > 0:
            message = f"{rule.name}: {violation_count} violation(s)"
        else:
            message = f"{rule.name}: Passed"

        # v69.58 review (Dr Strange B1) - "contains" became literal text in
        # v69.58. A saved value with a pattern character in it ("Acme|Globex")
        # used to mean "any of these" and now means that exact text, so the
        # result says so instead of quietly passing. Stored rules are not
        # migrated: that is Emily's call.
        # v69.58 re-review (Dr Strange): only when that exact text is found in
        # NO row - a value that does match is doing what it says - and the
        # failed-record count stays in the message.
        literal_check = False
        for c in (rule.conditions or []):
            val = str(c.get("value") or "")
            if (c.get("operator") in (RuleOperator.CONTAINS, RuleOperator.NOT_CONTAINS)
                    and any(ch in val for ch in LITERAL_CONTAINS_META)
                    and c.get("column") in df.columns):
                hits = df[c["column"]].astype(str).str.contains(val, case=False, na=False, regex=False)
                if not bool(hits.any()):
                    literal_check = True
                    break
        if literal_check:
            message = f"{rule.name}: {violation_count} violation(s). {LITERAL_CONTAINS_NOTE}"

        return {
            'rule_id': rule.rule_id,
            'rule_name': rule.name,
            'column': rule.column,
            'columns': rule.columns,
            'evaluated': True,
            # A definition never "fails" - it answers. Reporting 14 customers
            # as 14 failures is the bug this field exists to end.
            'passed': True if is_definition else violation_count == 0,
            'violations': violation_count,
            'match_count': violation_count if rule.rule_type in _MATCH_REPORTING else None,
            # v61.56 - raised from 100 to the shared ROW_LIST_CAP so the
            # guardrail card can list every failing Excel row, not a sample.
            'violation_indices': violation_indices[:_ROW_LIST_CAP],
            'severity': rule.severity.value,
            'rule_type': rule.rule_type.value,
            'match': rule.match.value,
            'logic': rule.describe(),
            'auto_fixed': rule.auto_fix and violation_count > 0 and not rule.is_composite,
            # v42.0 - conditions whose typed value is nowhere in the column.
            # Empty on a healthy rule. Non-empty means this rule is looking for
            # something that does not exist, and its count cannot be trusted.
            'value_mismatches': mismatches,
            # v46.0 - conditions comparing a column to another column's NAME.
            # Empty on a healthy rule. Non-empty means the rule is comparing a
            # date or a number against a piece of text and can only ever
            # report zero.
            'column_reference_mistakes': col_refs,
            'trustworthy': (
                not mismatches and not col_refs and not literal_check
                and not dup_extra.get('duplicate_unverifiable')
            ),
            'literal_contains_check': literal_check,
            'message': message,
            **dup_extra,
        }

    def execute_all_rules(self, df: pd.DataFrame) -> Dict[str, Any]:
        """
        Execute all rules against a dataframe.

        Args:
            df: DataFrame to check

        Returns:
            Dict with comprehensive rule execution results
        """
        results = {
            'timestamp': datetime.utcnow().isoformat(),
            'total_rules': len(self.rules),
            'enabled_rules': sum(1 for r in self.rules.values() if r.enabled),
            'passed': 0,
            'failed': 0,
            'not_evaluated': 0,
            # v42.0 - rules that ran but cannot be believed, because at least
            # one condition looks for a value that is nowhere in its column.
            # Kept apart from `passed` deliberately. Counting them as passes is
            # precisely how a broken rule gets reported as a clean bill of
            # health, which is the failure this release exists to close.
            'needs_attention': 0,
            'untrustworthy_rules': [],
            'total_violations': 0,
            'rule_results': [],
            'critical_violations': [],
            'warning_violations': [],
            # v37.06 - definitions answer a question, they do not fail. Kept
            # apart from pass/fail so a Customer definition returning 14 never
            # reads as 14 problems.
            'definitions': [],
        }

        for rule in self.rules.values():
            rule_result = self.execute_rule(df, rule)
            results['rule_results'].append(rule_result)

            if not rule_result.get('evaluated', True):
                results['not_evaluated'] += 1
                continue

            # v42.0 - checked before pass/fail and before the definition
            # branch, because a dead condition invalidates any of those
            # answers equally. A definition that matches nothing because the
            # word is misspelt is as misleading as a validation that does.
            if rule_result.get('value_mismatches'):
                results['needs_attention'] += 1
                results['untrustworthy_rules'].append({
                    'rule_id': rule.rule_id,
                    'rule_name': rule.name,
                    'message': rule_result['message'],
                    'value_mismatches': rule_result['value_mismatches'],
                })
                continue

            if rule.rule_type == RuleType.DEFINITION:
                results['definitions'].append({
                    'rule_id': rule.rule_id,
                    'rule_name': rule.name,
                    'logic': rule_result['logic'],
                    'match_count': rule_result['match_count'],
                })
                continue

            if rule_result['passed']:
                results['passed'] += 1
            else:
                results['failed'] += 1
                results['total_violations'] += rule_result['violations']

                violation_entry = {
                    'rule_id': rule.rule_id,
                    'rule_name': rule.name,
                    'column': rule.column,
                    'columns': rule.columns,
                    'logic': rule_result['logic'],
                    'violations': rule_result['violations'],
                    'severity': rule.severity.value,
                }

                if rule.severity == RuleSeverity.CRITICAL:
                    results['critical_violations'].append(violation_entry)
                elif rule.severity == RuleSeverity.WARNING:
                    results['warning_violations'].append(violation_entry)

        results['has_critical_violations'] = len(results['critical_violations']) > 0

        self.execution_history.append(results)

        return results

    def get_execution_history(self, limit: int = 10) -> List[Dict]:
        """Get recent rule execution history."""
        return self.execution_history[-limit:]
