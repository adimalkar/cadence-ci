from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CADENCE_", env_file=".env", extra="ignore"
    )

    github_token: str = ""
    database_url: str = "postgresql://localhost/cadence"
    log_store: Path = Path("./data/logs")

    # HMAC-SHA256 secret shared with the GitHub App's webhook config. Required to run
    # the receiver at all -- there is no "insecure dev mode" fallback, because a
    # webhook endpoint that accepts unsigned payloads accepts payloads from anyone.
    webhook_secret: str = ""

    # Current rate card, versioned YYYYMMDD of its effective date. Bumped when GitHub
    # changes prices: hosted runners were cut up to 39% on 2026-01-01 (version 2026, named
    # for the year before a mid-year change made that scheme untenable). Card 20260301
    # erroneously priced self-hosted runners at $0.002/min based on a platform charge that
    # was postponed indefinitely and never took effect; card 20260901 (migration 008)
    # corrects the sentinel back to 0.0. Every finding records the version that produced
    # its dollar figure.
    rate_card_version: int = 20260901


settings = Settings()
