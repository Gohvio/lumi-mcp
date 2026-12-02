# Contributing

## What you can improve

- **Methods** (`src/lumi/community/methods/*.yaml`): how to investigate, calculate or validate something. For example, a better way to investigate pipeline coverage.
- **Connectors** (`src/gohvio_connectors/`): a new CRM or ERP.
- **Prompts** (`src/gohvio_mcp/prompts/*.md`): reusable investigation workflows.
- **Tests and docs.**

## What you cannot change

- **A business's definitions.** Methods never define terms such as ARR, Customer or Qualified pipeline. Those live only in each business's own `business/` folder. `tests/test_community.py` rejects a method that tries.
- **The core safety rules** in `src/lumi/safety.py`. They are changed only by the maintainers, never by content.
- **`src/gohvio_core/`.** This is a mirror of Gohvio's engine, pinned in `CORE_SOURCE.lock`. Propose engine changes as an issue; the mirror is refreshed with `scripts/sync_core.py`.

## Contribution workflow

1. Open a pull request with the method, connector or prompt.
2. **Automated tests** must pass: `pytest`, plus `scripts/check_inspector.sh` for anything touching the MCP surface. Every method ships examples with expected results and edge cases, and every connector ships recorded-transport tests proving it sends read-only requests.
3. **A maintainer reviews** the logic, conflicts with existing methods, and security (credentials, read-only, untrusted input).
4. **Approved contributions are versioned**: the method's `version` is bumped, and `release` in `src/lumi/community/manifest.yaml` is bumped in the next release.
5. **Businesses choose when to adopt** by upgrading. Nothing updates itself, and every result records the community release it used.

## Adding a connector

1. Implement `pull(obj) -> Table` and `ping()` using `base.ReadOnlyHttp` with `post_allow=()`, unless a read endpoint genuinely needs POST, in which case allowlist exactly that path.
2. Map the system's fields onto the canonical columns: `company_name`, `domain`, `email`, `deal_name`, `amount`, `stage`, `close_date`, `owner`. Put lineage (`source_id`, `url`, `last_modified`) in `meta`.
3. Refuse pulls over `MAX_RECORDS` instead of cutting them short.
4. Document the minimum read-only permission at the source system.
5. Add tests with `httpx.MockTransport`, as in `tests/test_connectors.py`.

By contributing you agree your contribution is licensed under AGPL-3.0-only.
