"""Data Dictionary rules, with no database and no network (D-20261116-10).

Every decision here is code, so the same dictionary and the same guardrails
always give the same answer: what changed, what a change affects, what a status
change does to the guardrails that enforce a term, and what an export holds.

The promise this file keeps: nothing approved is silently overwritten. A change
is a version; the term only takes it when it is approved (`apply_version`), and
a change made against an older approved version is refused (`StaleChange`)
rather than written over someone else's approval.
"""
from __future__ import annotations

import re
from datetime import date
from typing import Any, Dict, List, Optional, Tuple

KINDS = ("kpi", "definition")
STATUSES = ("active", "proposed", "not_applicable", "removed")
CHANGE_TYPES = ("add", "edit", "not_applicable", "restore", "remove")

# The definition itself: what a version's `previous` and `proposed` hold.
TEXT_FIELDS = ("definition", "calculation", "inclusion", "exclusion", "owner",
               "unit", "period",
               # v113.64 (Emily, 23 Nov 2026) - a guardrail's row (term_key
               # "rule:<id>") stores only the customer's own words; ID, Object,
               # Field and the check are read off the rule, never stored. See
               # dictionary/guardrail_rows.py.
               "plain_description", "plain_definition")
# depends_on: the other terms a KPI is built from, by name ("Customer").
LIST_FIELDS = ("thresholds", "departments", "functions", "rule_ids", "depends_on")
FIELDS = ("term", "kind") + TEXT_FIELDS + LIST_FIELDS + ("mappings",)

TERM_MAX = 120       # constant-by-design: longest term name accepted
TEXT_MAX = 4000      # constant-by-design: longest definition text accepted
LIST_MAX = 50        # constant-by-design: most entries in one list field
ITEM_MAX = 200       # constant-by-design: longest single list entry
RULE_IDS_MAX = 200   # constant-by-design: most guardrails linked to one term

LABELS = {
    "term": "Term", "kind": "Type", "definition": "Definition",
    "calculation": "Calculation", "inclusion": "Included", "exclusion": "Excluded",
    "thresholds": "Thresholds", "departments": "Departments",
    "functions": "Business functions", "owner": "Owner",
    "mappings": "CRM mappings", "rule_ids": "Guardrails",
    "unit": "Unit", "period": "Period", "depends_on": "Built from",
    "plain_description": "Rule", "plain_definition": "What it means",
}
INACTIVE = ("not_applicable", "removed")


class InvalidTerm(ValueError):
    """A term or change the customer has to correct. The message is for them."""


class StaleChange(Exception):
    """The term was approved again after this change was made against it."""


def term_key(term: str) -> str:
    """One spelling per workspace: lowercased, spaces collapsed."""
    return " ".join(str(term or "").split()).lower()


def clean_text(v: Any, cap: int) -> str:
    """One line of text, spaces collapsed, cut to `cap`. Public (v113.62):
    main.py's guardrail rows use it too."""
    s = " ".join(str(v).split()) if v is not None else ""
    return s[:cap]


_text = clean_text


def _list(v: Any, cap: int = LIST_MAX) -> List[str]:
    if v is None or v == "":
        return []
    if isinstance(v, str):
        v = [x for x in re.split(r"[\n;]", v)]
    if not isinstance(v, (list, tuple)):
        raise InvalidTerm("Lists must be a list of short entries.")
    out: List[str] = []
    for x in v:
        s = _text(x, ITEM_MAX)
        if s and s not in out:
            out.append(s)
    if len(out) > cap:
        raise InvalidTerm(f"Keep each list to {cap} entries or fewer.")
    return out


def _mappings(v: Any) -> List[Dict[str, str]]:
    if not v:
        return []
    if not isinstance(v, (list, tuple)):
        raise InvalidTerm("CRM mappings must be a list of system, object and field.")
    out: List[Dict[str, str]] = []
    for m in v:
        if not isinstance(m, dict):
            raise InvalidTerm("Each CRM mapping needs a system, an object and a field.")
        row = {k: _text(m.get(k), ITEM_MAX) for k in ("system", "object", "field")}
        if not any(row.values()):
            continue
        if row not in out:
            out.append(row)
    if len(out) > LIST_MAX:
        raise InvalidTerm(f"Keep CRM mappings to {LIST_MAX} or fewer.")
    return out


def clean_fields(payload: Dict[str, Any], partial: bool = False) -> Dict[str, Any]:
    """The definition fields from a request, trimmed and checked.

    partial=True keeps only the fields the caller sent (an edit); otherwise
    every field is present (a new term), and the term name is required."""
    payload = payload or {}
    out: Dict[str, Any] = {}
    for f in FIELDS:
        if partial and f not in payload:
            continue
        v = payload.get(f)
        if f == "term":
            out[f] = _text(v, TERM_MAX + 1)
            if not out[f]:
                raise InvalidTerm("Give the term a name.")
            if len(out[f]) > TERM_MAX:
                raise InvalidTerm(f"Keep the term name to {TERM_MAX} characters.")
        elif f == "kind":
            k = str(v or "definition").strip().lower()
            if k not in KINDS:
                raise InvalidTerm("A term is either a KPI or a definition.")
            out[f] = k
        elif f in TEXT_FIELDS:
            out[f] = _text(v, TEXT_MAX)
        elif f == "rule_ids":
            out[f] = _list(v, RULE_IDS_MAX)
        elif f in LIST_FIELDS:
            out[f] = _list(v)
        else:
            out[f] = _mappings(v)
    return out


def snapshot(term: Dict[str, Any]) -> Dict[str, Any]:
    """The definition part of a term row: what a version records as before/after."""
    t = term or {}
    out = {}
    for f in FIELDS:
        if f in LIST_FIELDS or f == "mappings":
            out[f] = list(t.get(f) or [])
        else:
            out[f] = t.get(f) if t.get(f) is not None else ""
    return out


def diff(previous: Dict[str, Any], proposed: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Old and new side by side, for every field that changes. Order is FIELDS."""
    rows = []
    for f in FIELDS:
        if f not in (proposed or {}):
            continue
        old, new = (previous or {}).get(f), proposed.get(f)
        if (old or None) != (new or None):
            rows.append({"field": f, "label": LABELS[f], "old": old, "new": new})
    return rows


# ── Dependencies ────────────────────────────────────────────────────────────

def mentions(text: Any, term: str) -> bool:
    """The term appears in the text as whole words, any case."""
    t = " ".join(str(term or "").split())
    if not t or not text:
        return False
    pat = r"(?<![\w])" + r"\s+".join(re.escape(w) for w in t.split()) + r"(?![\w])"
    return re.search(pat, str(text), re.IGNORECASE) is not None


def _rule_text(rule: Dict[str, Any]) -> str:
    parts = [rule.get("name"), rule.get("description"), rule.get("column")]
    for c in rule.get("conditions") or []:
        if isinstance(c, dict):
            parts += [c.get("column"), c.get("compare_to_column")]
    parts += list(rule.get("key_columns") or [])
    return " ".join(str(p).replace("_", " ") for p in parts if p)


def impact(term: Dict[str, Any], all_terms: List[Dict[str, Any]],
           rules: List[Dict[str, Any]]) -> Dict[str, Any]:
    """What a change to this term reaches, before anyone approves it.

    guardrails: rules linked to the term ("enforces") and rules whose name,
      description or columns name it ("mentions"). Only linked rules are
      stop running while a term is Not Applicable; a mention is shown, never acted on.
    definitions: other active or proposed terms built from this term
      (depends_on) or whose text names it.
    mappings: the term's own CRM mappings."""
    name = (term or {}).get("term") or ""
    linked = {str(x) for x in (term or {}).get("rule_ids") or []}
    guardrails = []
    for r in rules or []:
        rid = str(r.get("rule_id") or "")
        if rid and rid in linked:
            how = "enforces"
        elif mentions(_rule_text(r), name):
            how = "mentions"
        else:
            continue
        guardrails.append({"rule_id": rid, "name": r.get("name") or rid, "how": how,
                           "enabled": bool(r.get("enabled", True))})
    definitions = []
    for t in all_terms or []:
        if t.get("id") == (term or {}).get("id") or t.get("status") not in ("active", "proposed"):
            continue
        built_from = {term_key(x) for x in t.get("depends_on") or []}
        if term_key(name) in built_from:
            definitions.append({"id": t.get("id"), "term": t.get("term"), "how": "built from"})
        elif any(mentions(t.get(f), name) for f in ("definition", "calculation", "inclusion", "exclusion")):
            definitions.append({"id": t.get("id"), "term": t.get("term"), "how": "mentions"})
    mappings = list((term or {}).get("mappings") or [])
    n_g, n_d = len(guardrails), len(definitions)
    if not (n_g or n_d or mappings):
        summary = "Nothing else in your dictionary or guardrails depends on this term."
    else:
        bits = []
        if n_g:
            bits.append(f"{n_g} guardrail{'' if n_g == 1 else 's'}")
        if n_d:
            bits.append(f"{n_d} other definition{'' if n_d == 1 else 's'}")
        if mappings:
            bits.append(f"{len(mappings)} CRM mapping{'' if len(mappings) == 1 else 's'}")
        summary = "This change reaches " + ", ".join(bits) + ". None of them change until you approve."
    return {"guardrails": guardrails, "definitions": definitions,
            "mappings": mappings, "summary": summary}


# ── Versions ────────────────────────────────────────────────────────────────

def check_change(term: Dict[str, Any], change_type: str, base_version: Optional[int]) -> None:
    """Refuse a change that does not fit the term's current state."""
    if change_type not in CHANGE_TYPES or change_type == "add":
        raise InvalidTerm("Choose edit, not applicable, restore or remove.")
    status = term.get("status")
    if base_version is not None and int(base_version) != int(term.get("version") or 0):
        raise StaleChange()
    if change_type == "not_applicable" and status != "active":
        raise InvalidTerm("Only an active term can be marked Not Applicable.")
    if change_type == "restore" and status not in INACTIVE:
        raise InvalidTerm("Only a Not Applicable or removed term can be restored.")
    if change_type == "restore" and not int(term.get("version") or 0):
        raise InvalidTerm("This term was never approved. Add it again to review it from the start.")
    if change_type == "remove" and status == "removed":
        raise InvalidTerm("This term is already removed.")
    if change_type == "edit" and status == "removed":
        raise InvalidTerm("Restore this term before editing it.")


def proposed_for(term: Dict[str, Any], change_type: str,
                 fields: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """The full definition after the change. A status change keeps the text."""
    after = snapshot(term)
    if change_type in ("add", "edit"):
        after.update(fields or {})
    return after


_STATUS_AFTER = {"add": "active", "edit": None, "not_applicable": "not_applicable",
                 "restore": "active", "remove": "removed"}


def apply_version(term: Dict[str, Any], version: Dict[str, Any],
                  today: Optional[date] = None) -> Dict[str, Any]:
    """The term row's new values once this version is approved.

    Raises StaleChange when the term was approved again after the change was
    made: approving it would overwrite that approval without anyone seeing it."""
    if int(version.get("base_version") or 0) != int(term.get("version") or 0):
        raise StaleChange()
    ct = version.get("change_type")
    proposed = version.get("proposed") or {}
    out: Dict[str, Any] = {}
    if ct in ("add", "edit"):
        out.update({f: proposed.get(f, term.get(f)) for f in FIELDS})
        # A guardrail's row keeps its "rule:<id>" key whatever its label says.
        if not str(term.get("term_key") or "").startswith("rule:"):
            out["term_key"] = term_key(out["term"])
    status = _STATUS_AFTER.get(ct)
    out["status"] = status or (term.get("status") if term.get("status") != "proposed" else "active")
    out["version"] = int(version.get("version") or 0)
    out["effective_date"] = version.get("effective_date") or (today or date.today()).isoformat()
    return out


# ── Guardrails that enforce a term ──────────────────────────────────────────

def inactive_rule_ids(terms: List[Dict[str, Any]]) -> Dict[str, str]:
    """{rule_id: the sentence a scan shows for it}. See below."""
    return {rid: (f'its term "{t}" is marked Not Applicable in the Data Dictionary'
                  if st == "not_applicable" else f'its term "{t}" was removed from the Data Dictionary')
            for rid, (t, st) in _inactive(terms).items()}


def _inactive(terms: List[Dict[str, Any]]) -> Dict[str, tuple]:
    """Guardrails that do not run, each with the term holding it back: linked to
    a Not Applicable or removed term that was once approved (a rejected
    proposal never held anything back, so it switches nothing off).

    Worked out from the dictionary as it is now, at scan time, never written
    onto the guardrails. So a restore needs no undo, a guardrail linked to two
    terms runs only when neither is inactive, and editing or switching a
    guardrail by hand cannot lose the state (Prof Xavier, part 1 review)."""
    out: Dict[str, tuple] = {}
    for t in sorted(terms or [], key=lambda x: term_key(x.get("term"))):
        if t.get("status") in INACTIVE and int(t.get("version") or 0):
            for x in t.get("rule_ids") or []:
                out.setdefault(str(x), (str(t.get("term") or ""), t.get("status")))
    return out


# ── Export ──────────────────────────────────────────────────────────────────

EXPORT_COLUMNS = ("term", "kind", "definition", "calculation", "unit", "period",
                  "inclusion", "exclusion", "thresholds", "depends_on", "departments",
                  "functions", "owner", "mappings", "rule_ids", "status", "version",
                  "effective_date", "updated_at", "approved_by", "what_changes",
                  "proposed_by")
_EXTRA_HEADERS = {"status": "Status", "version": "Version", "effective_date": "Effective date",
                  "updated_at": "Last updated", "approved_by": "Approved by",
                  "what_changes": "What changes", "proposed_by": "Proposed by"}
EXPORT_HEADERS = tuple(LABELS.get(c) or _EXTRA_HEADERS[c] for c in EXPORT_COLUMNS)
SECTIONS = (
    ("approved", "Approved definitions (authoritative)"),
    ("proposed", "Proposed or unresolved - not approved"),
    ("inactive", "Not applicable or removed - kept for the record"),
)
_KIND_LABEL = {"kpi": "KPI", "definition": "Definition"}


def _cell(v: Any) -> str:
    if isinstance(v, list):
        return "; ".join(
            " / ".join(x for x in (m.get("system"), m.get("object"), m.get("field")) if x)
            if isinstance(m, dict) else str(m) for m in v)
    return "" if v is None else str(v)


def _changes_line(previous: Dict[str, Any], proposed: Dict[str, Any]) -> str:
    return "; ".join(f"{d['label']}: {_cell(d['old']) or '(blank)'} -> {_cell(d['new']) or '(blank)'}"
                     for d in diff(previous, proposed))


def export_sections(terms: List[Dict[str, Any]], pending: List[Dict[str, Any]],
                    rule_names: Optional[Dict[str, str]] = None,
                    show_names: bool = True) -> Dict[str, List[List[str]]]:
    """The rows of each export section, sorted by term.

    approved: active terms, as approved. proposed: terms nobody has approved
    yet, and every pending change to an approved term (shown as it WOULD read,
    with what changes and who proposed it). inactive: Not Applicable and
    removed terms that were once approved. A proposal that was rejected before
    it was ever approved is not the business's definition and is left out.
    show_names=False blanks people's emails (seat holders: the API hides them too)."""
    rule_names = rule_names or {}
    out: Dict[str, List[List[str]]] = {k: [] for k, _ in SECTIONS}
    by_id = {t.get("id"): t for t in terms or []}

    def row(t: Dict[str, Any], status: str, version: Any, **extra: Any) -> List[str]:
        vals = dict(t, status=status, version=version, **extra)
        vals["kind"] = _KIND_LABEL.get(t.get("kind"), t.get("kind"))
        vals["rule_ids"] = [rule_names.get(str(r), str(r)) for r in t.get("rule_ids") or []]
        vals["updated_at"] = str(t.get("updated_at") or "")[:10]
        if not show_names:
            vals["approved_by"] = ""
            if vals.get("proposed_by") and vals["proposed_by"] != "Lumi":
                vals["proposed_by"] = "A colleague"
        return [_cell(vals.get(c)) for c in EXPORT_COLUMNS]

    for t in sorted(terms or [], key=lambda x: term_key(x.get("term"))):
        st = t.get("status")
        if st == "active":
            out["approved"].append(row(t, "Approved", t.get("version"), approved_by=t.get("approved_by")))
        elif st == "proposed":
            out["proposed"].append(row(t, "Proposed (new term)", "",
                                       proposed_by="Lumi" if t.get("source") == "lumi" else t.get("created_by")))
        elif int(t.get("version") or 0):
            label = "Not applicable" if st == "not_applicable" else "Removed"
            out["inactive"].append(row(t, label, t.get("version"), approved_by=t.get("approved_by")))
    for v in sorted(pending or [], key=lambda x: (term_key((x.get("proposed") or {}).get("term")),
                                                    int(x.get("version") or 0))):
        t = by_id.get(v.get("term_id"))
        if not t or t.get("status") == "proposed":
            continue   # a brand-new term is already listed once above
        shown = dict(t, **(v.get("proposed") or {}), effective_date=v.get("effective_date"),
                     updated_at=v.get("created_at"))
        who = "Lumi" if v.get("initiated_source") == "lumi" else (v.get("initiated_by") or "")
        out["proposed"].append(row(shown, f"Pending {str(v.get('change_type') or 'edit').replace('_', ' ')}",
                                   v.get("version"), proposed_by=who, approved_by="",
                                   what_changes=_changes_line(v.get("previous") or {}, v.get("proposed") or {})))
    return out
