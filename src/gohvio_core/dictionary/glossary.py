"""Plain definitions for common revenue terms (Emily, 23 Nov 2026).

"can you add a simple definition in the table. that is non technical. no
jargon." This is the default for the dictionary's "What it means" column.

Code only, no model: a fixed map, looked up by exact match. Same field, same
definition, every time. The definitions are Emily's own examples with the
jargon removed. A customer's own edit (`plain_definition` on the rule's
dictionary term, versioned) always wins over this map. No model ever writes
that field; Lumi may only propose an edit that a person approves.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, Optional

GLOSSARY: Dict[str, str] = {
    'Lead': 'Someone who shows interest in what we sell.',
    'MQL': 'Someone Marketing says is ready for Sales to contact.',
    'SQL': 'Someone Sales says is ready for a sales conversation.',
    'CPL': 'How much money we spend to get one lead.',
    'CAC': 'How much money we spend to get one new customer.',
    'Conversion Rate': 'How many people take the action we want.',
    'Campaign': 'A planned activity to get people interested in what we sell.',
    'Engagement': 'Someone liking, clicking, sharing, or responding to our content.',
    'Attribution': 'Giving credit to the activity that brought in a lead or sale.',
    'Pipeline Sourced': 'Sales deals that came from Marketing.',
    'Pipeline Influenced': 'Sales deals that Marketing helped along.',
    'ROI': 'How much money we got back compared to what we spent.',
    'ROAS': 'How much money our ads brought in for every dollar spent.',
    'Prospect': 'A company or person who might buy from us.',
    'Opportunity': 'A possible sale we are tracking.',
    'Deal': 'A possible sale we are tracking.',
    'Pipeline': 'All the possible sales we are working on right now.',
    'Pipeline Value': 'What all our open possible sales add up to.',
    'Deal Size': 'How much one sale is worth.',
    'Amount': 'How much the deal is worth.',
    'ACV': 'How much a customer pays us in one year.',
    'TCV': 'How much a customer pays us over the whole contract.',
    'ARR': 'How much our customers pay us each year, every year.',
    'MRR': 'How much our customers pay us each month, every month.',
    'Bookings': 'The value of the contracts signed in a period.',
    'Win Rate': 'Out of the deals we finished, how many we won.',
    'Sales Cycle': 'How long it takes from first talk to a yes or no.',
    'Forecast': 'What we expect to sell or earn in a period.',
    'Closed Won': 'A deal the customer said yes to.',
    'Closed Lost': 'A deal the customer said no to.',
    'Churn': 'Customers or money we lost in a period.',
    'Expansion': 'Extra money from customers we already have.',
    'Revenue': 'The money we earn from what we sell.',
    'Recognized Revenue': 'Money we count as earned once we have delivered.',
    'Billed Revenue': 'Money we have sent invoices for.',
    'Collected Revenue': 'Money customers have actually paid us.',
    'Gross Profit': 'What is left from sales after the cost of delivering.',
    'Gross Margin': 'The share of each sale we keep after the cost of delivering.',
    'EBITDA': 'Profit from running the business, before loans, taxes and wear on equipment.',
    'Operating Expenses': 'What it costs to run the business.',
    'Burn Rate': 'How much cash we spend in a period.',
    'Runway': 'How many months we can keep going with the cash we have.',
    'Accounts Receivable': 'Money customers owe us.',
    'Accounts Payable': 'Money we owe our suppliers.',
    'Deferred Revenue': 'Money customers paid for things we have not delivered yet.',
    'Budget': 'What we plan to earn and spend.',
    'Variance': 'The gap between what we planned and what happened.',
    'Customer': 'A company or person who buys from us.',
    'New Logo': 'A customer buying from us for the first time.',
    'Renewal': 'A customer signing up again when their contract ends.',
    'Upsell': 'Selling a customer a bigger or better version of what they have.',
    'Cross-sell': "Selling a customer something extra they don't have yet.",
    'Contract Value': 'How much a customer agreement is worth in total.',
    'Close Date': 'When we expect the deal to sign.',
    'Stage': 'How far along the deal is.',
    'Owner': 'The person responsible for it.',
    'Lead Source': 'Where it first came from.',
    'Industry': 'The type of business the company is in.',
    'Email': 'The email address we reach them on.',
    'Lifecycle Stage': 'Where someone is on the way to becoming a customer.',
}


def normalise(term: Any) -> str:
    """Lowercase, underscores as spaces, spaces collapsed: "Close_Date " -> "close date"."""
    return " ".join(str(term or "").replace("_", " ").lower().split())


_BY_KEY = {normalise(k): v for k, v in GLOSSARY.items()}


def _variants(key: str) -> Iterable[str]:
    """The key, then one simple plural/singular variant. Never fuzzy."""
    yield key
    if key.endswith("ies") and len(key) > 3:
        yield key[:-3] + "y"
    elif key.endswith("s") and not key.endswith("ss"):
        yield key[:-1]
    elif key.endswith("y") and len(key) > 1 and key[-2] not in "aeiou":
        yield key[:-1] + "ies"
    else:
        yield key + "s"


def lookup(term: Any) -> Optional[str]:
    """The plain definition for one term, or None. Exact match after
    normalise(), then its plural/singular variant."""
    key = normalise(term)
    if not key:
        return None
    for k in _variants(key):
        if k in _BY_KEY:
            return _BY_KEY[k]
    return None


def _split_camel(s: str) -> str:
    return re.sub(r"([a-z])([A-Z])", r"\1 \2", str(s or ""))


def default_for(terms: Iterable[Any]) -> str:
    """The first term (in the order given) that has a definition, or "".
    Each term is tried as written, then with camelCase split (dealStage ->
    deal Stage), both exact."""
    for t in terms or []:
        for form in (t, _split_camel(t)):
            hit = lookup(form)
            if hit:
                return hit
    return ""
