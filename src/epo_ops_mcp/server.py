"""FastMCP server: four EPO OPS search tools plus `ops_status`.

Results are JSON *text* with no output schema (plan A6): structured content
would double the payload against the connector's size limits (A5).

Startup does no network I/O and never fails on missing credentials (A8): a
child that dies at startup takes every other server behind mcp-proxy with it.
Problems surface as tool results instead.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.lifespan import lifespan
from mcp.types import ToolAnnotations
from pydantic import Field

from epo_ops_mcp import __version__
from epo_ops_mcp.cache import TTLCache
from epo_ops_mcp.client import OpsClient
from epo_ops_mcp.collector import Collector, PageSource, SearchParams
from epo_ops_mcp.config import Settings, get_settings
from epo_ops_mcp.cql import QueryError
from epo_ops_mcp.cursor import CursorCodec, CursorError
from epo_ops_mcp.errors import ErrorCode
from epo_ops_mcp.logs import REDACTOR, configure_logging, log_event, redact

log = logging.getLogger(__name__)

INSTRUCTIONS = """\
Search EPO Open Patent Services (DOCDB bibliographic data), mainly Chinese (CN) publications.

Every search tool returns one JSON page. Collection protocol, always:
1. Call the tool with your arguments.
2. While "complete" is false, call it AGAIN with the SAME arguments plus
   cursor=<next_cursor>. Concatenate "records" across pages.
3. "error" may be set together with "next_cursor": the records so far are valid; retry later
   with the cursor (after error.retry_after_s, if given) to continue where it stopped.
Report coverage from the last page: total_hits_raw, returned_total, filtered_out (documents
dropped by the kind filter), truncated and warnings. truncated=true means some hits could not
be retrieved: say so, never claim completeness.

OPS facts (checked live):
- Give names in ORIGINAL characters (pa="陕西科技大学"). Recent CN documents carry only the
  Chinese name: the Latin (epodoc) form is added weeks later, for a minority of documents.
- Name search matches PARTS of names: a CJK name also hits longer names that contain it,
  a Latin name matches by word. Check each record's matched_names (exact / contains).
- English title/abstract (title_en, abstract_en) is usually null for documents published
  in the last ~4 weeks: translate from the Chinese yourself when needed.
- ipc lists every class; ipc_main is the first listed. A document found by IPC may carry
  the searched class only as a secondary one.
- Title search does not work for CN documents; txt= (full text) does, with ENGLISH words
  only (txt=leather finds recent Chinese-only documents, txt=鞣剂 finds nothing).
- Abstracts are omitted unless include_abstract=true (re-running a recent query with it
  costs no extra OPS calls).
- Under load OPS allows ~5 searches per minute, so a large search spans several cursor pages.
"""

READ_ONLY = ToolAnnotations(readOnlyHint=True, idempotentHint=True, openWorldHint=True)

# --- shared parameter annotations ------------------------------------------------------

DateFrom = Annotated[str, Field(description="First publication date, inclusive, YYYY-MM-DD.")]
DateTo = Annotated[str, Field(description="Last publication date, inclusive, YYYY-MM-DD.")]
Country = Annotated[
    str | None,
    Field(description="Publishing office, two letters. Default CN. null = all offices."),
]
Kind = Annotated[
    list[str] | None,
    Field(
        description=(
            "Kind codes to keep, filtered after retrieval (OPS has no kind index). "
            "CN: A = invention (default), U = utility model, S = design. "
            "'A' also keeps A1, A2..."
        )
    ),
]
MaxResults = Annotated[
    int, Field(ge=1, le=100_000, description="Guardrail on records returned in total.")
]
IncludeAbstract = Annotated[
    bool,
    Field(
        description=(
            "Include abstracts (original language + English when available). Off by default: "
            "abstracts multiply the page size."
        )
    ),
]
Cursor = Annotated[
    str | None,
    Field(description="next_cursor from the previous page of this same search, to continue."),
]
IpcList = Annotated[
    list[str],
    Field(
        description=(
            "IPC codes, OR-ed: subclass (C14C), main group (C14C3 or C14C3/00, both covering "
            "its subgroups) or subgroup (C14C3/16)."
        )
    ),
]
Names = Annotated[
    list[str],
    Field(
        description=(
            "Names in ORIGINAL characters, OR-ed. Each record lists matched_names "
            "(exact / contains); hits_per_name covers every requested name, zeros included."
        )
    ),
]


class Services:
    """Process-wide objects, created lazily so that startup does no I/O."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: Any | None = None,
        clock: Any = time.monotonic,
    ) -> None:
        self.settings = settings
        self.clock = clock
        self._client = client
        self.cache = TTLCache(settings.cache_max_pages, settings.cache_ttl_s, clock=clock)
        secret = settings.epo_cursor_secret
        self.codec = CursorCodec(secret.get_secret_value() if secret else None)
        self.credentials_ok: bool | None = None
        self.started = time.time()
        REDACTOR.add_secret(*settings.secret_values())

    @property
    def client(self) -> Any:
        if self._client is None:
            self._client = OpsClient(self.settings)
        return self._client

    def collector(self) -> Collector:
        return Collector(
            self.settings, PageSource(self.client, self.cache), self.codec, clock=self.clock
        )

    async def aclose(self) -> None:
        if isinstance(self._client, OpsClient):
            await self._client.aclose()

    def note_outcome(self, envelope: dict[str, Any]) -> None:
        error = envelope.get("error") or {}
        if error.get("code") == ErrorCode.AUTH_FAILED:
            self.credentials_ok = False
        elif error.get("code") == ErrorCode.CREDENTIALS_MISSING:
            self.credentials_ok = None
        elif envelope.get("windows_used") or envelope.get("returned"):
            self.credentials_ok = True


def _dump(data: dict[str, Any]) -> str:
    # Last line of defence: whatever reached the payload, secrets do not leave.
    return redact(json.dumps(data, ensure_ascii=False, separators=(",", ":")))


def _tool_error(message: str) -> ToolError:
    return ToolError(redact(message))


def create_server(settings: Settings | None = None, *, services: Services | None = None) -> FastMCP:
    settings = settings or get_settings()
    svc = services or Services(settings)

    @lifespan
    async def app_lifespan(server):
        try:
            yield {"services": svc}
        finally:
            await svc.aclose()

    mcp = FastMCP(
        "epo-ops",
        instructions=INSTRUCTIONS,
        version=__version__,
        lifespan=app_lifespan,
        mask_error_details=True,
    )

    async def run_search(tool: str, cursor: str | None, **kwargs: Any) -> str:
        if not svc.settings.has_credentials:
            raise _tool_error(
                "credentials_missing: OPS_CONSUMER_KEY / OPS_CONSUMER_SECRET are not "
                "configured on the server (see ops_status)"
            )
        try:
            params = SearchParams.create(tool, max_terms=svc.settings.ops_max_terms, **kwargs)
            envelope = await svc.collector().run(params, cursor=cursor)
        except (QueryError, CursorError) as exc:
            raise _tool_error(f"invalid_query: {exc}") from exc
        except ToolError:
            raise
        except Exception as exc:
            log.exception("unexpected error in %s", tool)
            raise ToolError(
                "unexpected: internal error in the EPO OPS server (details in its logs)"
            ) from exc
        svc.note_outcome(envelope)
        return _dump(envelope)

    @mcp.tool(output_schema=None, annotations=READ_ONLY)
    async def ops_search_ipc(
        ipc: IpcList,
        date_from: DateFrom,
        date_to: DateTo,
        country: Country = "CN",
        kind: Kind = None,
        max_results: MaxResults = 2000,
        include_abstract: IncludeAbstract = False,
        cursor: Cursor = None,
    ) -> str:
        """Exhaustive search by IPC classification over a publication-date range.

        The backbone search: every publication of the given offices classified under any of
        the codes. Large ranges are split automatically to get past OPS's 2000-result limit.
        """
        return await run_search(
            "ipc", cursor, ipc=ipc, date_from=date_from, date_to=date_to, country=country,
            kind=kind or ["A"], max_results=max_results, include_abstract=include_abstract,
        )  # fmt: skip

    @mcp.tool(output_schema=None, annotations=READ_ONLY)
    async def ops_search_fulltext(
        text: Annotated[
            str,
            Field(
                description=(
                    "Full-text term (OPS txt= index: title, abstract, claims as available). "
                    "One ENGLISH word or phrase, e.g. 'leather' or 'chrome free tanning'. "
                    "The index is English: it finds recent CN documents whose returned text "
                    "is Chinese only, but Chinese words such as '鞣剂' find nothing."
                )
            ),
        ],
        date_from: DateFrom,
        date_to: DateTo,
        ipc: Annotated[
            list[str] | None, Field(description="Optional IPC codes to restrict to, OR-ed.")
        ] = None,
        country: Country = "CN",
        kind: Kind = None,
        max_results: MaxResults = 2000,
        include_abstract: IncludeAbstract = False,
        cursor: Cursor = None,
    ) -> str:
        """High-recall full-text search, optionally restricted to IPC codes.

        Catches relevant documents classified outside the expected classes. Expect noise.
        """
        return await run_search(
            "fulltext", cursor, text=text, ipc=ipc, date_from=date_from, date_to=date_to,
            country=country, kind=kind or ["A"], max_results=max_results,
            include_abstract=include_abstract,
        )  # fmt: skip

    @mcp.tool(output_schema=None, annotations=READ_ONLY)
    async def ops_search_applicant(
        names: Names,
        date_from: DateFrom,
        date_to: DateTo,
        country: Country = "CN",
        kind: Kind = None,
        max_results: MaxResults = 2000,
        include_abstract: IncludeAbstract = False,
        cursor: Cursor = None,
    ) -> str:
        """Watch list by applicant name (companies, universities), in original characters."""
        return await run_search(
            "applicant", cursor, names=names, date_from=date_from, date_to=date_to,
            country=country, kind=kind or ["A"], max_results=max_results,
            include_abstract=include_abstract,
        )  # fmt: skip

    @mcp.tool(output_schema=None, annotations=READ_ONLY)
    async def ops_search_inventor(
        names: Names,
        date_from: DateFrom,
        date_to: DateTo,
        country: Country = "CN",
        kind: Kind = None,
        max_results: MaxResults = 2000,
        include_abstract: IncludeAbstract = False,
        cursor: Cursor = None,
    ) -> str:
        """Watch list by inventor name, in original characters."""
        return await run_search(
            "inventor", cursor, names=names, date_from=date_from, date_to=date_to,
            country=country, kind=kind or ["A"], max_results=max_results,
            include_abstract=include_abstract,
        )  # fmt: skip

    @mcp.tool(output_schema=None, annotations=READ_ONLY)
    async def ops_status() -> str:
        """Server health: credentials, token, OPS throttling state, quota usage, cache.

        Makes no OPS call. credentials_ok is null until a search has used them.
        """
        s = svc.settings
        client_status = svc.client.status() if svc.settings.has_credentials else None
        data = {
            "version": __version__,
            "uptime_s": round(time.time() - svc.started),
            "credentials_configured": s.has_credentials,
            "credentials_ok": svc.credentials_ok,
            "cursor_secret": "ephemeral (cursors die on restart)"
            if svc.codec.ephemeral
            else "configured",
            "ops": client_status,
            "cache": svc.cache.stats(),
            "limits": {
                "call_budget_s": s.ops_call_budget_s,
                "page_max_chars": s.ops_page_max_chars,
                "max_terms": s.ops_max_terms,
                "bisect_threshold": s.ops_bisect_threshold,
            },
        }
        return _dump(data)

    return mcp


def main() -> None:
    settings = get_settings()
    configure_logging(settings.log_level)
    log_event(
        log,
        "starting",
        version=__version__,
        transport=settings.epo_transport,
        credentials_configured=settings.has_credentials,
    )
    server = create_server(settings)
    if settings.epo_transport == "http":
        server.run(
            transport="http",
            host=settings.epo_http_host,
            port=settings.epo_http_port,
            show_banner=False,
        )
    else:
        server.run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
