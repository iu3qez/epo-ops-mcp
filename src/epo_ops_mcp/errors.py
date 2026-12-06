"""OPS error model and classifier.

OPS overloads its status codes, so the status alone says little: a 403 can be
throttling (`CLIENT.RobotDetected`), an exhausted quota (`X-Rejection-Reason`)
or a block; an expired token is a **400**, not a 401. Error bodies are always
XML, even when JSON was requested (OPS Reference Guide v1.3.21, §2.2.3, p.31-43).

`retryable` answers the caller's question "can the *same* request succeed
later?". Conditions that need a *different* request (smaller range, fewer
terms, narrower window) are not retryable here: the collector reacts to their
`code` instead.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from epo_ops_mcp.logs import redact

MAX_MESSAGE_LEN = 300


class ErrorCode(StrEnum):
    CREDENTIALS_MISSING = "credentials_missing"
    AUTH_FAILED = "auth_failed"  # consumer key/secret rejected by the token endpoint
    TOKEN_INVALID = "token_invalid"  # expired/invalid access token: refresh once
    THROTTLED = "throttled"  # CLIENT.RobotDetected / 429
    QUOTA_EXCEEDED = "quota_exceeded"  # X-Rejection-Reason: *Quota*
    REJECTED = "rejected"  # blacklisted, developer blocked, other 403
    NO_RESULTS = "no_results"  # 404 SERVER.EntityNotFound on a search
    INVALID_QUERY = "invalid_query"  # 400 CLIENT.CQL / InvalidQuery / InvalidIndex
    QUERY_TOO_LARGE = "query_too_large"  # 413: too many terms -> split the OR list
    QUERY_TIMEOUT = "query_timeout"  # 408: back-end timeout -> narrower window
    RANGE_TOO_LARGE = "range_too_large"  # 503 SERVER.LimitedServerResources -> smaller range
    SERVER_ERROR = "server_error"  # other 5xx
    NETWORK = "network"  # transport failure, no HTTP response
    UNEXPECTED = "unexpected"


_RETRYABLE = {
    ErrorCode.TOKEN_INVALID,
    ErrorCode.THROTTLED,
    ErrorCode.SERVER_ERROR,
    ErrorCode.NETWORK,
}


class OpsError(Exception):
    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        http_status: int | None = None,
        ops_code: str | None = None,
        retry_after_s: float | None = None,
        rejection_reason: str | None = None,
        retryable: bool | None = None,
    ) -> None:
        self.code = code
        self.message = _clean(message)
        self.http_status = http_status
        self.ops_code = ops_code
        self.retry_after_s = retry_after_s
        self.rejection_reason = rejection_reason
        self.retryable = code in _RETRYABLE if retryable is None else retryable
        super().__init__(self.message)

    def __str__(self) -> str:
        status = f" HTTP {self.http_status}" if self.http_status else ""
        ops = f" {self.ops_code}" if self.ops_code else ""
        return f"[{self.code}{status}{ops}] {self.message}"

    def to_client(self) -> dict[str, Any]:
        """Shape returned inside a tool response (`error` field). Always redacted."""
        return {
            "code": str(self.code),
            "message": self.message,
            "retryable": self.retryable,
            "http_status": self.http_status,
            "ops_code": self.ops_code,
            "retry_after_s": self.retry_after_s,
        }

    @classmethod
    def network(cls, exc: BaseException) -> OpsError:
        return cls(ErrorCode.NETWORK, f"{type(exc).__name__}: {exc}")

    @classmethod
    def credentials_missing(cls) -> OpsError:
        return cls(
            ErrorCode.CREDENTIALS_MISSING,
            "OPS_CONSUMER_KEY / OPS_CONSUMER_SECRET are not configured on the server",
            retryable=False,
        )


def _clean(message: str) -> str:
    message = " ".join(message.split())
    if len(message) > MAX_MESSAGE_LEN:
        message = message[: MAX_MESSAGE_LEN - 1] + "…"
    return redact(message)


# Namespace-agnostic: matches <code>, <ops:code>, <fault><code>... without an
# XML parser (error bodies are tiny, and regex avoids entity-expansion issues).
_XML_FIELD_RE = {
    name: re.compile(rf"<(?:[\w.-]+:)?{name}\b[^>]*>(.*?)</(?:[\w.-]+:)?{name}>", re.S)
    for name in ("code", "message")
}
_TAG_RE = re.compile(r"<[^>]+>")


def parse_error_body(body: str) -> tuple[str | None, str]:
    """Return (ops_code, message) from an OPS XML error, a JSON error, or plain text."""
    body = body or ""
    stripped = body.strip()
    if stripped.startswith("{"):
        try:
            data = json.loads(stripped)
        except ValueError:
            data = None
        if isinstance(data, dict):
            code = data.get("error") or data.get("code")
            msg = data.get("error_description") or data.get("message") or code or ""
            return (str(code) if code else None, str(msg))
    code_m = _XML_FIELD_RE["code"].search(body)
    msg_m = _XML_FIELD_RE["message"].search(body)
    if code_m or msg_m:
        code = code_m.group(1).strip() if code_m else None
        msg = msg_m.group(1).strip() if msg_m else (code or "")
        return code, msg
    # Not an OPS error document (e.g. an Apache/proxy HTML page): keep the text.
    return None, _TAG_RE.sub(" ", body)


def _header(headers: Mapping[str, str], name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == name.lower():
            return value
    return None


def _parse_retry_after(value: str | None, *, unit_ms: bool) -> float | None:
    if not value:
        return None
    try:
        number = float(value.strip())
    except ValueError:
        return None
    if number < 0:
        return None
    return number / 1000.0 if unit_ms else number


def classify(
    status: int,
    headers: Mapping[str, str],
    body: str,
    *,
    token_endpoint: bool = False,
) -> OpsError:
    """Map a non-2xx OPS response to an OpsError."""
    ops_code, message = parse_error_body(body)
    needle = f"{ops_code or ''} {message}".lower()
    kw: dict[str, Any] = {"http_status": status, "ops_code": ops_code}

    if token_endpoint:
        if status >= 500:
            return OpsError(ErrorCode.SERVER_ERROR, message or "token endpoint error", **kw)
        # 401 "ClientId is Invalid" (observed), 400 invalid_client (documented)...
        return OpsError(
            ErrorCode.AUTH_FAILED,
            message or "OPS rejected the consumer key/secret",
            retryable=False,
            **kw,
        )

    if status == 401 or "invalid_access_token" in needle:
        return OpsError(ErrorCode.TOKEN_INVALID, message or "access token rejected", **kw)

    if status == 403:
        reason = _header(headers, "X-Rejection-Reason")
        if reason:
            if reason == "RejectAnonymous":
                # We always send a token: OPS did not accept it as one.
                return OpsError(
                    ErrorCode.TOKEN_INVALID,
                    message or "request treated as anonymous",
                    rejection_reason=reason,
                    **kw,
                )
            if "quota" in reason.lower():
                return OpsError(
                    ErrorCode.QUOTA_EXCEEDED,
                    message or f"OPS quota exhausted ({reason})",
                    rejection_reason=reason,
                    # The hourly quota frees up on a rolling window; the weekly one does not.
                    retryable="hour" in reason.lower(),
                    **kw,
                )
            return OpsError(
                ErrorCode.REJECTED,
                message or reason,
                rejection_reason=reason,
                retryable=False,
                **kw,
            )
        if "robotdetected" in needle:
            retry_after = _parse_retry_after(_header(headers, "Retry-After"), unit_ms=True)
            return OpsError(ErrorCode.THROTTLED, message, retry_after_s=retry_after, **kw)
        return OpsError(ErrorCode.REJECTED, message or "request rejected", **kw)

    if status == 429:
        retry_after = _parse_retry_after(_header(headers, "Retry-After"), unit_ms=False)
        return OpsError(
            ErrorCode.THROTTLED, message or "too many requests", retry_after_s=retry_after, **kw
        )

    if status == 404 and ops_code == "SERVER.EntityNotFound":
        return OpsError(ErrorCode.NO_RESULTS, message or "no results", retryable=False, **kw)

    if status == 400:
        return OpsError(ErrorCode.INVALID_QUERY, message or "invalid request", **kw)

    if status == 408:
        return OpsError(ErrorCode.QUERY_TIMEOUT, message or "OPS back-end timeout", **kw)

    if status == 413:
        return OpsError(ErrorCode.QUERY_TOO_LARGE, message or "query too large", **kw)

    if status == 503 and ops_code == "SERVER.LimitedServerResources":
        return OpsError(ErrorCode.RANGE_TOO_LARGE, message, **kw)

    if status >= 500:
        return OpsError(ErrorCode.SERVER_ERROR, message or f"OPS server error {status}", **kw)

    return OpsError(ErrorCode.UNEXPECTED, message or f"unexpected HTTP {status}", **kw)
