"""Signed, self-contained pagination cursors.

A cursor is the collector's whole resume state (plan §4): parameters, chunk
and window queue, OPS offset, records already emitted from the current page,
cumulative metadata. No server-side state is required to resume.

Format: base64url(zlib(JSON)) + "." + base64url(HMAC-SHA256(secret, body)).
The signature stops a caller (or a model) from editing the state, e.g. to
skip windows and still claim `complete: true`. It is not encryption: the
content is not secret, only tamper-evident.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import zlib
from typing import Any

CURSOR_VERSION = 1
MAX_CURSOR_LEN = 64_000


class CursorError(ValueError):
    """Malformed, tampered or incompatible cursor."""


def _b64e(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class CursorCodec:
    def __init__(self, secret: str | bytes | None) -> None:
        # No configured secret: a random per-process one. Cursors then do not
        # survive a restart, which only costs a restart of the search.
        self.ephemeral = not secret
        if not secret:
            secret = secrets.token_bytes(32)
        self._key = secret.encode() if isinstance(secret, str) else secret

    def _sign(self, body: str) -> str:
        return _b64e(hmac.new(self._key, body.encode("ascii"), hashlib.sha256).digest())

    def encode(self, state: dict[str, Any]) -> str:
        payload = json.dumps(
            {**state, "v": CURSOR_VERSION}, ensure_ascii=False, separators=(",", ":")
        )
        body = _b64e(zlib.compress(payload.encode("utf-8"), 9))
        return f"{body}.{self._sign(body)}"

    def decode(self, cursor: str) -> dict[str, Any]:
        if not isinstance(cursor, str) or len(cursor) > MAX_CURSOR_LEN or cursor.count(".") != 1:
            raise CursorError("malformed cursor")
        body, sig = cursor.split(".")
        try:
            body.encode("ascii")
        except UnicodeEncodeError:
            raise CursorError("malformed cursor") from None
        if not hmac.compare_digest(sig, self._sign(body)):
            raise CursorError(
                "cursor signature mismatch: it was altered, or issued by a server with a "
                "different EPO_CURSOR_SECRET (e.g. before a restart without a fixed secret)"
            )
        try:
            state = json.loads(zlib.decompress(_b64d(body)).decode("utf-8"))
        except (ValueError, zlib.error) as exc:
            raise CursorError("malformed cursor") from exc
        if not isinstance(state, dict) or state.get("v") != CURSOR_VERSION:
            raise CursorError("cursor from an incompatible server version")
        return state
