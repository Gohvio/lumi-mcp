# Investigate and propose

## Sub-features
- Evidence for both records
- System of record from the business's definitions
- A proposal that is never executed

## How to get to it (user POV)
Ask: "Why does company12 differ, and what should we do?" The client calls `investigate_discrepancy`, then `propose_resolution`.

## Driving it with drive.py
`verify.sh drive propose`

End state:
- the cause is stale_value and Salesforce is the system of record;
- the proposal updates HubSpot industry from Healthcare to Logistics;
- `executed` is false.

## Gotchas
- Discrepancy IDs are stable only for the same source pair and object.
