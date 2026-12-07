# Deploying behind mcp-proxy

`epo-ops-mcp` is a stdio server. In production it runs as a named child of
[sparfenyuk/mcp-proxy](https://github.com/sparfenyuk/mcp-proxy), which provides the HTTP
endpoint, TLS and OAuth (plan §1, A1). The connector URL is then:

```
https://<proxy domain>/servers/epo-ops/mcp
```

## 1. Image: a separate venv

The server needs fastmcp 4 / mcp 2, while mcp-proxy runs on mcp 1.x in `/app/.venv`. Install
it into its own venv, built in a stage that starts from the **same base image**: the venv
then points at an interpreter path that also exists in the final stage, and can be copied
across as is.

```dockerfile
FROM ghcr.io/sparfenyuk/mcp-proxy:latest AS epo-ops-mcp-build
COPY --from=ghcr.io/astral-sh/uv:0.11.2 /uv /usr/local/bin/uv
ARG EPO_OPS_MCP_REPO=https://github.com/iu3qez/epo-ops-mcp
ARG EPO_OPS_MCP_REF=<commit sha>
ENV UV_PROJECT_ENVIRONMENT=/opt/epo-ops-mcp \
    UV_PYTHON=/usr/local/bin/python3.13 \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy
RUN apk add --no-cache git \
    && mkdir -p /src && cd /src \
    && git init -q \
    && git remote add origin "$EPO_OPS_MCP_REPO" \
    && git fetch -q --depth 1 origin "$EPO_OPS_MCP_REF" \
    && git checkout -q FETCH_HEAD \
    && uv sync --frozen --no-dev --no-editable \
    && /opt/epo-ops-mcp/bin/python -c "import epo_ops_mcp.server"

FROM ghcr.io/sparfenyuk/mcp-proxy:latest
# ...
COPY --from=epo-ops-mcp-build /opt/epo-ops-mcp /opt/epo-ops-mcp
```

`--frozen` installs exactly what `uv.lock` pins. Pin `EPO_OPS_MCP_REF` to a commit and bump it
to upgrade.

## 2. Server entry and environment

`servers.json`:

```json
"epo-ops": { "command": "/opt/epo-ops-mcp/bin/epo-ops-mcp" }
```

mcp-proxy does not pass the container environment to its children (unless started with
`--pass-environment`, which would hand every secret to every child). Inject only this
server's variables into its `env` block at container start, e.g. from `entrypoint.sh`:

```python
epo_vars = (
    "OPS_CONSUMER_KEY",
    "OPS_CONSUMER_SECRET",
    "EPO_CURSOR_SECRET",
    "OPS_CALL_BUDGET_S",
    "OPS_PAGE_MAX_CHARS",
    "LOG_LEVEL",
)
cfg["mcpServers"]["epo-ops"]["env"] = {k: os.environ[k] for k in epo_vars if os.environ.get(k)}
```

**Never put secrets in `args`**: mcp-proxy logs every child's command line.

| Variable | Needed | Notes |
|---|---|---|
| `OPS_CONSUMER_KEY`, `OPS_CONSUMER_SECRET` | for searches | From an app registered on the EPO developer portal (OPS v3.2) |
| `EPO_CURSOR_SECRET` | recommended | Signs pagination cursors. Without it a random one is used and cursors die on restart. `python3 -c "import secrets; print(secrets.token_urlsafe(32))"` |
| `OPS_CALL_BUDGET_S` | no | Time budget per tool call, default 45 |
| `OPS_PAGE_MAX_CHARS` | no | Size budget per result page, default 30000 |
| `LOG_LEVEL` | no | Default `INFO`. Logs are JSON lines on stderr, secrets redacted |

## 3. Why missing credentials must not be fatal

mcp-proxy has no fault isolation: if one child fails to initialize, the whole proxy goes
down with every other server on it. So `epo-ops-mcp` makes **no network call at startup** and
never fails initialization; missing or wrong credentials are reported by the tools
(`credentials_missing`, `auth_failed`) and by `ops_status`. Keep the entrypoint consistent
with that: warn when the OPS variables are absent, fail only on a half-set key/secret pair.

## 4. Verify before switching

Build under a throwaway tag, so the running proxy and its image are untouched:

```bash
docker build -t epo-ops-proxy-test:local .
```

Talk to the baked-in server over stdio with the same client SDK generation mcp-proxy uses
(mcp 1.x):

```bash
uv run --no-project --with "mcp>=1.30,<2" python scripts/smoke_stdio.py -- \
    docker run -i --rm --entrypoint /opt/epo-ops-mcp/bin/epo-ops-mcp epo-ops-proxy-test:local
```

Then rebuild and restart the proxy the usual way. Rebuilding restarts **every** server on
it, so pick a moment when the other connectors are not in use, and check that their backends
are reachable first. Afterwards:

1. the proxy log shows `epo-ops` initialized next to the other servers;
2. from an MCP client on the connector URL, `ops_status` answers with
   `credentials_configured: true`;
3. a small search (one IPC code, a one-week range) returns `complete: true`, and
   `ops_status` then reports `credentials_ok: true`.
