"""
Money is never added across currencies (v113.54)
================================================

Emily, 17 Nov 2026, on the demo file: the Dashboard said "None of your
$22,665,000 bookings need review". That figure added ARR in ten currencies as
if every one were US dollars. This supersedes D-20261116-04.

The rule, for every customer-facing money total that the headline, the risk
exposure and Lumi read:

- A list whose currency column holds more than one code is "mixed". Its
  amounts are never added into one figure. The line names the mix instead, and
  totals are given per currency code.
- One code, or no currency column: nothing changes.
- No FX conversion yet. Emily is choosing the rate source. `to_usd` is the one
  seam a converter plugs into; with no rates it returns None, so nothing is
  ever converted by accident.

Code only, no model: the same file gives the same answer every time.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Dict, Iterable, List, Mapping, Optional

# Header spellings that name a currency column (normalised: lower case,
# punctuation to "_"). The insights module reads the same tuple.
CURRENCY_HEADERS = ("currency", "ccy", "currency_code", "deal_currency_code",
                    "currencyisocode", "currency_iso_code", "deal_currency",
                    "opportunity_currency")


NO_CODE = ""   # the key for rows with an amount but no currency


def _norm(name: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(name).strip().lower()).strip("_")


def currency_column(df) -> Optional[Any]:
    """The first column whose header names a currency, in file order."""
    if df is None or not hasattr(df, "columns"):
        return None
    for c in df.columns:
        if _norm(c) in CURRENCY_HEADERS:
            return c
    return None


_CODE = re.compile(r"^[A-Z]{3}$")


def code_of(v: Any) -> str:
    """A cell's currency code: three letters, trimmed and upper-cased (ISO 4217
    shape). Anything else, blank or not, is no currency ('') (Hulk)."""
    if v is None:
        return NO_CODE
    s = str(v).strip().upper()
    # "nan" / "nat" are how an empty cell prints, not codes.
    return s if _CODE.match(s) and s not in ("NAN", "NAT") else NO_CODE


def codes(df, rows: Optional[Iterable[Any]] = None) -> List[str]:
    """Distinct codes on `rows` (every row when None), most rows first, ties
    by code, so the order never depends on the file's row order."""
    col = currency_column(df)
    if col is None:
        return []
    idx = list(df.index) if rows is None else [r for r in rows if r in df.index]
    counts: Dict[str, int] = {}
    for i in idx:
        k = code_of(df.at[i, col])
        if k:
            counts[k] = counts.get(k, 0) + 1
    return sorted(counts, key=lambda k: (-counts[k], k))


def is_mixed(df) -> bool:
    """True when the list's currency column holds more than one distinct
    non-blank value. Counted on the raw values (trimmed, upper-cased), not on
    code_of: a value that is not a three-letter code ("US$", "Euro") is still a
    different currency, so EUR + US$ is mixed and never added (Hulk, v113.54).
    code_of stays the display filter only; this returns yes/no, no text."""
    col = currency_column(df)
    if col is None:
        return False
    seen = set()
    for v in df[col].tolist():
        if v is None:
            continue
        s = str(v).strip().upper()
        if not s or s in ("NAN", "NAT", "NONE", "N/A", "NA", "-", "NULL"):
            continue
        seen.add(s)
        if len(seen) > 1:
            return True
    return False


def _grouped(df, rows: Optional[Iterable[Any]], money_col: Any, amount=None):
    """One pandas pass shared by totals_by_currency and money_on_rows (v113.55,
    Prof Xavier: a per-row df.at loop cost 6-7 s per scan at 100k rows).

    Returns (frame, has_currency_column) where frame has one row per listed
    row in `rows` order: "amt" (the amount as a float; `amount(v)` turns a
    cell into it, default risk_score._to_number), "cents" (the amount in whole
    cents, so sums are exact), "code" (code_of, '' when none) and "raw_blank"
    (the currency cell is empty, as opposed to holding text that is not a
    three-letter code). Amounts are signed: a credit nets against the rest."""
    import pandas as pd
    if amount is None:
        from .risk_score import _to_number as amount   # noqa: N811 - same coercion everywhere
    idx = df.index if rows is None else pd.Index([r for r in rows if r in df.index])
    col = currency_column(df)
    amt = df.loc[idx, money_col].map(amount).astype(float)
    if col is not None:
        raw = df.loc[idx, col]
        code = raw.map(code_of).astype(str)
        rs = raw.astype(str).str.strip().str.upper()
        raw_blank = raw.isna() | rs.isin(["", "NAN", "NAT", "NONE"])
    else:
        code = pd.Series(NO_CODE, index=idx)
        raw_blank = pd.Series(True, index=idx)
    cents = (amt * 100).round().astype("int64")
    return pd.DataFrame({"amt": amt.to_numpy(), "cents": cents.to_numpy(), "code": code.to_numpy(),
                         "raw_blank": raw_blank.to_numpy()}), col is not None


def totals_by_currency(df, rows: Iterable[Any], money_col: Any,
                       amount=None) -> "OrderedDict[str, Dict[str, Any]]":
    """{code: {"total", "records"}} over `rows`, codes ordered by how many
    rows carry them, then code (never by amount: amounts in different
    currencies are not comparable). `amount(v)` turns a cell into the number to add (default: the cell
    as a number, blanks and junk as 0). Rows with no code go under NO_CODE,
    last, and are never given a code. Signed: credits net."""
    g, _ = _grouped(df, rows, money_col, amount)
    if g.empty:
        return OrderedDict()
    agg = g.groupby("code", sort=False).agg(cents=("cents", "sum"), records=("cents", "size"))
    order = sorted(agg.index, key=lambda k: (k == NO_CODE, -int(agg.at[k, "records"]), k))
    return OrderedDict((k, {"total": float(Decimal(int(agg.at[k, "cents"])) / 100),
                            "records": int(agg.at[k, "records"])}) for k in order)


def format_amount(x: float, code: Optional[str]) -> str:
    """The exact amount in its own currency: "$1,250" for USD, "EUR 20,000"
    otherwise, no symbol when there is no code. Cents only when present."""
    cents = Decimal(str(abs(float(x)))).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    sign = "-" if float(x) < 0 and cents else ""
    body = f"{int(cents):,}" if cents == cents.to_integral_value() else f"{cents:,.2f}"
    if not code:
        return f"{sign}{body}"
    if code.upper() in ("USD", "US$", "$"):
        return f"{sign}${body}"
    return f"{code} {sign}{body}"


# v113.55 (Emily, 18 Nov 2026: "instead of not putting a dollar figure, I'd
# suggest calling out the amount in respective currencies to flag the
# severity") - the money on a finding's records, per currency, for display.
# Never one figure across currencies, never converted, never a "$" on a code
# that is not USD. The Risk Score's own exposure rule is untouched: a mixed
# list stays unquantified for scoring (compute_exposure).
MONEY_LINE_CODES = 3   # constant-by-design: Emily's brief, top 3 currencies then "+N more"


def code_amount(x: float, code: Optional[str]) -> str:
    """'USD 1,250' / 'EUR 20,000.50': always the code, so every currency in one
    line reads the same way. No code (no currency column): the number alone."""
    body = format_amount(x, None)
    return f"{code} {body}" if code else body


def money_on_rows(df, rows: Optional[Iterable[Any]], money_col: Any) -> Optional[Dict[str, Any]]:
    """{"column", "by_currency": [{"code", "total", "records"}], "no_currency",
    "unrecognised_currency", "codes", "line"} for the amounts in `money_col` on
    `rows` (every row when None), or None when there is no amount to show.

    Rows with an amount of 0, blank or negative are left out: a finding's
    money is what sits on its records, and a negative amount is never netted
    into it; the line ends "excludes N rows with a negative amount"
    (Vision, v113.55). A row with
    an amount but an empty currency cell is counted as "N with no currency";
    one whose currency cell holds something that is not a three-letter code
    ("US$", "Euro") as "N with an unrecognised currency". Neither is ever
    given a code. Codes are ordered by how many rows carry them, then code
    (never by amount: amounts in different currencies are not comparable),
    the same order as totals_by_currency. The first MONEY_LINE_CODES are
    named, the rest are "+N more currencies"."""
    if df is None or money_col is None or money_col not in getattr(df, "columns", []):
        return None
    g, has_col = _grouped(df, rows, money_col)
    # v113.55 (Vision) - positive amounts only: a negative amount is never
    # netted into a finding's total, and the line says how many rows it left
    # out, without naming a cause (some are data errors, not credits).
    # (totals_by_currency, which reconciles bookings, still nets.)
    negative = int((g["cents"] < 0).sum())
    g = g[g["cents"] > 0]
    if g.empty:
        if not negative:
            return None
        return {"column": str(money_col), "by_currency": [], "no_currency": 0, "unrecognised_currency": 0,
                "negative_rows": negative, "codes": 0,
                "line": f"only negative amounts ({negative:,} {'row' if negative == 1 else 'rows'})"}
    if has_col:
        nocode = g["code"] == NO_CODE
        no_ccy = int((nocode & g["raw_blank"]).sum())
        unrec = int((nocode & ~g["raw_blank"]).sum())
        g = g[~nocode]
    else:
        no_ccy = unrec = 0
    by = []
    if not g.empty:
        agg = g.groupby("code", sort=False).agg(cents=("cents", "sum"), records=("cents", "size"))
        order = sorted(agg.index, key=lambda k: (-int(agg.at[k, "records"]), k))
        by = [{"code": k, "total": float(Decimal(int(agg.at[k, "cents"])) / 100), "records": int(agg.at[k, "records"])}
              for k in order]
    parts = [code_amount(e["total"], e["code"]) for e in by[:MONEY_LINE_CODES]]
    if len(by) > MONEY_LINE_CODES:
        more = len(by) - MONEY_LINE_CODES
        parts.append(f"+{more} more {'currency' if more == 1 else 'currencies'}")
    if no_ccy:
        parts.append(f"{no_ccy:,} with no currency")
    if unrec:
        parts.append(f"{unrec:,} with an unrecognised currency")
    if negative:
        parts.append(f"excludes {negative:,} {'row' if negative == 1 else 'rows'} with a negative amount")
    return {"column": str(money_col), "by_currency": by, "no_currency": no_ccy,
            "unrecognised_currency": unrec, "negative_rows": negative, "codes": len(by), "line": " · ".join(parts)}


def totals_line(totals: Mapping[str, Dict[str, Any]], one: str = "record",
                many: str = "records") -> str:
    """"EUR 17,895,000 (12 deals); USD 15,319,750 (40 deals); no currency 50,000 (1 deal)"."""
    parts = []
    for k, e in totals.items():
        n = int(e["records"])
        noun = one if n == 1 else many
        label = format_amount(e["total"], k) if k else f"no currency {format_amount(e['total'], None)}"
        parts.append(f"{label} ({n:,} {noun})")
    return "; ".join(parts)


def mixed_sentence(subject: str, n_codes: int, code: Optional[str] = None,
                   singular: Optional[bool] = None) -> str:
    """The one sentence that replaces a cross-currency total.

    "Bookings are in 10 currencies, so Gohvio doesn't add them into one figure
    until they're converted to USD." With one code on these rows of a mixed
    list, it says which one rather than a dollar figure. `singular` defaults
    to True for pipeline and forecast ("Pipeline is").
    """
    s = subject[:1].upper() + subject[1:]
    one = s.lower() in ("pipeline", "forecast") if singular is None else singular
    verb, has, pron, conv = ("is", "has", "it", "it's") if one else ("are", "have", "them", "they're")
    if n_codes == 1 and code:
        return (f"{s} {verb} all in {code}, and this list holds more than one currency, so "
                "Gohvio shows no dollar figure until amounts are converted to USD.")
    if n_codes <= 0:
        return (f"{s} {has} no currency on these rows, and this list holds more than one "
                f"currency, so Gohvio doesn't add {pron} into one figure.")
    return (f"{s} {verb} in {n_codes} currencies, so Gohvio doesn't add {pron} into one "
            f"figure until {conv} converted to USD.")


# Emily, 17 Nov 2026 - what the currency flag and Lumi say about a mixed list.
# Only what the product does today (Hulk): the ECB rate and its confirm
# control come back together in part 2.
FIX_OPTIONS = ("This list holds more than one currency, so Gohvio shows totals per currency, "
               "not one figure. For one figure, convert the amounts with your finance team's "
               "rates before you upload.")


def to_usd(amount: Optional[float], currency: Optional[str],
           rates: Optional[Mapping[str, float]] = None) -> Optional[float]:
    """The seam for FX conversion. Not wired to any rate source yet.

    `rates` maps a code to the USD value of one unit of it ({"EUR": 1.08}).
    Returns None when no rates are given, the code is blank or unknown, or the
    amount is missing: an amount Gohvio cannot convert is never guessed. USD
    converts to itself only when rates are given, so the whole path stays off
    until a rate source is chosen.
    """
    if not rates or amount is None:
        return None
    code = code_of(currency)
    if not code:
        return None
    if code == "USD":
        return float(amount)
    rate = rates.get(code)
    if rate is None:
        return None
    return float(Decimal(str(amount)) * Decimal(str(rate)))
