# Find discrepancies

## Sub-features
- Records missing on either side
- Field conflicts with a stable ID and a cause classified in code
- Untrusted text flagged

## How to get to it (user POV)
Ask the AI client to compare the HubSpot and Salesforce accounts. It calls `identify_discrepancies`.

## Driving it with drive.py
`verify.sh drive discrepancies`

End state:
- 40 matched on domain;
- causes are exactly missing_in_source 10, genuine_conflict 4, format_mismatch 2, stale_value 2;
- an industry flag appears in `untrusted_content`.

## Gotchas
- The causes come from the demo's planted rows (`scripts/make_demo.py`). If they change, fix the generator and the expectations together, never only the expectations.
