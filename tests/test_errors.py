"""Classifier tests on bodies shaped like real OPS errors (Reference Guide v1.3.21
§2.2.3 and live probes of 2026-12-06)."""

import pytest

from epo_ops_mcp.errors import (
    MAX_MESSAGE_LEN,
    ErrorCode,
    OpsError,
    classify,
    parse_error_body,
)
from epo_ops_mcp.logs import REDACTED, REDACTOR


def fault(code: str, message: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<fault xmlns="http://ops.epo.org"><code>{code}</code><message>{message}</message></fault>'
    )


def error(code: str, message: str) -> str:
    return f"<error><code>{code}</code><message>{message}</message></error>"


ROBOT = fault(
    "CLIENT.RobotDetected",
    "Recent behaviour implies you are a robot. The server is at the moment busy to serve "
    "robots. Please try again later.",
)


def test_parse_ops_fault_with_namespace():
    assert parse_error_body(ROBOT)[0] == "CLIENT.RobotDetected"


def test_parse_prefixed_tags():
    body = (
        '<ops:fault xmlns:ops="x"><ops:code>CLIENT.CQL</ops:code>'
        "<ops:message>bad</ops:message></ops:fault>"
    )
    assert parse_error_body(body) == ("CLIENT.CQL", "bad")


def test_parse_json_oauth_error():
    body = '{"error": "invalid_client", "error_description": "Client authentication failed"}'
    assert parse_error_body(body) == ("invalid_client", "Client authentication failed")


def test_parse_plain_html_falls_back_to_text():
    code, msg = parse_error_body("<html><body><h1>413 Request Entity Too Large</h1></body></html>")
    assert code is None
    assert "413 Request Entity Too Large" in msg


# --- token endpoint ---------------------------------------------------------------


def test_bad_credentials_on_token_endpoint_are_auth_failed_and_final():
    err = classify(
        401, {"WWW-Authenticate": "Basic"}, error("401", "ClientId is Invalid"), token_endpoint=True
    )
    assert err.code is ErrorCode.AUTH_FAILED
    assert err.retryable is False
    assert "ClientId is Invalid" in err.message


def test_documented_invalid_client_400_is_auth_failed():
    err = classify(400, {}, '{"error": "invalid_client"}', token_endpoint=True)
    assert err.code is ErrorCode.AUTH_FAILED


def test_token_endpoint_5xx_is_retryable_server_error():
    err = classify(502, {}, "Bad Gateway", token_endpoint=True)
    assert err.code is ErrorCode.SERVER_ERROR
    assert err.retryable


# --- resource endpoints -----------------------------------------------------------


def test_expired_token_is_a_400_not_a_401():
    err = classify(400, {}, error("400", "invalid_access_token"))
    assert err.code is ErrorCode.TOKEN_INVALID
    assert err.retryable


def test_401_on_resource_is_token_invalid():
    assert classify(401, {}, "").code is ErrorCode.TOKEN_INVALID


def test_robot_detected_is_throttled_with_retry_after_in_ms():
    err = classify(
        403, {"Retry-After": "60000", "X-Throttling-Control": "overloaded (search=black:0)"}, ROBOT
    )
    assert err.code is ErrorCode.THROTTLED
    assert err.retryable
    assert err.retry_after_s == 60.0


def test_robot_detected_without_retry_after():
    err = classify(403, {}, ROBOT)
    assert err.code is ErrorCode.THROTTLED
    assert err.retry_after_s is None


@pytest.mark.parametrize(
    ("reason", "retryable"),
    [
        ("RegisteredQuotaPerWeek", False),
        ("IndividualQuotaPerHour", True),
        ("RegisteredPayingQuotaPerWeek", False),
    ],
)
def test_quota_rejection(reason, retryable):
    body = error("403", "This request has been rejected due to the violation of Fair Use policy")
    err = classify(403, {"x-rejection-reason": reason}, body)
    assert err.code is ErrorCode.QUOTA_EXCEEDED
    assert err.rejection_reason == reason
    assert err.retryable is retryable


def test_reject_anonymous_means_our_token_was_not_accepted():
    err = classify(403, {"X-Rejection-Reason": "RejectAnonymous"}, error("403", "rejected"))
    assert err.code is ErrorCode.TOKEN_INVALID


def test_other_403_is_a_final_rejection():
    err = classify(403, {}, error("403", "This request has been rejected"))
    assert err.code is ErrorCode.REJECTED
    assert err.retryable is False


def test_429_is_throttled_with_retry_after_in_seconds():
    err = classify(429, {"Retry-After": "30"}, "")
    assert err.code is ErrorCode.THROTTLED
    assert err.retry_after_s == 30.0


def test_entity_not_found_on_search_means_no_results():
    err = classify(404, {}, fault("SERVER.EntityNotFound", "No results found"))
    assert err.code is ErrorCode.NO_RESULTS


def test_other_404_is_unexpected():
    assert (
        classify(404, {}, fault("CLIENT.NotFound", "Resource not found")).code
        is ErrorCode.UNEXPECTED
    )


@pytest.mark.parametrize("ops_code", ["CLIENT.CQL", "CLIENT.InvalidQuery", "CLIENT.InvalidIndex"])
def test_bad_query_is_invalid_query_and_final(ops_code):
    err = classify(400, {}, fault(ops_code, "The query provided is invalid"))
    assert err.code is ErrorCode.INVALID_QUERY
    assert err.retryable is False


def test_too_many_terms_is_query_too_large():
    body = (
        "<html><body>Too many terms within a query. "
        "There can not be more than 20 terms in total</body></html>"
    )
    err = classify(413, {}, body)
    assert err.code is ErrorCode.QUERY_TOO_LARGE
    assert err.retryable is False  # needs a smaller OR-chunk, not the same request
    assert "20 terms" in err.message


def test_408_is_query_timeout():
    assert (
        classify(408, {}, fault("CLIENT.RequestTimeout", "timeout")).code is ErrorCode.QUERY_TIMEOUT
    )


def test_limited_server_resources_means_shrink_the_range():
    err = classify(
        503,
        {},
        fault(
            "SERVER.LimitedServerResources", "Please request bibliographic data in smaller chunks"
        ),
    )
    assert err.code is ErrorCode.RANGE_TOO_LARGE
    assert err.retryable is False


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_other_5xx_is_retryable_server_error(status):
    err = classify(status, {}, fault("SERVER.DomainAccess", "Please try again later"))
    assert err.code is ErrorCode.SERVER_ERROR
    assert err.retryable


# --- client-facing safety ---------------------------------------------------------


def test_client_payload_is_redacted():
    REDACTOR.reset()
    REDACTOR.add_secret("SuperSecretValue")
    try:
        err = classify(401, {}, error("401", "bad client SuperSecretValue"), token_endpoint=True)
        payload = err.to_client()
        assert "SuperSecretValue" not in str(payload)
        assert REDACTED in payload["message"]
        assert "SuperSecretValue" not in str(err)
    finally:
        REDACTOR.reset()


def test_long_messages_are_truncated():
    err = classify(500, {}, error("500", "x" * 2000))
    assert len(err.message) == MAX_MESSAGE_LEN


def test_client_payload_shape():
    payload = OpsError.credentials_missing().to_client()
    assert payload["code"] == "credentials_missing"
    assert payload["retryable"] is False
    assert set(payload) == {
        "code",
        "message",
        "retryable",
        "http_status",
        "ops_code",
        "retry_after_s",
    }


def test_network_error_is_retryable():
    err = OpsError.network(ConnectionResetError("peer reset"))
    assert err.code is ErrorCode.NETWORK
    assert err.retryable
    assert "ConnectionResetError" in err.message
