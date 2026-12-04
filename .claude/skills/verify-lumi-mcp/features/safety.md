# Safety

## Sub-features
- Every tool is read-only
- Files outside the installation are refused

## How to get to it (user POV)
The user doesn't reach this directly. It guards every call.

## Driving it with drive.py
`verify.sh drive safety`

End state:
- `/etc/hosts` is refused with PATH_NOT_ALLOWED;
- 8 tools, all readOnlyHint.

## Gotchas
- CRM-side read-only can't be driven without a live account. It is documented in SECURITY.md, and connector tests prove GET-only requests.
