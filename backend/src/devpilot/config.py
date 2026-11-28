import os
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

PROJECT_ROOT = Path(os.environ.get("PROJECT_ROOT", Path(__file__).resolve().parents[3]))


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env", extra="ignore", hide_input_in_errors=True
    )

    app_env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    database_url: SecretStr
    redis_url: SecretStr
    cookie_secure: bool = False
    session_ttl_seconds: int = Field(default=43200, ge=60, le=604800)
    allowed_origins: str = "http://localhost:5103,http://127.0.0.1:5103"
    login_account_limit: int = Field(default=10, ge=1, le=100)
    login_ip_limit: int = Field(default=30, ge=1, le=300)
    login_window_seconds: int = Field(default=300, ge=1, le=3600)
    auth_rate_prefix: str = "devpilot:auth:login"
    upload_root: Path = Path("var/uploads")
    max_upload_mb: int = Field(default=20, ge=1, le=20)
    max_pdf_pages: int = Field(default=300, ge=1, le=300)
    max_space_documents: int = Field(default=200, ge=1, le=200)
    max_space_chunks: int = Field(default=10000, ge=1, le=10000)
    index_batch_size: int = Field(default=16, ge=1, le=128)
    index_batch_timeout_seconds: float = Field(default=60, gt=0, le=240)
    job_heartbeat_seconds: float = Field(default=10, gt=0, le=10)
    job_stale_seconds: float = Field(default=60, ge=30, le=900)
    job_max_recoveries: int = Field(default=3, ge=1, le=10)
    execution_lock_root: Path = Path("var/execution-locks")
    event_retention_days: int = Field(default=30, ge=1, le=365)
    job_queue_prefix: str = Field(default="devpilot:", min_length=1, max_length=120)
    bm25_cache_entries: int = Field(default=8, ge=0, le=8)
    bm25_cache_mb: int = Field(default=256, ge=0, le=256)
    retrieval_cache_prefix: str = "devpilot:retrieval:"
    rerank_timeout_seconds: float = Field(default=20, gt=0, le=60)
    rag_max_output_tokens: int = Field(default=1600, ge=256, le=3000)
    agent_max_steps: int = Field(default=8, ge=1, le=8)
    agent_max_tools: int = Field(default=12, ge=1, le=12)
    agent_max_model_requests: int = Field(default=12, ge=1, le=12)
    agent_max_tokens: int = Field(default=30000, ge=512, le=30000)
    agent_max_output_tokens: int = Field(default=2000, ge=128, le=2000)
    agent_timeout_seconds: float = Field(default=300, gt=0, le=300)
    agent_tool_timeout_seconds: float = Field(default=10, gt=0, le=10)

    @property
    def origin_set(self) -> set[str]:
        return {item.strip() for item in self.allowed_origins.split(",") if item.strip()}

    @model_validator(mode="after")
    def validate_cookie_policy(self) -> "Settings":
        if self.app_env == "production" and not self.cookie_secure:
            raise ValueError("Production requires COOKIE_SECURE=true")
        for origin in self.origin_set:
            url = urlsplit(origin)
            if (
                url.scheme not in {"http", "https"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or url.path
                or (self.app_env == "production" and url.scheme != "https")
            ):
                raise ValueError("ALLOWED_ORIGINS requires exact origins without paths")
        if not self.origin_set:
            raise ValueError("ALLOWED_ORIGINS cannot be empty")
        return self

    llm_provider: Literal["", "deepseek", "openai-compatible"] = ""
    llm_base_url: str = ""
    llm_model: str = ""
    llm_api_key: SecretStr = SecretStr("")
    llm_timeout_seconds: float = Field(default=60, gt=0, le=300)
    llm_max_retries: int = Field(default=2, ge=0, le=3)
    llm_max_concurrency: int = Field(default=2, ge=1, le=8)
    price_table_path: Path | None = None
    embedding_provider: Literal["", "fastembed"] = ""
    embedding_model: str = ""
    embedding_dim: int = Field(default=1024, gt=0, le=4096)
    embedding_profile: str = "unconfigured"
    embedding_cache_dir: Path = PROJECT_ROOT / "var/models/fastembed"
    embedding_model_path: Path | None = None
    embedding_model_sha256: str = ""

    @field_validator("embedding_model_path", "price_table_path", mode="before")
    @classmethod
    def optional_model_path(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("llm_base_url")
    @classmethod
    def validate_model_url(cls, value: str) -> str:
        if not value:
            return value
        try:
            url = urlsplit(value)
            if (
                url.scheme not in {"https", "http"}
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
            ):
                raise ValueError
            if url.scheme == "http" and url.hostname not in {"localhost", "127.0.0.1", "::1"}:
                raise ValueError
            _ = url.port
        except ValueError:
            raise ValueError(
                "LLM_BASE_URL requires HTTPS, or loopback HTTP, without credentials"
            ) from None
        return value.rstrip("/")

    @field_validator("database_url")
    @classmethod
    def validate_database_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = make_url(value.get_secret_value())
            valid = url.drivername == "postgresql+psycopg" and url.host and url.database
            if not valid or (url.port is not None and not 0 < url.port < 65536):
                raise ValueError
        except Exception:
            raise ValueError("DATABASE_URL must be a valid postgresql+psycopg URL") from None
        return value

    @field_validator("redis_url")
    @classmethod
    def validate_redis_url(cls, value: SecretStr) -> SecretStr:
        try:
            url = urlsplit(value.get_secret_value())
            if url.scheme not in {"redis", "rediss"} or not url.hostname:
                raise ValueError
            if url.port is not None and not 0 < url.port < 65536:
                raise ValueError
            if url.path not in {"", "/"} and int(url.path[1:]) < 0:
                raise ValueError
        except ValueError:
            raise ValueError("REDIS_URL must be a valid redis/rediss URL") from None
        return value


@lru_cache
def get_settings() -> Settings:
    return Settings.model_validate({})
