"""Stdio smoke test with an mcp 1.x client, the SDK generation mcp-proxy uses.

Run in an isolated environment so the client really is 1.x:

    uv run --no-project --with "mcp>=1.30,<2" python scripts/smoke_stdio.py

Starts `epo-ops-mcp` from this repo with NO credentials in a temporary
directory (so no .env is read) and checks plan A8: the server starts, does
the legacy initialize handshake, lists 5 tools, answers ops_status, and
reports missing credentials as a tool error instead of dying.

Any other server command can follow `--`, e.g. the venv baked into the
mcp-proxy image:

    uv run --no-project --with "mcp>=1.30,<2" python scripts/smoke_stdio.py -- \
        docker run -i --rm --entrypoint /opt/epo-ops-mcp/bin/epo-ops-mcp IMAGE
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from importlib.metadata import version
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parent.parent
EXPECTED = {
    "ops_search_ipc",
    "ops_search_fulltext",
    "ops_search_applicant",
    "ops_search_inventor",
    "ops_status",
}


async def main(argv: list[str]) -> int:
    print(f"client: mcp {version('mcp')}")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "UV_CACHE_DIR") if k in os.environ}
    env["LOG_LEVEL"] = "DEBUG"
    command = argv[argv.index("--") + 1 :] if "--" in argv else []
    if not command:
        command = ["uv", "run", "--quiet", "--project", str(REPO), "epo-ops-mcp"]
    print(f"server: {' '.join(command)}")
    with tempfile.TemporaryDirectory() as cwd:
        params = StdioServerParameters(command=command[0], args=command[1:], env=env, cwd=cwd)
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            init = await asyncio.wait_for(session.initialize(), 60)
            print(f"protocol: {init.protocolVersion}, server: {init.serverInfo.name}")
            assert "next_cursor" in (init.instructions or ""), "instructions missing"

            tools = {t.name for t in (await session.list_tools()).tools}
            assert tools == EXPECTED, tools

            status = await session.call_tool("ops_status", {})
            assert not status.isError, status
            data = json.loads(status.content[0].text)
            assert data["credentials_configured"] is False, data

            search = await session.call_tool(
                "ops_search_ipc",
                {"ipc": ["C14C"], "date_from": "2026-10-01", "date_to": "2026-10-31"},
            )
            assert search.isError, search
            assert search.content[0].text.startswith("credentials_missing"), search
    print("stdio smoke test: OK")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
