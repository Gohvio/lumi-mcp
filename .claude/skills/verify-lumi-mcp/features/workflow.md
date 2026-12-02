# Draft a workflow

## Sub-features
- Structured spec with all thirteen sections
- Validation against definitions and connections
- Never activated

## How to get to it (user POV)
Ask: "Set up a weekly ARR check." The client calls `draft_workflow`.

## Driving it with drive.py
`verify.sh drive workflow`

End state: status draft, activation none, writes false.

## Gotchas
- With file sources the draft validates. With CRM sources in the demo (not connected) it returns questions; that is correct.
