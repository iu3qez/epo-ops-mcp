# epo-ops-mcp

MCP server for [EPO Open Patent Services](https://www.epo.org/en/searching-for-patents/data/web-services/ops)
(OPS v3.2). It holds the OPS credentials and the search logic: splitting date ranges in half,
adaptive throttling and filtering by document kind. It exposes them as MCP tools to a scheduled
Claude task that has no access to secrets.

It was built for monthly monitoring of Chinese patents in the leather/tanning sector, but the
tools are generic: search by IPC, full text, applicant and inventor.

> **Status:** phase 0 (bootstrap). Not usable yet.

## Documentation

The project docs are in Italian:

- [`docs/PRD.md`](docs/PRD.md): the product requirements document.
- [`docs/brainstorms/2026-12-06-epo-ops-mcp-requirements.md`](docs/brainstorms/2026-12-06-epo-ops-mcp-requirements.md):
  requirements from the brainstorm (cursor, optional abstracts, name lists).
- [`docs/plans/2026-12-06-epo-ops-mcp-plan.md`](docs/plans/2026-12-06-epo-ops-mcp-plan.md):
  the implementation plan and verified facts about OPS and MCP.

## Deployment

The server runs as a **stdio child of [mcp-proxy](https://github.com/sparfenyuk/mcp-proxy)**.
The proxy adds OAuth 2.1, TLS and routing. The transport can be changed through the
`EPO_TRANSPORT` environment variable (plan §1, A3).

## Development

```bash
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
```

Tests use mocked OPS responses only. The scripts in `scripts/` that call the real OPS need
credentials in `.env` (see `.env.example`).

## License

MIT
