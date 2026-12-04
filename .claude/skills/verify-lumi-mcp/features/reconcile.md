# Reconcile a metric

## Sub-features
- The business's definition is applied, with its version
- The gap is explained by records
- An undefined term asks instead of guessing

## How to get to it (user POV)
Ask: "Reconcile ARR between HubSpot and Salesforce." The client calls `reconcile_metrics`.

## Driving it with drive.py
`verify.sh drive reconcile`

End state:
- gap −23,000;
- ARR v2 is applied from the business layer;
- NRR returns `needs_clarification` with no calculations.

## Gotchas
- Without a `compute` block the tool must ask. A numeric answer for an undefined term is a failure.
