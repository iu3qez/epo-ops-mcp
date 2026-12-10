"""Runtime settings, read from environment variables (and `.env` in development).

Missing credentials are *not* an error here: the server must start cleanly even
without them (plan §1 A8 — a child that fails to start takes down every other
server behind mcp-proxy). Tools report missing/invalid credentials at call time.
"""

from __future__ import annotations

import base64
from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_ignore_empty=True,
        extra="ignore",
    )

    # --- secrets -------------------------------------------------------------
    ops_consumer_key: SecretStr | None = None
    ops_consumer_secret: SecretStr | None = None
    epo_cursor_secret: SecretStr | None = None

    # --- transport -----------------------------------------------------------
    epo_transport: Literal["stdio", "http"] = "stdio"
    # http is for local testing only (no auth): bind to loopback unless you add a proxy.
    epo_http_host: str = "127.0.0.1"
    epo_http_port: int = Field(default=8000, ge=1, le=65535)

    # --- OPS -----------------------------------------------------------------
    ops_base_url: str = "https://ops.epo.org/3.2"
    ops_http_timeout_s: float = Field(default=30.0, gt=0)
    # Token TTL is ~1200 s; renew this many seconds before expiry.
    ops_token_refresh_margin_s: float = Field(default=120.0, ge=0)

    # --- collection tuning (plan §1 A4/A5, PRD §8) -----------------------------
    ops_call_budget_s: float = Field(default=45.0, gt=0)
    ops_page_max_chars: int = Field(default=30_000, ge=1_000)
    ops_throttle_margin: float = Field(default=0.2, ge=0)
    ops_bisect_threshold: int = Field(default=1900, ge=1, le=2000)
    ops_max_range: int = Field(default=100, ge=1, le=100)
    # Not documented by OPS; the live probe had 201 terms accepted. 50 keeps queries modest.
    ops_max_terms: int = Field(default=50, ge=2)
    ops_max_retries: int = Field(default=5, ge=0)
    cache_ttl_s: float = Field(default=3600.0, ge=0)
    # Parsed pages of up to 100 records; ~0.3 MB each with abstracts.
    cache_max_pages: int = Field(default=300, ge=0)

    log_level: str = "INFO"

    @property
    def has_credentials(self) -> bool:
        return self.ops_consumer_key is not None and self.ops_consumer_secret is not None

    def secret_values(self) -> list[str]:
        """Every string that must never appear in logs or in tool output.

        Includes the Basic-auth encoding of key:secret, since that is what
        actually travels in the token request header.
        """
        values: list[str] = []
        for secret in (self.ops_consumer_key, self.ops_consumer_secret, self.epo_cursor_secret):
            if secret is not None:
                values.append(secret.get_secret_value())
        if self.has_credentials:
            assert self.ops_consumer_key is not None and self.ops_consumer_secret is not None
            pair = (
                f"{self.ops_consumer_key.get_secret_value()}:"
                f"{self.ops_consumer_secret.get_secret_value()}"
            )
            values.append(base64.b64encode(pair.encode()).decode())
        return values


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
