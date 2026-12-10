# epo-ops-mcp

MCP server for [EPO Open Patent Services](https://www.epo.org/en/searching-for-patents/data/web-services/ops)
(OPS v3.2). It holds the OPS credentials and the search logic: splitting date ranges in half,
adaptive throttling and filtering by document kind. It exposes them as MCP tools to a scheduled
Claude task that has no access to secrets.

It was built for monthly monitoring of Chinese patents in the leather/tanning sector, but the
tools are generic: search by IPC, full text, applicant and inventor.

> **Status:** server and tools implemented, checked against the live OPS service (phase 1
> probe, findings below) and deployed behind mcp-proxy (phase 7). Acceptance against a past
> report edition (phase 8) is still to do.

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

## What OPS actually does

Checked live with [`scripts/probe.py`](scripts/probe.py) on 2026-12-09 (CN publications of
October 2026). The real response is kept as a test fixture
([`tests/fixtures/ops_cn_c14c_202610.json`](tests/fixtures/ops_cn_c14c_202610.json)).

| Question | Answer | Consequence |
|---|---|---|
| Does `ic=C14C` cover every group under it? | Yes (`C14C3/16` hits are a subset) | Subclasses are searched as given |
| `ic=C14C3/00`? | Literal code: 404 when no document carries `/00` exactly. `ic=C14C3` covers 3/00 and all 3/xx | `X/00` is rewritten to `X` |
| Do IPC groups need quotes? | No, same result with or without | Groups are quoted anyway |
| Term limit (the "~20" from the EPO forum) | None seen: 201 single tokens and 60 quoted names (CJK, or five Latin words) accepted, and the last OR term is still honoured | `OPS_MAX_TERMS` default 50 |
| Main IPC | No main/secondary flag in search results (`... A I` only); `@sequence` is the office's order | `ipc_main` = first listed; `ipc` has them all |
| Quota header units | Cumulative response **bytes** per hour / week | `ops_status` reports `*_bytes` |
| `Range` as a POST body parameter | Rejected (CQL syntax error) | Only the `X-OPS-Range` header is used |
| Zero hits | 404 `SERVER.EntityNotFound` | Treated as an empty page |
| Does `pa=` match parts of names? | Yes: a CJK name matches longer names containing it; Latin matches by word | Records carry `matched_names` (exact / contains) |
| Name formats on recent CN documents | Chinese original on 34/34; Latin (epodoc) on 3/34 | Watch lists must use Chinese names |
| English title / abstract | Only on documents ~4+ weeks old (3/34) | The report must translate the rest |
| Full text (`txt=`) language | English index: `txt=leather` finds 1,252 October CN documents (most with no English text returned); `txt="鞣剂"` finds none | `ops_search_fulltext` asks for English terms |
| Throttling | `overloaded` state, `search=green:5` (5 per minute) | A 45 s call fits ~3–4 searches; expect several cursor pages |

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
