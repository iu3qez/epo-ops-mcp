import base64

import pytest
from pydantic import ValidationError

from epo_ops_mcp.config import Settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (
        "OPS_CONSUMER_KEY",
        "OPS_CONSUMER_SECRET",
        "EPO_CURSOR_SECRET",
        "EPO_TRANSPORT",
        "OPS_CALL_BUDGET_S",
        "OPS_BISECT_THRESHOLD",
    ):
        monkeypatch.delenv(name, raising=False)


def make(**env) -> Settings:
    # _env_file=None: a developer's real .env must never leak into tests
    return Settings(_env_file=None, **env)


def test_defaults_match_the_plan():
    s = make()
    assert s.epo_transport == "stdio"
    assert s.ops_call_budget_s == 45
    assert s.ops_page_max_chars == 30_000
    assert s.ops_bisect_threshold == 1900
    assert s.ops_max_range == 100
    assert s.ops_max_terms == 50


def test_starts_without_credentials():
    s = make()
    assert s.has_credentials is False
    assert s.secret_values() == []


def test_reads_credentials_from_env(monkeypatch):
    monkeypatch.setenv("OPS_CONSUMER_KEY", "the-key")
    monkeypatch.setenv("OPS_CONSUMER_SECRET", "the-secret")
    s = make()
    assert s.has_credentials is True
    assert s.ops_consumer_key.get_secret_value() == "the-key"


def test_empty_env_values_count_as_missing(monkeypatch):
    monkeypatch.setenv("OPS_CONSUMER_KEY", "")
    assert make().ops_consumer_key is None


def test_secrets_are_masked_in_repr(monkeypatch):
    monkeypatch.setenv("OPS_CONSUMER_SECRET", "the-secret")
    assert "the-secret" not in repr(make())


def test_secret_values_include_basic_auth_encoding(monkeypatch):
    monkeypatch.setenv("OPS_CONSUMER_KEY", "k3y")
    monkeypatch.setenv("OPS_CONSUMER_SECRET", "s3cret")
    monkeypatch.setenv("EPO_CURSOR_SECRET", "curs0r")
    values = make().secret_values()
    assert {"k3y", "s3cret", "curs0r"} <= set(values)
    assert base64.b64encode(b"k3y:s3cret").decode() in values


def test_bisect_threshold_cannot_exceed_ops_hard_limit():
    with pytest.raises(ValidationError):
        make(ops_bisect_threshold=2001)


def test_range_cannot_exceed_100():
    with pytest.raises(ValidationError):
        make(ops_max_range=101)
