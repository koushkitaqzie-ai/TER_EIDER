from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CTS_", env_file=".env", extra="ignore")

    role: Literal["api", "feed", "engine", "alert"] = "api"
    env: Literal["development", "staging", "production"] = "development"
    log_level: str = "INFO"

    database_url: str = "postgresql+psycopg://cts:cts@localhost:5432/cts"
    test_database_url: str = "postgresql+psycopg://cts:cts@localhost:5432/cts_test"

    secret_key: str = Field(min_length=32)
    session_ttl_hours: int = Field(default=12, ge=1, le=168)
    cors_origins: str = "http://localhost:5173"

    seed_email: str = "owner@example.invalid"
    seed_password: str = Field(default="change-me-change-me", min_length=12)

    db_pool_size: int = Field(default=10, ge=2, le=50)
    db_max_overflow: int = Field(default=5, ge=0, le=50)

    @field_validator("secret_key")
    @classmethod
    def _refuse_placeholder(cls, v: str) -> str:
        if v.startswith("generate-with-"):
            raise ValueError("CTS_SECRET_KEY is still the placeholder from .env.example")
        return v

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def cookie_secure(self) -> bool:
        return self.env != "development"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
