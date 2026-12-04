"""
Who fixes what: one owner per department
========================================

Emily, 28 Oct 2026: "the guardrails will help surface the ownership. we'll put
names. and departments. not just departments. ... the goal here is to move on
and fix the issues. not spend time blaming each other."

Emily, 4 Nov 2026: "lets simplify it by assigning one owner for department.
vs details of definitions and who owns what."

The customer names one person per department ("Marketing: Priya Shah"). A
guardrail's owner is the owner of its department. v92.17 stored a person on
each guardrail instead; those are carried over here, never deleted:

  * a guardrail with one department and an owner hands that owner to its
    department, when every such guardrail in that department names the same
    person;
  * any other guardrail owner (no department, several departments, or two
    people named in one department) is kept on the guardrail and listed, so
    the customer can see it and pick the department owner themselves.

An owner the customer saves for a department always wins over a carried-over
one, and an empty saved owner means "nobody yet" (it stops the carry-over).

The owner is typed by the customer. Gohvio never infers one: who owns a fix is
a fact about the business that only the business knows. Nothing here calls a
model. The same rules and owners give the same answer, in the same order,
every time.

The words are about the fix, never the fault. "Priya Shah (Sales) owns this
fix", never "Priya dropped the ball".
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

# A person's name, maybe with a title: "Priya Shah", "Priya Shah, Sales Ops
# lead". 80 is two long names; the input carries the same maxLength.
OWNER_MAX = 80

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SPACES = re.compile(r"\s+")


class OwnerError(ValueError):
    """The owner text cannot be stored as typed."""


def clean_owner(raw: Any) -> str:
    """The owner as stored: trimmed, single-spaced, at most OWNER_MAX.

    Empty means no owner. Raises OwnerError rather than cutting a name short,
    because a name cut in half names somebody else.
    """
    if raw is None:
        return ""
    text = _SPACES.sub(" ", _CONTROL.sub(" ", str(raw))).strip()
    if len(text) > OWNER_MAX:
        raise OwnerError(
            f"an owner is limited to {OWNER_MAX} characters; yours is {len(text)}")
    return text


def _departments(rule: Dict[str, Any]) -> List[str]:
    return [str(d).strip() for d in (rule.get("departments") or []) if str(d or "").strip()]


def _legacy(rule: Dict[str, Any]) -> str:
    return str(rule.get("owner") or "").strip()


def _canon(known: Iterable[str]) -> Dict[str, str]:
    return {str(d).strip().lower(): str(d).strip() for d in (known or []) if str(d or "").strip()}


def _first_spelling(spellings: Iterable[str]) -> str:
    # A capitalised spelling first, then A to Z: never the order rules came in.
    return sorted(spellings, key=lambda p: (p[:1].islower(), p))[0]


def _carry_over(rules: Iterable[Dict[str, Any]], known: Iterable[str] = ()) -> Tuple[Dict[str, str], List[Dict[str, Any]]]:
    """v92.17 per-guardrail owners -> ({department: person}, kept rules).

    Departments are keyed by the workspace's own spelling (`known`), else by
    one spelling picked the same way every time (Prof Xavier S2).
    """
    canon = _canon(known)
    named: Dict[str, Dict[str, Any]] = {}   # dept lower -> {"spellings", "people": {lower: {spellings}}, "rules"}
    kept: List[Dict[str, Any]] = []
    for r in rules or []:
        person = _legacy(r)
        if not person:
            continue
        depts = _departments(r)
        if len(depts) != 1:
            kept.append(r)
            continue
        slot = named.setdefault(depts[0].lower(), {"spellings": set(), "people": {}, "rules": []})
        slot["spellings"].add(depts[0])
        slot["people"].setdefault(person.lower(), set()).add(person)
        slot["rules"].append(r)
    carried: Dict[str, str] = {}
    for low, slot in named.items():
        if len(slot["people"]) == 1:
            dept = canon.get(low) or _first_spelling(slot["spellings"])
            carried[dept] = _first_spelling(next(iter(slot["people"].values())))
        else:
            kept.extend(slot["rules"])
    return carried, kept


# v113.72 (Emily, 13 Nov 2026, D-20261113-11): "Lumi gets the title. omit the
# name for PII. they can input the name and title on the backend. but lumi only
# access title." A saved department owner is a name ("Priya Shah", as before)
# or {"name": ..., "title": ...}. The screens show the name; only the title
# ever reaches Lumi (lumi_owner_clause).

def _name_of(v: Any) -> str:
    return clean_owner(v.get("name") if isinstance(v, dict) else v)


def _title_of(v: Any) -> str:
    return clean_owner(v.get("title")) if isinstance(v, dict) else ""


def stored_value(name: str, title: str) -> Any:
    """What is saved for a department: the plain name, or name and title. A
    cleared name clears the title too."""
    if not name:
        return ""
    return {"name": name, "title": title} if title else name


def _saved(saved: Optional[Dict[str, Any]], known: Iterable[str] = ()) -> Dict[str, str]:
    canon = _canon(known)
    out: Dict[str, str] = {}
    for k, v in (saved or {}).items():
        k = str(k or "").strip()
        if k:
            out[canon.get(k.lower(), k)] = _name_of(v)
    return out


def department_titles(saved: Optional[Dict[str, Any]], known: Iterable[str] = ()) -> Dict[str, str]:
    """{department: title} for each saved owner that has a name and a title."""
    canon = _canon(known)
    out: Dict[str, str] = {}
    for k, v in (saved or {}).items():
        k = str(k or "").strip()
        if k and _name_of(v) and _title_of(v):
            out[canon.get(k.lower(), k)] = _title_of(v)
    return dict(sorted(out.items(), key=lambda kv: kv[0].lower()))


def department_owners(saved: Optional[Dict[str, Any]], rules: Iterable[Dict[str, Any]],
                      known: Iterable[str] = ()) -> Dict[str, str]:
    """The owner of each department: saved first, then carried over.

    Keys are department names as the workspace spells them; values are
    non-empty names. A saved empty value means the customer cleared that
    department, so nothing is carried into it.
    """
    carried, _ = _carry_over(rules, known)
    saved = _saved(saved, known)
    saved_lower = {k.lower() for k in saved}
    out = {d: p for d, p in carried.items() if d.lower() not in saved_lower}
    out.update({d: p for d, p in saved.items() if p})
    return dict(sorted(out.items(), key=lambda kv: kv[0].lower()))


def kept_owners(saved: Optional[Dict[str, Any]], rules: Iterable[Dict[str, Any]],
                known: Iterable[str] = ()) -> List[Dict[str, Any]]:
    """Guardrail owners from v92.17 that could not move to one department, and
    that the guardrail still goes to.

    Listed so the customer sees them; none is deleted. One drops off the list
    as soon as one of its departments has an owner (the department decides),
    or the customer has saved every one of its departments, even as cleared.
    """
    rules = list(rules or [])
    _, kept = _carry_over(rules, known)
    decided = {k.lower() for k in _saved(saved, known)}
    owned = {d.lower() for d in department_owners(saved, rules, known)}
    out = []
    for r in kept:
        depts = _departments(r)
        if any(d.lower() in owned for d in depts):
            continue
        if depts and all(d.lower() in decided for d in depts):
            continue
        out.append({"rule_id": r.get("rule_id"), "name": r.get("name") or r.get("rule_id"),
                    "owner": _legacy(r), "departments": depts})
    return sorted(out, key=lambda x: str(x["rule_id"] or ""))


def kept_ids(kept: Iterable[Dict[str, Any]]) -> frozenset:
    return frozenset(str(k.get("rule_id") or "").strip() for k in (kept or []))


def owner_for(rule: Dict[str, Any], owners: Dict[str, str], kept: frozenset = frozenset()) -> Tuple[str, str]:
    """(person, department) who fixes this guardrail.

    The first of the guardrail's departments that has an owner. With none: a
    person kept on this guardrail from v92.17 (only one kept_owners lists),
    with no department, since they do not own one; else ('', first department).
    A department the customer cleared never falls back (Prof Xavier B1).
    """
    by_lower = {d.lower(): p for d, p in (owners or {}).items()}
    depts = _departments(rule)
    for d in depts:
        if by_lower.get(d.lower()):
            return by_lower[d.lower()], d
    if str(rule.get("rule_id") or "").strip() in kept and _legacy(rule):
        return _legacy(rule), ""
    return "", (depts[0] if depts else "")


def owner_label(person: str, department: str) -> str:
    """'Priya Shah (Sales)', 'Priya Shah', 'Sales', or ''."""
    if person and department:
        return f"{person} ({department})"
    return person or department


def lumi_owner_clause(rule: Dict[str, Any], owners: Dict[str, str], kept: frozenset = frozenset(),
                      titles: Optional[Dict[str, str]] = None) -> str:
    """The sentence Lumi reads after a broken rule's result.

    v113.72 (D-20261113-11) - a title only, never a person's name: "Fix owner:
    "Sales Ops lead (Sales)"." A named owner with no title is "the Sales
    department's owner"; an owner kept on the guardrail from v92.17 is
    "named on this guardrail". Her text is one line with no double quote.
    """
    def q(v: Any) -> str:
        return " ".join(str(v or "").split()).replace('"', "'")
    person, dept = owner_for(rule, owners, kept)
    if person:
        title = {d.lower(): t for d, t in (titles or {}).items()}.get(dept.lower(), "") if dept else ""
        if title:
            return (f" Fix owner: \"{q(owner_label(title, dept))}\"; their name is on "
                    "this finding under What stands out.")
        # Lumi never sees a name (Dr Strange DS-OT2): she points to where it is.
        if dept:
            return (f" Fix owner: the \"{q(dept)}\" department's owner; their name is on "
                    "this finding under What stands out, and no title is saved yet.")
        return (" Fix owner: a person named on this guardrail; their name is on the "
                "guardrail, and no title is saved yet.")
    if dept:
        return f" Department: \"{q(dept)}\". No owner named for it yet."   # quote-safe (Prof Xavier, Hulk L1)
    return " No fix owner named yet."


def next_steps(failed: Iterable[Dict[str, Any]], rules: Iterable[Dict[str, Any]],
               owners: Dict[str, str], kept: frozenset = frozenset()) -> List[Dict[str, Any]]:
    """Group broken guardrails by department and its owner.

    `failed` is one dict per broken guardrail with rule_id, name and records
    (the count the scan computed). `rules` is the saved guardrails, read for
    departments. `owners` is department_owners(), `kept` is kept_ids(). Returns
    one group per department and owner:

        {"owner": "Priya Shah", "department": "Sales", "label": ...,
         "named": True, "records": 214,
         "rules": [{"rule_id", "name", "records"}, ...]}

    A person kept from v92.17 gets a group with no department. Named groups
    first, most records first, then by label; a group's rules most records
    first, then by name, so the order never changes between runs. Groups with
    no owner come last, so the list ends with what still needs a name.
    `records` on a group adds up the rules' counts and is used only to order
    the groups: a record broken by two rules counts twice, so it is never
    shown as a record count.
    """
    by_id = {str(r.get("rule_id") or "").strip(): r for r in (rules or [])}
    groups: Dict[tuple, Dict[str, Any]] = {}
    for f in sorted(failed or [], key=lambda f: str(f.get("rule_id") or "").strip()):
        n = int(f.get("records") or 0)
        if n <= 0:
            continue
        rid = str(f.get("rule_id") or "").strip()
        rule = by_id.get(rid) or {}
        person, dept = owner_for(rule, owners, kept)
        g = groups.setdefault((dept.lower(), person.lower()), {
            "owner": person, "department": dept, "named": bool(person),
            "label": owner_label(person, dept), "records": 0, "rules": []})
        g["records"] += n
        g["rules"].append({"rule_id": rid, "name": rule.get("name") or f.get("name") or rid,
                           "records": n})
    out = list(groups.values())
    for g in out:
        g["rules"].sort(key=lambda r: (-r["records"], str(r["name"]).lower()))
    out.sort(key=lambda g: (not g["named"], -g["records"], g["label"].lower()))
    return out


def departments_without_owner(rules: Iterable[Dict[str, Any]], owners: Dict[str, str],
                              known: Iterable[str] = ()) -> List[str]:
    """Departments that the customer's own guardrails use and nobody owns, A to
    Z. Switched-off guardrails, definitions (they count, they never break) and
    Gohvio's starters are left out (Dr Strange)."""
    canon = _canon(known)
    has = {d.lower() for d in (owners or {})}
    seen: Dict[str, set] = {}
    for r in rules or []:
        if r.get("enabled", True) is False or r.get("rule_type") == "definition" or r.get("is_template"):
            continue
        for d in _departments(r):
            if d.lower() not in has:
                seen.setdefault(d.lower(), set()).add(d)
    return sorted((canon.get(low) or _first_spelling(sp) for low, sp in seen.items()), key=str.lower)


def view(saved: Optional[Dict[str, Any]], rules: Iterable[Dict[str, Any]],
         known: Iterable[str] = ()) -> Dict[str, Any]:
    """Everything the screens and Lumi need, from one pass over the rules."""
    rules = list(rules or [])
    owners = department_owners(saved, rules, known)
    kept = kept_owners(saved, rules, known)
    return {"department_owners": owners, "department_titles": department_titles(saved, known),
            "kept_owners": kept, "kept_ids": kept_ids(kept),
            "departments_without_owner": departments_without_owner(rules, owners, known)}
