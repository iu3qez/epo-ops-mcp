# epo-ops-mcp

MCP server for [EPO Open Patent Services](https://www.epo.org/en/searching-for-patents/data/web-services/ops)
(OPS v3.2). It holds the OPS credentials and the search logic: splitting date ranges in half,
adaptive throttling and filtering by document kind. It exposes them as MCP tools to a scheduled
Claude task that has no access to secrets.

It was built for monthly monitoring of Chinese patents in the leather/tanning sector, but the
tools are generic: search by IPC, full text, applicant and inventor.

> **Status:** server and tools implemented and tested against a mocked OPS. Not yet verified
> against the live service (phase 1 probe) nor deployed behind mcp-proxy (phase 7).

## Tools

| Tool | What it does |
|---|---|
| `ops_search_ipc` | Every publication under the given IPC codes in a publication-date range |
| `ops_search_fulltext` | Full-text (`txt=`) search, optionally restricted to IPC codes |
| `ops_search_applicant` | Watch list by applicant names, in original characters, with per-name counts |
| `ops_search_inventor` | Same, by inventor |
| `ops_status` | Credentials, token, OPS throttling state, quota headers, cache. No OPS call |

Search results come back in pages of at most ~30k characters, each within a ~45 s time budget.
While `complete` is `false`, call the same tool again with the same arguments plus
`cursor=<next_cursor>`. An error mid-collection is returned together with a cursor, so the
search can be resumed later. The cursor is signed with `EPO_CURSOR_SECRET`; without it, the
server uses a random secret and cursors stop working after a restart.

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

Step-by-step setup, including the separate venv and why missing credentials must not stop
the proxy: [`docs/deploy-mcp-proxy.md`](docs/deploy-mcp-proxy.md).

## Development

```bash
uv sync
uv run pytest
uv run ruff check && uv run ruff format --check
# stdio handshake with the mcp 1.x client SDK that mcp-proxy uses
uv run --no-project --with "mcp>=1.30,<2" python scripts/smoke_stdio.py
```

Tests use mocked OPS responses only. The scripts in `scripts/` that call the real OPS need
credentials in `.env` (see `.env.example`).

## License

MIT
