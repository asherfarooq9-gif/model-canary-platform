"""Configuration from environment variables. Missing or weak values stop the service at startup."""

from pathlib import Path
from typing import Annotated, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings

ApiKey = Annotated[SecretStr, Field(min_length=16)]
Seconds = Annotated[float, Field(gt=0)]


class CommonSettings(BaseSettings):
    metrics_port: int = 9090  # 0 turns the metrics server off


class ModelSettings(CommonSettings):
    model_version: str
    model_dir: Path = Path("models")


class PlatformSettings(CommonSettings):
    database_url: str
    model_urls: dict[str, str]  # version -> base URL, as JSON
    tick_s: Seconds = 1.0


class GatewaySettings(PlatformSettings):
    user_api_key: ApiKey
    feedback_api_key: ApiKey  # only for the system that knows the true outcomes
    model_timeout_s: Seconds = 1.0
    stale_after_s: Seconds = 15.0
    max_background: int = Field(default=200, ge=1)
    max_queue: int = Field(default=10_000, ge=1)
    canary_fallback_enabled: bool = True  # off only for the control experiment

    @model_validator(mode="after")
    def separate_keys(self) -> Self:
        if self.user_api_key == self.feedback_api_key:
            raise ValueError(
                "USER_API_KEY and FEEDBACK_API_KEY must differ, or clients could label themselves"
            )
        return self


class ControllerSettings(PlatformSettings):
    admin_api_key: ApiKey
