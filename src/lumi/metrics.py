"""Compute one business metric in each source with the business's own definition.

Filters run through Gohvio's RulesEngine (the same condition semantics as the
customer's guardrails); amounts are read with Gohvio's number coercion. A term
without a `compute` block is never guessed: the result asks for one.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from gohvio_core.guardrails import cross_file as xf
from gohvio_core.guardrails.rules_engine import RulesEngine
from gohvio_connectors.base import Table

from .contracts import Calculation, Period
from .knowledge import Compute

RECORD_IDS_CAP = 200


class MetricError(Exception):
    def __init__(self, code: str, message: str, next_step: str = ""):
        super().__init__(message)
        self.code, self.message, self.next_step = code, message, next_step


def describe(c: Compute) -> str:
    what = {"sum": f"sum({c.measure})", "count": "count(records)",
            "count_distinct": f"count_distinct({c.measure})"}[c.aggregate]
    where = " and ".join(f"{f.field} {f.operator} {f.value!r}" if f.value is not None else f"{f.field} {f.operator}"
                         for f in c.filters)
    return what + (f" where {where}" if where else "") + (f", period on {c.date_field}" if c.date_field else "")


def included(t: Table, c: Compute, period: Optional[Period]) -> Tuple[pd.Series, List[str]]:
    """Boolean mask of the records the definition includes, plus coverage notes."""
    df, notes = t.frame, []
    mask = pd.Series(True, index=df.index)
    if c.filters:
        engine = RulesEngine()
        rule = engine.add_rule_from_dict({
            "rule_id": "metric_filter", "name": "metric filter", "rule_type": "definition", "match": "all",
            "conditions": [{"column": f.field, "operator": f.operator, "value": f.value} for f in c.filters]})
        m = engine.satisfied_mask(df, rule)
        if m is None:
            missing = [f.field for f in c.filters if f.field not in df.columns]
            raise MetricError("FIELD_MISSING", f"{t.name} has no field {', '.join(missing)} used by the definition.",
                              "Map that field in the source, or correct the definition's filter.")
        mask &= m.fillna(False).astype(bool)
    if c.date_field and period and (period.start or period.end):
        if c.date_field not in df.columns:
            raise MetricError("FIELD_MISSING", f"{t.name} has no date field {c.date_field}.", "")
        dates = pd.to_datetime(df[c.date_field], errors="coerce", utc=False, format="mixed")
        blank = dates.isna() & mask
        if blank.any():
            notes.append(f"{t.name}: {int(blank.sum())} records left out because {c.date_field} is blank or unreadable.")
        in_period = dates.notna()
        if period.start:
            in_period &= dates >= pd.Timestamp(period.start)
        if period.end:
            in_period &= dates <= pd.Timestamp(period.end)
        mask &= in_period
    return mask, notes


def compute(t: Table, c: Compute, period: Optional[Period], term: str) -> Tuple[Calculation, List[str], Table]:
    mask, notes = included(t, c, period)
    rows = t.frame[mask]
    value: Optional[float]
    if c.aggregate == "count":
        value = float(len(rows))
    else:
        if not c.measure or c.measure not in t.frame.columns:
            raise MetricError("FIELD_MISSING", f"{t.name} has no measure field {c.measure}.", "")
        if c.aggregate == "count_distinct":
            value = float(len({xf._norm_value(v) for v in rows[c.measure]} - {None}))
        else:
            nums = rows[c.measure].map(xf._to_number)
            unreadable = int(nums.isna().sum())
            if unreadable:
                notes.append(f"{t.name}: {unreadable} included records have no readable {c.measure}; counted as 0.")
            value = round(float(nums.fillna(0).sum()), 2)
            if "currency" in rows.columns:
                cur = {str(v).upper() for v in rows["currency"] if v}
                if len(cur) > 1:
                    notes.append(f"{t.name}: amounts are in {len(cur)} currencies ({', '.join(sorted(cur))}) and "
                                 "were not converted.")
    ids = t.meta.loc[rows.index, "source_id"] if "source_id" in t.meta.columns else pd.Series(dtype=object)
    record_ids = [str(v) for v in ids if v is not None][:RECORD_IDS_CAP]
    sub = replace(t, frame=rows.copy(), meta=t.meta.loc[rows.index].copy())
    return (Calculation(name=term, source=t.name, value=value, records=int(len(rows)),
                        method=describe(c), record_ids=record_ids), notes, sub)
