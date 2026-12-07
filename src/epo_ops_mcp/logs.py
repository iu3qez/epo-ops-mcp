"""Structured JSON logging to **stderr**, with secret redaction.

Two invariants:

* Nothing is ever written to stdout: with the stdio transport, stdout *is* the
  MCP protocol channel and a single stray line corrupts the JSON-RPC stream.
* Credentials and tokens never reach a log line or a client-facing message.
  Redaction runs on the final formatted text, so it also covers tracebacks and
  third-party loggers (httpx), not just our own messages.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from collections import deque
from datetime import UTC, datetime
from typing import Any, TextIO

REDACTED = "[REDACTED]"

# Header-shaped leaks, whatever the secret value: "Authorization: Bearer x",
# "'authorization': 'Basic x'", JSON-ish "authorization": "Bearer x".
_AUTH_HEADER_RE = re.compile(
    r"(?i)(authorization['\"]?\s*[:=]\s*['\"]?\s*)(bearer|basic)\s+[A-Za-z0-9._~+/=-]+"
)
# Token-endpoint payloads: access_token=..., "access_token": "...".
_ACCESS_TOKEN_RE = re.compile(r"(?i)(access_token['\"]?\s*[:=]\s*['\"]?)[A-Za-z0-9._~+/=-]+")


class Redactor:
    """Holds the literal secrets to scrub and applies generic header patterns.

    Static secrets (consumer key/secret, cursor key) stay for the process
    lifetime. Access tokens rotate every ~20 minutes: only the most recent few
    are kept, which still covers log lines emitted around a rotation.
    """

    MIN_SECRET_LEN = 6
    MAX_TOKENS = 8

    def __init__(self) -> None:
        self._static: set[str] = set()
        self._tokens: deque[str] = deque(maxlen=self.MAX_TOKENS)

    def add_secret(self, *values: str | None) -> None:
        for value in values:
            # Too-short values would shred ordinary text without protecting anything.
            if value and len(value) >= self.MIN_SECRET_LEN:
                self._static.add(value)

    def add_token(self, token: str | None) -> None:
        if token and len(token) >= self.MIN_SECRET_LEN and token not in self._tokens:
            self._tokens.append(token)

    def reset(self) -> None:
        self._static.clear()
        self._tokens.clear()

    def redact(self, text: str) -> str:
        if not text:
            return text
        # Longest first, so a secret containing another one is fully replaced.
        for secret in sorted({*self._static, *self._tokens}, key=len, reverse=True):
            text = text.replace(secret, REDACTED)
        text = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)}{m.group(2)} {REDACTED}", text)
        return _ACCESS_TOKEN_RE.sub(lambda m: f"{m.group(1)}{REDACTED}", text)


REDACTOR = Redactor()


def redact(text: str) -> str:
    """Scrub secrets from any text bound for a log line or a tool response."""
    return REDACTOR.redact(text)


class JsonFormatter(logging.Formatter):
    """One JSON object per line. Extra structured data goes in `extra={"fields": {...}}`."""

    def __init__(self, redactor: Redactor = REDACTOR) -> None:
        super().__init__()
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        fields = getattr(record, "fields", None)
        if isinstance(fields, dict):
            payload.update(fields)
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        # ensure_ascii=False keeps CJK names readable, and keeps secrets as
        # literal text so the final scrub below can find them.
        line = json.dumps(payload, ensure_ascii=False, default=str)
        return self._redactor.redact(line)


def configure_logging(level: str = "INFO", stream: TextIO | None = None) -> logging.Handler:
    """Route all logging to a single stderr handler with JSON + redaction."""
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())
    # httpx logs every request at INFO: too chatty, and we log our own summary.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    adopt_logger("fastmcp")
    return handler


def adopt_logger(name: str) -> None:
    """Send a library logger that installs its own handlers (FastMCP: Rich, with
    propagate=False) through our JSON + redaction handler instead."""
    logger = logging.getLogger(name)
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
    logger.propagate = True


def log_event(logger: logging.Logger, msg: str, level: int = logging.INFO, **fields: Any) -> None:
    """Log `msg` with structured `fields` merged into the JSON line."""
    logger.log(level, msg, extra={"fields": fields})
