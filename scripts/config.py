"""Environment driven settings for the standalone business profile extractor.

Values are read from ``scripts/.env`` and then ``./.env``; real environment variables override both.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

SCRIPTS_ROOT = Path(__file__).resolve().parent


class ServiceSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(SCRIPTS_ROOT / ".env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    openai_api_key: SecretStr | None = None
    openai_model: str = Field(default="gpt-6-luna", min_length=1)
    openai_search_context_size: Literal["low", "medium", "high"] = "high"
    openai_request_timeout_seconds: float = Field(default=200, gt=0)

    profiles_dir: Path = Path("profiles")
    kb_dir: Path = Path("kb")

    @field_validator("openai_api_key", mode="after")
    @classmethod
    def blank_key_is_unset(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().strip():
            return None
        return value


def script_path(value: Path) -> Path:
    """Resolve an output path against the scripts directory so results always land in scripts/."""
    return value if value.is_absolute() else SCRIPTS_ROOT / value


@lru_cache
def get_settings() -> ServiceSettings:
    return ServiceSettings()
