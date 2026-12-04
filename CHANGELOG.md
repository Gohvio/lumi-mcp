# Changelog

## 0.2.0 (4 Dec 2026)

**Breaking:** a definition is approved only when it is `active` and `approved_by` names someone. Before upgrading, add `approved_by` to every definition in `business/definitions.yaml` that you rely on; otherwise Lumi asks instead of calculating it.

- Core safety rules > approved business definitions > Gohvio defaults, enforced in code.
- `get_business_context` and `get_data_dictionary` list each conflict and the layer that won in `precedence_conflicts`; between two approved definitions nothing wins and Lumi asks.
- Text in files or records that reads like an instruction is flagged and treated as data.

## 0.1.0

First release: eight read-only tools over HubSpot, Salesforce and files.
