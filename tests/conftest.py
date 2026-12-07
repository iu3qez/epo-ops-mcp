"""Shared test helpers: deterministic clock and settings without a real .env."""

from __future__ import annotations

import pytest

from epo_ops_mcp.config import Settings
from epo_ops_mcp.logs import REDACTOR

KEY = "consumer-key-123456"
SECRET = "consumer-secret-654321"


class FakeClock:
    """Monotonic clock whose `sleep` just advances time and records the wait."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def make_settings(**overrides) -> Settings:
    values = {"ops_consumer_key": KEY, "ops_consumer_secret": SECRET}
    values.update(overrides)
    # _env_file=None: a developer's real .env must never leak into tests
    return Settings(_env_file=None, **values)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture(autouse=True)
def _reset_redactor():
    yield
    REDACTOR.reset()
