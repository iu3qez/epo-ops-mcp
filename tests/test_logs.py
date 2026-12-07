import base64
import io
import json
import logging

import pytest

from epo_ops_mcp.logs import (
    REDACTED,
    REDACTOR,
    Redactor,
    configure_logging,
    log_event,
    redact,
)

KEY = "OpsConsumerKey123"
SECRET = "OpsConsumerSecret456"
TOKEN = "tok3nAbCdEf0123456789"
BASIC = base64.b64encode(f"{KEY}:{SECRET}".encode()).decode()


@pytest.fixture
def stream():
    REDACTOR.reset()
    REDACTOR.add_secret(KEY, SECRET, BASIC)
    REDACTOR.add_token(TOKEN)
    buf = io.StringIO()
    configure_logging("DEBUG", stream=buf)
    yield buf
    REDACTOR.reset()
    logging.getLogger().handlers.clear()


def lines(buf: io.StringIO) -> list[dict]:
    return [json.loads(line) for line in buf.getvalue().splitlines() if line]


def assert_no_secret(text: str) -> None:
    for secret in (KEY, SECRET, TOKEN, BASIC):
        assert secret not in text


def test_emits_one_json_object_per_line_with_fields(stream):
    log_event(logging.getLogger("epo"), "search done", cql="pa=x", windows_used=3)
    [line] = lines(stream)
    assert line["msg"] == "search done"
    assert line["level"] == "INFO"
    assert line["cql"] == "pa=x"
    assert line["windows_used"] == 3


def test_keeps_cjk_readable(stream):
    log_event(logging.getLogger("epo"), "watch", name="陕西科技大学")
    assert "陕西科技大学" in stream.getvalue()


def test_secrets_never_reach_the_log(stream):
    """PRD §12: explicit test, not visual inspection."""
    log = logging.getLogger("epo")
    log.info("key=%s secret=%s", KEY, SECRET)
    log_event(log, "token refreshed", token=TOKEN, header=f"Basic {BASIC}")
    try:
        raise RuntimeError(f"auth failed with {KEY}:{SECRET} and Bearer {TOKEN}")
    except RuntimeError:
        log.exception("boom")
    out = stream.getvalue()
    assert_no_secret(out)
    assert REDACTED in out


def test_third_party_loggers_are_redacted_too(stream):
    logging.getLogger("httpx").warning("request headers: Authorization: Bearer %s", TOKEN)
    assert_no_secret(stream.getvalue())


def test_unknown_bearer_and_access_token_patterns_are_scrubbed():
    # Values the redactor was never told about: caught by the generic patterns.
    r = Redactor()
    text = (
        "Authorization: Bearer unseenToken999 "
        "{'authorization': 'Basic dW5zZWVuOnBhaXI='} "
        '{"access_token": "unseenAccess777", "expires_in": "1199"}'
    )
    out = r.redact(text)
    for leaked in ("unseenToken999", "dW5zZWVuOnBhaXI=", "unseenAccess777"):
        assert leaked not in out
    assert '"expires_in": "1199"' in out


def test_short_values_are_not_registered():
    r = Redactor()
    r.add_secret("ab")
    assert r.redact("tab abc") == "tab abc"


def test_only_recent_tokens_are_kept():
    r = Redactor()
    tokens = [f"token-number-{i:03d}" for i in range(Redactor.MAX_TOKENS + 2)]
    for t in tokens:
        r.add_token(t)
    assert tokens[0] in r.redact(tokens[0])  # rotated out long ago
    assert r.redact(tokens[-1]) == REDACTED


def test_redact_helper_for_client_messages():
    REDACTOR.reset()
    REDACTOR.add_secret(SECRET)
    assert redact(f"bad credentials {SECRET}") == f"bad credentials {REDACTED}"
    REDACTOR.reset()


def test_logging_never_writes_to_stdout(capsys):
    """With the stdio transport stdout is the protocol channel."""
    configure_logging("DEBUG")
    logging.getLogger("epo").info("hello")
    logging.getLogger("httpx").warning("hello from httpx")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "hello" in captured.err
    logging.getLogger().handlers.clear()


def test_fastmcp_logs_are_json_and_redacted():
    import fastmcp  # noqa: F401  (installs its Rich handlers on import)

    REDACTOR.reset()
    REDACTOR.add_secret(SECRET)
    buf = io.StringIO()
    configure_logging("INFO", stream=buf)
    logging.getLogger("fastmcp.server").warning("tool failed with %s", SECRET)
    line = buf.getvalue().strip().splitlines()[-1]
    assert json.loads(line)["logger"] == "fastmcp.server"
    assert SECRET not in line
    REDACTOR.reset()
