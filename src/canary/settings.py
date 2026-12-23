"""Configuration from environment variables. Missing or weak values stop the service at startup."""

from pathlib import Path
from typing import Annotated

from pydantic import Field, SecretStr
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
    model_timeout_s: Seconds = 1.0
    stale_after_s: Seconds = 15.0
    max_background: int = Field(default=200, ge=1)
    max_queue: int = Field(default=10_000, ge=1)
    canary_fallback_enabled: bool = True  # off only for the control experiment


class ControllerSettings(PlatformSettings):
    admin_api_key: ApiKey
    initial_stable: str
