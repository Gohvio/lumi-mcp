"""Find and explain discrepancies between two sources.

The comparison itself is Gohvio's `cross_file.compare_pair`, unchanged. This
module only (1) asks it for every disagreement instead of a 20-row sample,
(2) gives each disagreement a stable ID, and (3) classifies its likely cause
in code. No model is called here.
"""
from __future__ import annotations

import hashlib
import re
import threading
from collections import Counter
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Dict, Iterator, List, Optional

import pandas as pd

from gohvio_core.guardrails import cross_file as xf
from gohvio_connectors.base import ConnectorError, Table

from .contracts import Finding, RecordRef, RootCause, SourceRef
from .knowledge import Knowledge

MAX_DISCREPANCIES = 10_000
RESULT_CAP = 200
STALE_DAYS = 1

CAUSE_MEANING = {
    "missing_in_source": "The record exists in one system only.",
    "format_mismatch": "Same value once punctuation, spacing or case is ignored.",
    "duplicate_key": "More than one record shares this key, so the match is ambiguous.",
    "stale_value": "One system was updated more recently; the older value may be out of date.",
    "definition_mismatch": "The field is mapped to a business definition in one system only.",
    "genuine_conflict": "The values disagree and no simpler cause explains it.",
}

_SAMPLE_LOCK = threading.Lock()


@contextmanager
def _every_row() -> Iterator[None]:
    """compare_pair lists at most SAMPLE_ROWS examples. Raise the limit for this
    call only (it reads the module constant at call time), then restore it."""
    with _SAMPLE_LOCK:
        old = xf.SAMPLE_ROWS
        xf.SAMPLE_ROWS = MAX_DISCREPANCIES
        try:
            yield
        finally:
            xf.SAMPLE_ROWS = old


def _loose(v: Any) -> Optional[str]:
    n = xf._norm_value(v)
    if n is None:
        return None
    num = xf._to_number(v)
    if num is not None:
        return f"{num:.2f}"
    return re.sub(r"[^0-9a-z]+", "", n)


def _ts(v: Any) -> Optional[datetime]:
    """A last-modified time as naive UTC, so date-only and zoned values compare."""
    if not isinstance(v, str) or not v:
        return None
    ts = pd.to_datetime(v, errors="coerce", utc=True)
    return None if ts is None or pd.isna(ts) else ts.tz_convert(None).to_pydatetime()


def _mapped_on_one_side(terms: List[Any], sys_a: str, sys_b: str) -> bool:
    """True when a governing definition maps the field in exactly one of the two systems."""
    for t in terms:
        mapped = {mp.system for mp in t.mappings} & {sys_a, sys_b}
        if len(mapped) == 1:
            return True
    return False


def did(a: SourceRef, b: SourceRef, kind: str, field: str, key: str) -> str:
    raw = f"{a.system}:{a.object}|{b.system}:{b.object}|{kind}|{field}|{key}"
    return "d_" + hashlib.sha256(raw.encode()).hexdigest()[:16]


@dataclass
class Comparison:
    a: SourceRef
    b: SourceRef
    ta: Table
    tb: Table
    pair: Dict[str, Any]
    items: List[Dict[str, Any]]
    name_a: str = ""
    name_b: str = ""

    def name(self, t: Table) -> str:
        """The display name used for this side in values and titles (unique per side)."""
        return self.name_a if t is self.ta else self.name_b


def _meta(t: Table, idx: Any, col: str) -> Optional[str]:
    if idx is None or col not in t.meta.columns:
        return None
    v = t.meta.at[idx, col]
    return None if v is None or (isinstance(v, float) and pd.isna(v)) else str(v)


def _ref(t: Table, idx: Any, key: str, name: str) -> RecordRef:
    url = _meta(t, idx, "url")
    row = None if idx is None or url else xf._sheet_row(t.frame, idx)  # spreadsheet row, files only
    return RecordRef(source=name, key=key, source_id=_meta(t, idx, "source_id"), row=row, url=url)


def _comparable(a: pd.DataFrame, b: pd.DataFrame):
    """ID columns (the record's own `record_id`, other objects' `related_*`) take part
    only when the two sources share ID values (two exports of one system). Across
    systems IDs never match, and comparing them would flag every record."""
    drop = []
    for col in set(a.columns) & set(b.columns):
        if col == "record_id" or col.startswith("related_"):
            va, vb = set(xf._keys(a[col])), set(xf._keys(b[col]))
            if not va or not vb or len(va & vb) < xf.KEY_MIN_OVERLAP * min(len(va), len(vb)):
                drop.append(col)
    keep = lambda f: f.drop(columns=[c for c in drop if c in f.columns]) if drop else f
    fa, fb = keep(a), keep(b)
    fa.attrs, fb.attrs = dict(a.attrs), dict(b.attrs)
    return fa, fb


def compare(kn: Knowledge, a: SourceRef, b: SourceRef, ta: Table, tb: Table) -> Comparison:
    if a.object != b.object:
        raise ConnectorError("INVALID_INPUT", "Both sources must be the same object (account, contact or deal).",
                             "Pass two sources of the same object.")
    name_a, name_b = ta.name, tb.name if tb.name != ta.name else tb.name + " (B)"
    fa, fb = _comparable(ta.frame, tb.frame)
    with _every_row():
        pair = xf.compare_pair(name_a, fa, name_b, fb)
    items: List[Dict[str, Any]] = []
    key = pair.get("key")
    if not key:
        return Comparison(a, b, ta, tb, pair, items, name_a, name_b)
    ka, kb = key["column_a"], key["column_b"]
    ia, _ = xf._index_by_key(ta.frame, ka)
    ib, _ = xf._index_by_key(tb.frame, kb)
    dup_a = {k for k, n in Counter(xf._keys(ta.frame[ka])).items() if n > 1}
    dup_b = {k for k, n in Counter(xf._keys(tb.frame[kb])).items() if n > 1}
    loose_a = {_loose(k) for k in ia}
    loose_b = {_loose(k) for k in ib}

    for side, other_loose, t_idx, sys_name in (("only_in_a", loose_b, ia, name_a), ("only_in_b", loose_a, ib, name_b)):
        block = pair.get(side) or {}
        for s in block.get("sample", []):
            k = xf._norm_value(s["key"]) or ""
            near = _loose(k) in other_loose
            items.append({
                "id": did(a, b, side, "", k), "kind": "missing_in_b" if side == "only_in_a" else "missing_in_a",
                "field": None, "key": s["key"], "idx_a": ia.get(k) if side == "only_in_a" else None,
                "idx_b": ib.get(k) if side == "only_in_b" else None,
                "values": {}, "cause": "format_mismatch" if near else "missing_in_source",
                "cause_evidence": (f"A record with the same key, formatted differently, exists in the other system."
                                   if near else f"No record with this {key['label']} in the other system."),
            })

    sys_a, sys_b = ta.system, tb.system
    for m in pair.get("field_mismatches", []):
        field = m["column_a"]
        terms = kn.terms_for_field(field)
        for s in m["sample"]:
            k = xf._norm_value(s["key"]) or ""
            xa, xb = ia.get(k), ib.get(k)
            va, vb = s["value_a"], s["value_b"]
            cause, ev = "genuine_conflict", "The values disagree."
            if k in dup_a or k in dup_b:
                cause, ev = "duplicate_key", f"{key['label']} {s['key']} appears more than once in " + \
                    " and ".join(n for n, d in ((name_a, dup_a), (name_b, dup_b)) if k in d) + "."
            elif _loose(va) is not None and _loose(va) == _loose(vb):
                cause, ev = "format_mismatch", f"'{va}' and '{vb}' differ only in punctuation, spacing or case."
            elif terms and _mapped_on_one_side(terms, sys_a, sys_b):
                mapped_all = sorted({mp.system for t in terms for mp in t.mappings})
                unmapped = sorted({sys_a, sys_b} - set(mapped_all))
                cause, ev = "definition_mismatch", (f"Business definition '{terms[0].term}' maps this field for "
                                                    f"{', '.join(mapped_all)}, but not for {', '.join(unmapped)}.")
            else:
                ta_m, tb_m = _ts(_meta(ta, xa, "last_modified")), _ts(_meta(tb, xb, "last_modified"))
                if ta_m and tb_m and abs(ta_m - tb_m) >= timedelta(days=STALE_DAYS):
                    newer = name_a if ta_m > tb_m else name_b
                    cause, ev = "stale_value", (f"{newer} was updated more recently "
                                                f"({max(ta_m, tb_m).date()} vs {min(ta_m, tb_m).date()}).")
            items.append({"id": did(a, b, "field_conflict", field, k), "kind": "field_conflict", "field": field,
                          "key": s["key"], "idx_a": xa, "idx_b": xb, "values": {name_a: va, name_b: vb},
                          "cause": cause, "cause_evidence": ev, "money": m.get("is_money")})
    items.sort(key=lambda d: (d["kind"], d["field"] or "", str(d["key"])))
    return Comparison(a, b, ta, tb, pair, items, name_a, name_b)


def to_finding(c: Comparison, d: Dict[str, Any]) -> Finding:
    title = {"missing_in_b": f"In {c.name_a}, missing from {c.name_b}",
             "missing_in_a": f"In {c.name_b}, missing from {c.name_a}",
             "field_conflict": f"{d['field']} differs between {c.name_a} and {c.name_b}"}[d["kind"]]
    recs = []
    if d["idx_a"] is not None:
        recs.append(_ref(c.ta, d["idx_a"], str(d["key"]), c.name_a))
    if d["idx_b"] is not None:
        recs.append(_ref(c.tb, d["idx_b"], str(d["key"]), c.name_b))
    money = None
    if d.get("money"):
        na, nb = (xf._to_number(v) for v in d["values"].values())
        money = round(abs((na or 0) - (nb or 0)), 2)
    return Finding(id=d["id"], kind=d["kind"], title=title, field=d["field"], key=str(d["key"]),
                   values=d["values"], cause=d["cause"], cause_evidence=d["cause_evidence"], records=recs, money=money)


def root_causes(items: List[Dict[str, Any]]) -> List[RootCause]:
    counts = Counter(d["cause"] for d in items)
    return [RootCause(cause=c, count=n, meaning=CAUSE_MEANING[c]) for c, n in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]


def summary(c: Comparison) -> str:
    p = c.pair
    if not p.get("key"):
        reason = p.get("no_key_reason", "no shared key").replace("upload again", "try again")
        return f"{c.name_a} and {c.name_b} could not be matched: {reason}"
    conflicts = sum(1 for d in c.items if d["kind"] == "field_conflict")
    fields = len({d["field"] for d in c.items if d["kind"] == "field_conflict"})
    return (f"Compared {c.name_a} ({p['rows_a']} records) with {c.name_b} ({p['rows_b']}) on "
            f"{p['key']['label']}: {p['matched']} matched, {(p['only_in_a'] or {}).get('records', 0)} only in "
            f"{c.name_a}, {(p['only_in_b'] or {}).get('records', 0)} only in {c.name_b}, "
            f"{conflicts} field conflict{'' if conflicts == 1 else 's'} across {fields} field{'' if fields == 1 else 's'}.")
