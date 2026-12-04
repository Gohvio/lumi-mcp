"""
Gohvio · Department Playbooks (v37.06)

Deterministic guardrail rule sets per department (Sales, Marketing, Finance).
Every rule is department-tagged and carries a `term` - the business word the
rule defines (e.g. "ARR", "Customer"). Two departments may define the SAME
term differently; that is intentional. Gohvio surfaces the conflict instead
of silently picking a winner (see /api/guardrails/conflicts in main.py).

Design principles:
  * Scoped rules, not global rules - "ARR, as defined by Finance" and
    "ARR, as defined by Sales" live side by side.
  * A source-of-truth owner per contested term is OPTIONAL and set by the
    customer (metric_owners in guardrail_departments table).
  * Conflicts are a feature: the seeded playbooks deliberately disagree on
    "ARR" and "Customer" so the conflict panel demos honestly.

Writing a rule here (v37.06)
----------------------------
A rule holds a list of `conditions` plus a `match` mode and a `rule_type`.

    match: "all"   every condition must hold  (AND)
    match: "any"   at least one must hold     (OR)

    rule_type: "validation"  every row must satisfy the conditions;
                             rows that FAIL are the violations
    rule_type: "flag"        rows that MATCH are the problem
    rule_type: "definition"  rows that MATCH are the members of a set;
                             the count is an answer, not a defect

The type matters more than it looks. `sales_customer_closed_won` used to run
as a validation and reported 46 "violations" on 60 deals - it was counting the
deals that are not customers. As a definition the same rule reports 14
customers, which is the number someone actually asked for.

Single-condition rules are still fine and are the common case; omit `match`
and it defaults to "all", which for one condition means nothing at all. Rules
written before v37.06 carry a bare column/operator/value and keep working
untouched - rules_engine wraps them into a one-condition composite on load.

Limits: 8 conditions per rule, no nesting. Mixed AND/OR in one rule is not
expressible; split it into two rules. Still no date arithmetic and no
cross-row comparison - those stay in the catalog (GR-300..GR-314), where the
evaluator is Python. See 02 Product/Guardrails/2026-08-30-sales-pipeline-rules/
01-SALES-PIPELINE-RULE-SPEC.md.

Severity vocabulary here is critical | error | warning | info. Equivalent
required-field rules should carry equivalent severity across departments.
A `definition` carries severity "info" - it cannot fail, so nothing louder
would be honest.
"""

# v37.11 - PEP 604 annotations (`str | None`) are a syntax error on Python 3.9,
# which is what a stock macOS python3 still is. Railway runs 3.11 so this never
# showed up in prod, only when running the tests locally. Deferring annotation
# evaluation makes the file import on 3.7+ without rewriting every signature.
from __future__ import annotations

# Built-in departments. Customers can add custom ones (e.g. RevOps, Legal)
# via POST /api/guardrails/departments - stored per scope in Supabase.
DEFAULT_DEPARTMENTS = ["Sales", "Marketing", "Finance", "Customer Success"]

DEPARTMENT_PLAYBOOKS = {
    "sales": [
        {
            # v37.06 - this is now the rule Emily actually asked for: a won deal
            # with no booked ARR. It needs both halves, so before composite rules
            # it could only live in the catalog as GR-300. It is a FLAG: the rows
            # that MATCH are the broken ones.
            "rule_id": "sales_arr_booked_positive",
            "name": "ARR (Sales: booked value) - closed-won deal with no booked ARR",
            "description": "Sales definition of ARR - booked value at contract signature. A deal marked Closed Won with booked ARR at or below zero is either mis-staged or missing its value, and it inflates the win count while contributing nothing to revenue. Edit the stage value if your CRM spells it differently.",
            "conditions": [
                {"column": "stage", "operator": "equals", "value": "Closed Won"},
                {"column": "booked_arr", "operator": "<=", "value": 0},
            ],
            "match": "all",
            "rule_type": "flag",
            "severity": "error",
            "term": "ARR",
            "departments": ["Sales"],
        },
        {
            # No `term` on purpose. Tagging this "ARR" would make Sales appear to
            # hold two competing ARR definitions in the Definition Conflicts
            # panel - the exact muddle that panel exists to expose. It is a
            # sanity check on the column, not a definition of the term.
            "rule_id": "sales_arr_not_negative",
            "name": "Booked ARR must not be negative",
            "description": "Negative booked ARR (usually a downgrade entered as a negative-value deal) silently subtracts from every pipeline rollup. This runs against all deals.",
            "column": "booked_arr",
            "operator": ">=",
            "value": 0,
            "severity": "error",
            "departments": ["Sales"],
        },
        {
            # v37.06 - was a validation, so it reported every deal that is NOT a
            # customer as a violation: 46 "failures" on 60 rows. As a definition
            # it reports the 14 customers, which is the number someone asked for.
            "rule_id": "sales_customer_closed_won",
            "name": "Customer (Sales: closed-won deal)",
            "description": "Sales definition of Customer - a deal whose stage is Closed Won.",
            "column": "stage",
            "operator": "equals",
            "value": "Closed Won",
            "rule_type": "definition",
            "severity": "info",
            "term": "Customer",
            "departments": ["Sales"],
        },
        {
            # v36.0 - description was a copy-paste about ownerless deals, which
            # belongs to sales_owner_required.
            "rule_id": "sales_stage_required",
            "name": "Pipeline stage must be set",
            "description": "Every deal must have a pipeline stage. A stageless deal sits outside every stage-based forecast. Scoping this to open deals with a value needs a composite rule (v33.0); the catalog enforces the scoped version as GR-302.",
            "column": "stage",
            "operator": "is_not_null",
            "value": None,
            "severity": "error",
            "term": "Pipeline Stage",
            "departments": ["Sales"],
        },
        {
            # v36.0 - was named "on open deals", but the engine cannot scope.
            # It runs against every row. Name and description now say so.
            "rule_id": "sales_close_date_required",
            "name": "Close date must be set",
            "description": "Every deal must carry a close date for forecast rollups. This runs against all deals, closed ones included - restricting it to open deals needs a composite rule (v33.0).",
            "column": "close_date",
            "operator": "is_not_null",
            "value": None,
            "severity": "error",
            "term": "Close Date",
            "departments": ["Sales"],
        },
        {
            "rule_id": "sales_owner_required",
            "name": "Deal owner required",
            "description": "Ownerless deals are not tracked or forecasted.",
            "column": "owner",
            "operator": "is_not_null",
            "value": None,
            "severity": "warning",
            "term": "Deal Owner",
            "departments": ["Sales"],
        },
        {
            # v36.0 - was named "Open deal value", but the engine cannot scope
            # to open deals. It runs against every row.
            "rule_id": "sales_amount_positive",
            "name": "Deal value must be > 0",
            "description": "Every deal should carry a non-zero value. This runs against all deals, closed ones included - restricting it to active pipeline needs a composite rule (v33.0).",
            "column": "amount",
            "operator": ">",
            "value": 0,
            "severity": "warning",
            "term": "Pipeline Value",
            "departments": ["Sales"],
        },
        {
            # v36.0 - named "0–100" but implemented as `<= 100`, so a
            # probability of −20 passed. A true range needs two conditions
            # (v33.0). Renamed to state what it actually checks.
            "rule_id": "sales_probability_range",
            "name": "Win probability must not exceed 100",
            "description": "Win probability is a percentage and cannot be above 100. The lower bound is not checked here - a real 0-to-100 range needs a composite rule (v33.0).",
            "column": "probability",
            "operator": "<=",
            "value": 100,
            "severity": "error",
            "term": "Win Probability",
            "departments": ["Sales"],
        },
    ],
    "marketing": [
        {
            # v37.06 - was split across mkt_customer_closed_won and
            # mkt_customer_marketing_originated because the engine had no AND.
            # The two halves never intersected, so Marketing appeared in the
            # conflict panel to hold two separate definitions of Customer rather
            # than one compound one. Now a single rule that says what Marketing
            # means. The two old rule_ids no longer exist.
            "rule_id": "mkt_customer",
            "name": "Customer (Marketing: closed-won and marketing originated)",
            "description": "Marketing definition of Customer - the deal is Closed Won AND the marketing originated flag is ticked. Narrower than Sales, which counts every closed-won deal.",
            "conditions": [
                {"column": "stage", "operator": "equals", "value": "Closed Won"},
                {"column": "marketing_originated", "operator": "equals", "value": True},
            ],
            "match": "all",
            "rule_type": "definition",
            "severity": "info",
            "term": "Customer",
            "departments": ["Marketing"],
        },
        {
            # v36.0 - was the only "critical" in any playbook, while Sales and
            # Finance used "error" for equivalent required-field rules. Levelled.
            "rule_id": "mkt_email_required",
            "name": "Email must not be null",
            "description": "Email is required for all leads and contacts. Without it a contact cannot be emailed, scored, or matched across systems.",
            "column": "email",
            "operator": "is_not_null",
            "value": None,
            "severity": "error",
            "term": "Lead",
            "departments": ["Marketing"],
        },
        {
            "rule_id": "mkt_source_required",
            "name": "Lead source required",
            "description": "Source must be tracked for attribution reporting.",
            "column": "source",
            "operator": "is_not_null",
            "value": None,
            "severity": "error",
            "term": "Lead Source",
            "departments": ["Marketing"],
        },
        {
            # v37.06 - the real rule at last. Before composite rules the
            # threshold had to stay at 1, because scoping to MQLs was impossible
            # and a bare `score >= 70` would have flagged every newsletter
            # subscriber in the database. Catalog GR-314 still enforces the same
            # logic on the catalog side; this is the editable version.
            "rule_id": "mkt_lead_score_mql",
            "name": "MQL scoring below the qualifying threshold",
            "description": "A contact tagged MQL should score at least 70. Anything tagged MQL below that was promoted by hand or by a stale workflow, and Sales works it as if it qualified. Edit 70 to your own threshold, and edit the MQL value if your CRM spells the lifecycle stage differently.",
            "conditions": [
                {"column": "lifecycle_stage", "operator": "equals", "value": "MQL"},
                {"column": "lead_score", "operator": "<", "value": 70},
            ],
            "match": "all",
            "rule_type": "flag",
            "severity": "error",
            "term": "MQL",
            "departments": ["Marketing"],
        },
        {
            "rule_id": "mkt_campaign_required",
            "name": "Campaign attribution required",
            "description": "Every lead should carry the campaign that generated it.",
            "column": "campaign",
            "operator": "is_not_null",
            "value": None,
            "severity": "warning",
            "term": "Campaign",
            "departments": ["Marketing"],
        },
        {
            "rule_id": "mkt_consent_recorded",
            "name": "Marketing consent recorded",
            "description": "Consent status must be recorded before any outbound marketing.",
            "column": "marketing_consent",
            "operator": "is_not_null",
            "value": None,
            "severity": "warning",
            "term": "Consent",
            "departments": ["Marketing"],
        },
    ],
    "finance": [
        {
            "rule_id": "fin_arr_cash_positive",
            "name": "ARR (Finance: cash-based) must be positive",
            "description": "Finance definition of ARR - recognized, cash-based annual recurring revenue. Column: arr_usd.",
            "column": "arr_usd",
            "operator": ">",
            "value": 0,
            "severity": "error",
            "term": "ARR",
            "departments": ["Finance"],
        },
        {
            # v37.06 - a definition, not a validation. As a validation it
            # reported every account without a cleared invoice as a defect,
            # which is most of them and none of them wrong.
            "rule_id": "fin_customer_invoice_paid",
            "name": "Customer (Finance: first invoice cleared)",
            "description": "Finance definition of Customer - the first invoice has cleared. Stricter than both Sales and Marketing: a signed deal is not a customer until the money arrives.",
            "column": "first_invoice_paid_date",
            "operator": "is_not_null",
            "value": None,
            "rule_type": "definition",
            "severity": "info",
            "term": "Customer",
            "departments": ["Finance"],
        },
        {
            "rule_id": "fin_invoice_status_valid",
            "name": "Invoice status from approved list",
            "description": "Invoice status must be one of the approved values.",
            "column": "invoice_status",
            "operator": "in",
            "value": ["Paid", "Pending", "Overdue"],
            "severity": "error",
            "term": "Invoice Status",
            "departments": ["Finance"],
        },
        {
            "rule_id": "fin_contract_start_required",
            "name": "Contract start date required",
            "description": "Revenue recognition needs a contract start date on every account.",
            "column": "contract_start_date",
            "operator": "is_not_null",
            "value": None,
            "severity": "error",
            "term": "Contract Start",
            "departments": ["Finance"],
        },
        {
            "rule_id": "fin_currency_usd",
            "name": "Currency must be USD",
            "description": "All reported amounts must be in USD before consolidation.",
            "column": "currency",
            "operator": "equals",
            "value": "USD",
            "severity": "warning",
            "term": "Currency",
            "departments": ["Finance"],
        },
        {
            "rule_id": "fin_discount_cap",
            "name": "Discount capped at 30%",
            "description": "Discounts above 30% require CFO approval - flag anything higher.",
            "column": "discount_pct",
            "operator": "<=",
            "value": 30,
            "severity": "warning",
            "term": "Discount",
            "departments": ["Finance"],
        },
    ],
}


def get_playbook(department: str):
    """Return the playbook rule list for a department key, or None."""
    return DEPARTMENT_PLAYBOOKS.get(department.lower().strip())


def rule_conditions(r: dict) -> list:
    """v37.06 - the condition list of a stored rule dict, in either shape.

    A rule written before v37.06 has no `conditions` key and carries a single
    column/operator/value at the top level; it is wrapped here so the rest of
    this module only ever deals with lists.
    """
    conds = r.get("conditions") or []
    out = [
        {"column": c.get("column"), "operator": c.get("operator"), "value": c.get("value")}
        for c in conds
        if c.get("column")
    ]
    if not out and r.get("column"):
        out = [{"column": r.get("column"), "operator": r.get("operator"), "value": r.get("value")}]
    return out


def rule_signature(r: dict) -> tuple:
    """A hashable fingerprint of what a rule actually says.

    v37.06 - this reads the FULL condition list plus the match mode. Before
    that it read only column/operator/value, which meant two composite rules
    agreeing on their first condition and disagreeing on their second were
    treated as the same definition. That is precisely the disagreement the
    conflict panel exists to surface, so it had to be fixed at the same time
    as composite rules shipped, not after.
    """
    conds = tuple(
        (str(c["column"]), str(c["operator"]), str(c["value"]))
        for c in rule_conditions(r)
    )
    return (str(r.get("match") or "all"), str(r.get("rule_type") or "validation"), conds)


def describe_rule(r: dict) -> str:
    """Plain-English logic for a stored rule dict, e.g.
    'stage equals Closed Won AND marketing_originated equals True'."""
    conds = rule_conditions(r)
    joiner = " OR " if str(r.get("match") or "all").lower() == "any" else " AND "
    parts = []
    for c in conds:
        op, v = c["operator"], c["value"]
        if op in ("is_null", "is_not_null") or v is None:
            parts.append(f"{c['column']} {op}")
        elif isinstance(v, list):
            parts.append(f"{c['column']} {op} {', '.join(str(x) for x in v)}")
        else:
            parts.append(f"{c['column']} {op} {v}")
    return joiner.join(parts)


def detect_conflicts(rules: list, metric_owners: dict | None = None) -> list:
    """Find terms that two or more departments define differently.

    A conflict = same `term` (case-insensitive), defined by 2+ distinct
    departments with 2+ distinct definitions. v37.06 - a "definition" is now
    the whole condition list plus the match mode, not just the first column.

    Returns a list of conflict dicts:
      {term, definitions: [{rule_id, name, departments, column, operator,
                            value, conditions, match, rule_type, logic,
                            severity}],
       owner: str|None, status: "owned"|"unresolved", gap: str}

    `owned` means a source-of-truth department is named for the term - other
    definitions are deltas against the owner, shown not hidden.
    `unresolved` means no owner is set - Lumi flags the gap and lets the
    humans have the conversation.
    """
    metric_owners = metric_owners or {}
    by_term: dict = {}
    for r in rules:
        if not r.get("enabled", True):
            continue
        term = (r.get("term") or "").strip()
        if not term:
            continue
        by_term.setdefault(term.lower(), {"label": term, "rules": []})["rules"].append(r)

    conflicts = []
    for key, grp in by_term.items():
        defs = grp["rules"]
        if len(defs) < 2:
            continue
        depts = set()
        signatures = set()
        for r in defs:
            for d in (r.get("departments") or ["(untagged)"]):
                depts.add(d)
            signatures.add(rule_signature(r))
        if len(depts) < 2 or len(signatures) < 2:
            continue  # same definition or same department - not a conflict
        owner = metric_owners.get(key)
        dept_list = sorted(depts)
        conflicts.append({
            "term": grp["label"],
            "definitions": [
                {
                    "rule_id": r.get("rule_id"),
                    "name": r.get("name"),
                    "departments": r.get("departments") or [],
                    # Legacy single-condition fields, kept so an older client
                    # rendering the conflict panel still shows something.
                    "column": r.get("column"),
                    "operator": r.get("operator"),
                    "value": r.get("value"),
                    # v37.06 - the full definition
                    "conditions": rule_conditions(r),
                    "match": r.get("match") or "all",
                    "rule_type": r.get("rule_type") or "validation",
                    "logic": describe_rule(r),
                    "severity": r.get("severity"),
                }
                for r in defs
            ],
            "owner": owner,
            "status": "owned" if owner else "unresolved",
            "gap": (
                f"{' and '.join(dept_list)} define '{grp['label']}' differently. "
                + (
                    f"{owner} is the designated source of truth - other views are deltas against {owner}'s definition."
                    if owner
                    else "No source-of-truth owner is set. Gohvio will not pick a side - assign an owner or align the definitions."
                )
            ),
        })
    return conflicts
