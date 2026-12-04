"""
Where two uploaded files disagree
=================================

v86.03. Emily, 26 Oct 2026: "build the capability to upload more than one file
where we can a) identify discrepancies in the files based on guardrails b)
connect the dots and tell a story of what's broken, against the guardrails,
and implications."

This module is the half that finds the discrepancies. It is pure pandas: no
model call, no randomness, no network. The same files give the same answer,
every time, and every number in the answer traces to a row in a file. Lumi
only ever writes the story FROM this output; she never computes a figure.

WHAT IT DOES
------------
1. Picks the record key the files share (a deal id, an email, a domain, a
   deal or company name), by header name only. A key is used only if it is
   present and at least 90% unique in both files, so a column of "Yes/No"
   never becomes the join.
2. Matches records on that key (trimmed, case-folded) and lists:
     - records in one file and not the other, with the money on them;
     - fields both files hold (same header, or a known synonym such as
       "Deal Stage" / "Stage") whose values disagree, with the rows.
3. Money gaps are summed per field, record by record, and never invented.
   A field with no numbers in it has no dollar figure.

No severity is assigned here. A cross-file disagreement says the two files
cannot both be right; it does not say which one is wrong, so the Business
Risk Score's Confidence dimension cannot be scored honestly. The screen shows
the dollars and the rows, never a tier.

The first file is the baseline. Every added file is compared to it. The tabs
of one workbook are not files and are never compared with each other.

PUBLIC API (v117.03)
--------------------
Other code, including the open-source lumi-mcp server that mirrors this file,
calls only these names. Names that start with an underscore are internal and
may change without notice.

  compare_pair(name_a, a, name_b, b, sample_rows=SAMPLE_ROWS)
  reconcile(baseline, others, sample_rows=SAMPLE_ROWS)
  story_facts(recon, per_file)
  pick_key(a, b)
  norm_header(col)          header -> 'deal_stage'
  norm_value(v)             cell -> trimmed, case-folded text, or None
  to_number(v)              cell -> float, or None
  key_values(series)        column -> its non-blank normalised keys, in order
  index_by_key(df, col)     -> ({key: first index label}, repeated rows)
  sheet_row(df, idx)        index label -> spreadsheet row number, or None
  date_format(series)       column -> "iso" | "dmy" | "mdy" | "ambiguous"
  to_date(v, fmt)           cell -> "YYYY-MM-DD", or None
  date_series(series, fmt)  column -> {index label: "YYYY-MM-DD" or None}

  Constants: SAMPLE_ROWS, MAX_SAMPLE_ROWS, MAX_FILES, KEY_MIN_UNIQUE,
  KEY_MIN_OVERLAP, MONEY_TOLERANCE, MAX_CELL_PAIRS.

`sample_rows` is how many example rows each discrepancy lists. It changes the
examples only: every count, total and dollar gap is computed over all rows,
whatever it is set to. The default (SAMPLE_ROWS, 20) is what the app uses;
it must be a whole number from 0 to MAX_SAMPLE_ROWS.
"""

from __future__ import annotations

import operator
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

import pandas as pd

from gohvio_core.guardrails import risk_score as _rs

# Up to this many files in one session. Each one is already capped at the
# upload ceilings (25 MB, 200,000 rows, 500 columns).
MAX_FILES = 5
# How many example rows a discrepancy carries. The count is always the full count.
SAMPLE_ROWS = 20
# The most example rows a caller may ask for with sample_rows. A bound on the
# size of the answer, not on what is counted (v117.03).
MAX_SAMPLE_ROWS = 10_000
# A key column must be at least this unique (non-blank values) in BOTH files.
KEY_MIN_UNIQUE = 0.9
# ...and at least this share of the smaller file's keys must appear in the
# other file. Two systems that both number records 1..N overlap on every
# value and share no records; one shared value is not enough (Prof Xavier).
KEY_MIN_OVERLAP = 0.5
# Two amounts that differ by less than this are the same amount (rounding).
MONEY_TOLERANCE = 0.5
# Work ceiling for one comparison: matched records x fields compared. Past it
# the pair is not compared at all and the screen says so. Never sampled: a
# sample would change the denominator without saying so (Hulk, 26 Oct 2026).
MAX_CELL_PAIRS = 2_000_000

# Candidate record keys, best first. Normalised header names.
KEY_CANDIDATES: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("record ID", ("record_id", "hs_object_id", "object_id", "id", "crm_id")),
    ("deal ID", ("deal_id", "opportunity_id", "opp_id", "dealid", "opportunityid")),
    ("account ID", ("account_id", "company_id", "accountid", "companyid")),
    ("contact ID", ("contact_id", "lead_id", "contactid", "leadid")),
    ("email", ("email", "email_address", "primary_email", "work_email", "contact_email")),
    ("domain", ("domain", "company_domain", "company_domain_name", "website", "email_domain")),
    ("deal name", ("deal_name", "opportunity_name", "opp_name", "dealname")),
    ("company name", ("company", "company_name", "account_name", "account", "organization")),
)

# Fields that mean the same thing under different headers.
FIELD_SYNONYMS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (
    ("Amount", ("amount", "deal_amount", "opportunity_amount", "amount_usd", "deal_value")),
    ("Stage", ("stage", "deal_stage", "opportunity_stage", "stage_name", "dealstage")),
    ("Close date", ("close_date", "closedate", "expected_close_date", "close")),
    ("Owner", ("owner", "deal_owner", "opportunity_owner", "owner_name", "hubspot_owner")),
    ("Forecast category", ("forecast_category", "forecastcategory", "forecast_category_name")),
    ("Probability", ("probability", "deal_probability", "win_probability")),
    ("Lifecycle stage", ("lifecycle_stage", "lifecyclestage")),
    ("Lead source", ("lead_source", "leadsource", "original_source")),
)


def norm_header(col: Any) -> str:
    """'Deal Stage ' -> 'deal_stage'. Same rule for every file."""
    s = re.sub(r"[^0-9a-z]+", "_", str(col).strip().lower())
    return s.strip("_")


def norm_value(v: Any) -> Optional[str]:
    """A cell, compared as text: trimmed, case-folded, blanks are None."""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    s = str(v).strip()
    if not s or s.lower() in ("nan", "none", "null"):
        return None
    # 1500.0 and 1500 are the same value when both are whole numbers.
    if re.fullmatch(r"-?\d+\.0+", s):
        s = s.split(".")[0]
    return s.casefold()


def to_number(v: Any) -> Optional[float]:
    """A cell as a number, or None. Commas, currency signs and spaces are
    ignored ("$1,500" -> 1500.0); blanks and text are None, never 0."""
    if v is None:
        return None
    try:
        if pd.isna(v):
            return None
    except (TypeError, ValueError):
        pass
    if isinstance(v, (int, float)):
        return float(v)
    s = re.sub(r"[,$£€\s]", "", str(v))
    try:
        return float(s)
    except ValueError:
        return None


_SLASH_DATE = re.compile(r"^\s*(\d{1,2})[/.-](\d{1,2})[/.-](\d{2,4})")


def date_format(series: pd.Series) -> str:
    """How one column writes its dates: "iso", "dmy", "mdy" or "ambiguous".

    Decided once per column, never per cell. Per cell, 01/02/2026 read as
    2 January and 13/02/2026 as 13 February, so a UK file compared with an ISO
    one reported disagreements that were not there (Prof Xavier).
    """
    first_big = second_big = slash = False
    for v in series:
        if norm_value(v) is None or not isinstance(v, str):
            continue
        m = _SLASH_DATE.match(v)
        if not m:
            continue
        slash = True
        first_big |= int(m.group(1)) > 12
        second_big |= int(m.group(2)) > 12
    if not slash:
        return "iso"
    if first_big and not second_big:
        return "dmy"
    if second_big and not first_big:
        return "mdy"
    return "ambiguous"


def to_date(v: Any, fmt: str = "iso") -> Optional[str]:
    """ISO date (YYYY-MM-DD), or None when the cell is not a date."""
    if norm_value(v) is None:
        return None
    # dayfirst only for the slash-written cells: an ISO cell in a day-first
    # column is still year-month-day (Prof Xavier).
    dayfirst = fmt == "dmy" and isinstance(v, str) and bool(_SLASH_DATE.match(v))
    try:
        ts = pd.to_datetime(v, errors="coerce", dayfirst=dayfirst)
    except Exception:
        return None
    if ts is None or pd.isna(ts):
        return None
    return ts.strftime("%Y-%m-%d")


def date_series(series: pd.Series, fmt: str) -> Dict[Any, Optional[str]]:
    """{index label: ISO date or None} for a whole column, parsed in two
    vectorised calls instead of one call per cell, which cost about 45x a
    text comparison and broke the work ceiling (Hulk). Slash-written cells
    follow the column's format; every other cell (ISO, a real datetime) is
    parsed as it is. Same rule as to_date, one column at a time."""
    vals = series.astype(object)
    is_slash = vals.map(lambda v: isinstance(v, str) and bool(_SLASH_DATE.match(v)))
    blank = vals.map(lambda v: norm_value(v) is None)
    out = pd.Series([None] * len(vals), index=vals.index, dtype=object)
    def _parse(sub: pd.Series, dayfirst: bool) -> None:
        try:
            parsed = pd.to_datetime(sub, errors="coerce", dayfirst=dayfirst, format="mixed")
        except Exception:
            parsed = None
        if parsed is not None and pd.api.types.is_datetime64_any_dtype(parsed):
            out[sub.index] = parsed.dt.strftime("%Y-%m-%d")
        else:
            # Cells with and without a timezone in one column come back as
            # objects, not datetimes. The per-cell parser handles them (Prof
            # Xavier). Never utc=True: that can move a calendar date by a day.
            out[sub.index] = sub.map(lambda v: to_date(v, fmt))
    sl = vals[is_slash & ~blank]
    if len(sl):
        _parse(sl, fmt == "dmy")
    other = vals[~is_slash & ~blank]
    if len(other):
        _parse(other, False)
    return {k: (None if (v is None or (isinstance(v, float) and pd.isna(v))) else v)
            for k, v in out.items()}


def _canonical_fields(df: pd.DataFrame) -> Dict[str, str]:
    """{canonical field label: real column} for one file.

    A header that matches a synonym group takes that group's label; any other
    header keeps its own normalised name, so two files that both say
    "Region" are compared on it too.
    """
    out: Dict[str, str] = {}
    for col in df.columns:
        n = norm_header(col)
        if not n:
            continue
        label = None
        for lab, names in FIELD_SYNONYMS:
            if n in names:
                label = lab
                break
        label = label or n
        out.setdefault(label, col)
    return out


def _find_column(df: pd.DataFrame, names: Sequence[str]) -> Optional[str]:
    for col in df.columns:
        if norm_header(col) in names:
            return col
    return None


def key_values(series: pd.Series) -> List[str]:
    """Every non-blank value of a key column, normalised by norm_value, in
    row order. Repeats are kept, so callers can count them."""
    return [x for x in (norm_value(v) for v in series) if x is not None]


def pick_key(a: pd.DataFrame, b: pd.DataFrame) -> Optional[Dict[str, Any]]:
    """The shared record key, or None. Best first, by header name, and only a
    key whose values actually overlap: "Record ID" 1-3 and "ID" INV-1-3 share
    a header group and no records, and joining on them reported every record
    as missing from files that agreed (Prof Xavier)."""
    for label, names in KEY_CANDIDATES:
        ca, cb = _find_column(a, names), _find_column(b, names)
        if ca is None or cb is None:
            continue
        ka, kb = key_values(a[ca]), key_values(b[cb])
        if not ka or not kb:
            continue
        ua, ub = len(set(ka)) / len(ka), len(set(kb)) / len(kb)
        if ua < KEY_MIN_UNIQUE or ub < KEY_MIN_UNIQUE:
            continue
        sa, sb = set(ka), set(kb)
        if len(sa & sb) < KEY_MIN_OVERLAP * min(len(sa), len(sb)):
            continue
        return {"label": label, "column_a": str(ca), "column_b": str(cb),
                "unique_a": round(ua, 3), "unique_b": round(ub, 3)}
    return None


def sheet_row(df: pd.DataFrame, idx: Any) -> Optional[int]:
    """The spreadsheet row a customer would see for index label `idx`, or
    None when the frame cannot vouch for its row numbers (see
    risk_score.sheet_offset_for): a wrong row number is worse than none."""
    off = _rs.sheet_offset_for(df)
    if off is None:
        return None
    try:
        return int(idx) + off
    except (TypeError, ValueError):
        return None


def index_by_key(df: pd.DataFrame, col: str) -> Tuple[Dict[str, Any], int]:
    """({normalised key: first index label}, rows that repeat a key).
    A repeated key's later rows are not compared; how many there are is
    returned so the screen can say so."""
    out: Dict[str, Any] = {}
    repeats = 0
    for idx, v in df[col].items():
        k = norm_value(v)
        if k is None:
            continue
        if k in out:
            repeats += 1
        else:
            out[k] = idx
    return out, repeats


def _money_on(df: pd.DataFrame, money_col: Optional[str], idxs: Sequence[Any]) -> Optional[float]:
    if not money_col or not idxs:
        return None
    total, seen = 0.0, False
    for i in idxs:
        n = to_number(df.at[i, money_col])
        if n is not None:
            total += n
            seen = True
    return total if seen else None


def _display(v: Any) -> Optional[str]:
    if norm_value(v) is None:
        return None
    t = str(v).strip()
    # pandas reads a column with a blank in it as floats: 90000.0 is 90000.
    return t.split(".")[0] if re.fullmatch(r"-?\d+\.0+", t) else t


def _check_sample_rows(sample_rows: Any) -> int:
    """sample_rows must be a whole number from 0 to MAX_SAMPLE_ROWS. Anything
    else is refused, never clamped, so a caller never gets fewer examples
    than it asked for without being told."""
    # operator.index takes int and numpy integers, refuses floats and text.
    if isinstance(sample_rows, bool):
        raise TypeError("sample_rows must be a whole number, not bool")
    try:
        sample_rows = operator.index(sample_rows)
    except TypeError:
        raise TypeError(f"sample_rows must be a whole number, not {type(sample_rows).__name__}") from None
    if not 0 <= sample_rows <= MAX_SAMPLE_ROWS:
        raise ValueError(f"sample_rows must be from 0 to {MAX_SAMPLE_ROWS:,}, not {sample_rows:,}")
    return sample_rows


def compare_pair(name_a: str, a: pd.DataFrame, name_b: str, b: pd.DataFrame,
                 sample_rows: int = SAMPLE_ROWS) -> Dict[str, Any]:
    """Every disagreement between file A (the baseline) and file B.

    Each "sample" list holds at most `sample_rows` examples; the counts and
    dollar figures beside it always cover every row."""
    sample_rows = _check_sample_rows(sample_rows)
    key = pick_key(a, b)
    out: Dict[str, Any] = {"file_a": name_a, "file_b": name_b,
                           "rows_a": int(len(a)), "rows_b": int(len(b)),
                           "key": key, "only_in_a": None, "only_in_b": None,
                           "field_mismatches": [], "fields_compared": [],
                           "fields_skipped": [], "repeats_a": 0, "repeats_b": 0,
                           "matched": 0}
    if key is None:
        out["no_key_reason"] = (
            "they share no records on any column Gohvio can match on (a record ID, "
            "deal ID, email, domain, deal name or company name). They may use "
            "different IDs. Add a shared ID to both files and upload again.")
        return out

    ka, kb = key["column_a"], key["column_b"]
    (ia, ra), (ib, rb) = index_by_key(a, ka), index_by_key(b, kb)
    out["repeats_a"], out["repeats_b"] = ra, rb
    money_a = (_rs.find_money_columns(a) or [None])[0]
    money_b = (_rs.find_money_columns(b) or [None])[0]

    def _only(src_name, src, src_key, src_idx, other_idx, money_col):
        keys = sorted(k for k in src_idx if k not in other_idx)
        idxs = [src_idx[k] for k in keys]
        dollars = _money_on(src, money_col, idxs)
        return {
            "file": src_name,
            "records": len(keys),
            "dollars": dollars,
            "dollars_display": _rs.format_money(dollars) if dollars is not None else None,
            "money_field": str(money_col) if money_col else None,
            "sample": [{"key": str(src.at[i, src_key]), "row": sheet_row(src, i)}
                       for i in idxs[:sample_rows]],
        }

    out["only_in_a"] = _only(name_a, a, ka, ia, ib, money_a)
    out["only_in_b"] = _only(name_b, b, kb, ib, ia, money_b)
    matched_keys = sorted(k for k in ia if k in ib)
    out["matched"] = len(matched_keys)

    fa, fb = _canonical_fields(a), _canonical_fields(b)
    key_norms = {norm_header(ka), norm_header(kb)}
    shared = [lab for lab in fa if lab in fb
              and norm_header(fa[lab]) not in key_norms
              and norm_header(fb[lab]) not in key_norms]

    if len(matched_keys) * max(len(shared), 1) > MAX_CELL_PAIRS:
        out["too_large"] = True
        out["too_large_reason"] = (
            f"{len(matched_keys):,} matched records across {len(shared)} shared fields is "
            "more than Gohvio compares on screen. Nothing was sampled; split the "
            "files (for example by quarter) and compare again.")
        return out

    money_cols_a, money_cols_b = set(_rs.find_money_columns(a)), set(_rs.find_money_columns(b))
    for lab in shared:
        col_a, col_b = fa[lab], fb[lab]
        is_money = lab == "Amount" or (col_a in money_cols_a and col_b in money_cols_b)
        is_date = (lab == "Close date") or ("date" in norm_header(col_a)
                                            and "date" in norm_header(col_b))
        if is_date:
            fmt_a, fmt_b = date_format(a[col_a]), date_format(b[col_b])
            if "ambiguous" in (fmt_a, fmt_b):
                out["fields_skipped"].append({"field": lab, "reason": (
                    "its dates could be day-first or month-first, so they were not "
                    "compared")})
                continue
            dates_a, dates_b = date_series(a[col_a], fmt_a), date_series(b[col_b], fmt_b)
        compared = 0
        diffs: List[Tuple[str, Any, Any]] = []
        gap = 0.0
        for k in matched_keys:
            va, vb = a.at[ia[k], col_a], b.at[ib[k], col_b]
            if is_money:
                na, nb = to_number(va), to_number(vb)
                if na is None and nb is None:
                    continue
                compared += 1
                if na is None or nb is None or abs(na - nb) > MONEY_TOLERANCE:
                    gap += abs((na or 0.0) - (nb or 0.0))
                    diffs.append((k, va, vb))
            elif is_date:
                da, db = dates_a.get(ia[k]), dates_b.get(ib[k])
                if da is None and db is None:
                    continue
                compared += 1
                if da != db:
                    diffs.append((k, va, vb))
            else:
                sa, sb = norm_value(va), norm_value(vb)
                if sa is None and sb is None:
                    continue
                compared += 1
                if sa != sb:
                    diffs.append((k, va, vb))
        out["fields_compared"].append({"field": lab, "compared": compared})
        if not diffs:
            continue
        out["field_mismatches"].append({
            "field": lab,
            "column_a": str(col_a), "column_b": str(col_b),
            "records": len(diffs), "compared": compared,
            "is_money": bool(is_money),
            "dollar_gap": round(gap, 2) if is_money else None,
            "dollar_gap_display": _rs.format_money(gap) if is_money else None,
            "sample": [{"key": str(a.at[ia[k], ka]),
                        "value_a": _display(va), "value_b": _display(vb),
                        "row_a": sheet_row(a, ia[k]), "row_b": sheet_row(b, ib[k])}
                       for k, va, vb in diffs[:sample_rows]],
        })
    # Money first, then the most records. Never by name.
    out["field_mismatches"].sort(key=lambda m: (-(m["dollar_gap"] or 0), -m["records"], m["field"]))
    return out


def reconcile(baseline: Tuple[str, pd.DataFrame],
              others: Sequence[Tuple[str, pd.DataFrame]],
              sample_rows: int = SAMPLE_ROWS) -> Dict[str, Any]:
    """Compare each of `others` to the baseline. Same files, same answer.
    `sample_rows` is passed to every compare_pair."""
    base_name, base = baseline
    sample_rows = _check_sample_rows(sample_rows)
    pairs = [compare_pair(base_name, base, n, d, sample_rows) for n, d in others]
    return {"baseline": base_name, "pairs": pairs}


def _plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def story_facts(recon: Dict[str, Any], per_file: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The story, as facts in the order an exec reads them.

    Each fact is one sentence built from numbers already computed above or by
    the guardrail scan (`per_file`: {file, coverage, findings}). Warnings come
    first, so a cap on the list can never drop "this was not checked": silence
    there would read as a pass. Then money, largest first.
    """
    facts: List[Dict[str, Any]] = []
    keyed = {p["file_b"] for p in recon.get("pairs") or [] if p.get("key")}
    for p in recon.get("pairs") or []:
        a, b = p["file_a"], p["file_b"]
        if not p.get("key"):
            facts.append({"kind": "no_key", "tone": "warn", "text":
                          f"{a} and {b} could not be matched: {p.get('no_key_reason')}"})
            continue
        if p.get("too_large"):
            facts.append({"kind": "too_large", "tone": "warn", "text":
                          f"{a} and {b} were not compared: {p['too_large_reason']}"})
            continue
        for side, f in (("repeats_a", a), ("repeats_b", b)):
            if p.get(side):
                facts.append({"kind": "repeats", "tone": "warn", "text":
                              f"{_plural(p[side], 'row', 'rows')} in {f} repeat a "
                              f"{p['key']['label']} already used; only the first was compared."})
        for sk in p.get("fields_skipped") or []:
            facts.append({"kind": "skipped_field", "tone": "warn", "text":
                          f"{sk['field']} was not compared between {a} and {b}: {sk['reason']}."})
        for m in p.get("field_mismatches") or []:
            money = (f" A {m['dollar_gap_display']} gap: any pipeline, forecast or board "
                     "number built from one file will not match the other."
                     if m.get("is_money") else "")
            facts.append({"kind": "field_mismatch", "tone": "urgent", "field": m["field"],
                          "dollars": m.get("dollar_gap"), "text":
                          f"{a} and {b} disagree on {m['field']} for {m['records']:,} of "
                          f"{m['compared']:,} matched records.{money}"})
        for side in ("only_in_a", "only_in_b"):
            o = p.get(side) or {}
            n = o.get("records") or 0
            if not n:
                continue
            other = b if side == "only_in_a" else a
            money = (f", carrying {o['dollars_display']} in {o['money_field']}"
                     if o.get("dollars_display") else "")
            facts.append({"kind": "missing", "tone": "urgent", "dollars": o.get("dollars"),
                          "text": f"{_plural(n, 'record', 'records')} in {o['file']} "
                                  f"{'is' if n == 1 else 'are'} not in {other}{money}."})
    for f in per_file:
        cov = f.get("coverage")
        if cov in ("no_guardrails", "no_guardrail_could_run", "not_scored"):
            why = ("no guardrails are switched on yet" if cov == "no_guardrails"
                   else "its columns are not the ones your guardrails check"
                   if cov == "no_guardrail_could_run" else "it could not be scored")
            also = (" It is compared record by record above."
                    if f.get("file") in keyed else "")
            facts.append({"kind": "not_checked", "tone": "warn", "file": f.get("file"),
                          "text": f"{f.get('file')} was not checked against your "
                                  f"guardrails: {why}.{also}"})
        for fd in (f.get("findings") or [])[:3]:
            n = int(fd.get("records_affected") or 0)
            if not n:
                continue
            money = (f", {fd.get('exposure_display')} on {'it' if n == 1 else 'them'}"
                     if fd.get("exposure_quantified") else "")
            facts.append({"kind": "guardrail", "tone": "urgent", "file": f.get("file"),
                          "rule": fd.get("name"), "impact": fd.get("impact_label"),
                          "dollars": fd.get("exposure_dollars") if fd.get("exposure_quantified") else None,
                          "text": f"In {f.get('file')}, {_plural(n, 'record', 'records')} "
                                  f"break{'s' if n == 1 else ''} \"{fd.get('name')}\" "
                                  f"({fd.get('impact_label')}){money}."})
    facts.sort(key=lambda x: (x.get("tone") != "warn", -(x.get("dollars") or 0)))
    return facts
