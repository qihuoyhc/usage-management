from __future__ import annotations

from dataclasses import dataclass
from functools import lru_cache

from pydantic import Field, PositiveInt
from pydantic_settings import BaseSettings, SettingsConfigDict


@dataclass(frozen=True, slots=True)
class ProxyInstance:
    id: str
    name: str
    host: str
    port: int
    management_key: str
    queue: str
    usage_instance_id: str
    management_base_url: str | None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    cliproxy_host: str = Field(
        default="host.docker.internal", validation_alias="CLIPROXY_HOST"
    )
    cliproxy_port: PositiveInt = Field(
        default=8317, validation_alias="CLIPROXY_PORT"
    )
    cliproxy_management_key: str = Field(
        min_length=1, validation_alias="CLIPROXY_MANAGEMENT_KEY"
    )
    cliproxy_queue: str = Field(default="queue", validation_alias="CLIPROXY_QUEUE")
    cliproxy_management_base_url: str | None = Field(
        default=None, validation_alias="CLIPROXY_MANAGEMENT_BASE_URL"
    )
    cliproxy_instance1_name: str = Field(
        default="实例1", validation_alias="CLIPROXY_INSTANCE1_NAME"
    )
    cliproxy_instance1_enabled: bool = Field(
        default=True, validation_alias="CLIPROXY_INSTANCE1_ENABLED"
    )
    cliproxy_instance1_usage_instance_id: str = Field(
        default="instance1",
        validation_alias="CLIPROXY_INSTANCE1_USAGE_INSTANCE_ID",
    )
    cliproxy_instance2_enabled: bool = Field(
        default=False, validation_alias="CLIPROXY_INSTANCE2_ENABLED"
    )
    cliproxy_instance2_name: str = Field(
        default="实例2", validation_alias="CLIPROXY_INSTANCE2_NAME"
    )
    cliproxy_instance2_host: str = Field(
        default="host.docker.internal", validation_alias="CLIPROXY_INSTANCE2_HOST"
    )
    cliproxy_instance2_port: PositiveInt = Field(
        default=8318, validation_alias="CLIPROXY_INSTANCE2_PORT"
    )
    cliproxy_instance2_management_key: str | None = Field(
        default=None, validation_alias="CLIPROXY_INSTANCE2_MANAGEMENT_KEY"
    )
    cliproxy_instance2_queue: str = Field(
        default="queue", validation_alias="CLIPROXY_INSTANCE2_QUEUE"
    )
    cliproxy_instance2_usage_instance_id: str = Field(
        default="instance2",
        validation_alias="CLIPROXY_INSTANCE2_USAGE_INSTANCE_ID",
    )
    cliproxy_instance2_management_base_url: str | None = Field(
        default=None, validation_alias="CLIPROXY_INSTANCE2_MANAGEMENT_BASE_URL"
    )

    database_url: str = Field(
        default="sqlite:////data/usage.db", validation_alias="DATABASE_URL"
    )
    api_error_log_directory: str = Field(
        default="/upstream-logs/instance2",
        validation_alias="API_ERROR_LOG_DIRECTORY",
    )
    app_timezone: str = Field(
        default="Asia/Shanghai", validation_alias="APP_TIMEZONE"
    )

    admin_username: str = Field(default="admin", validation_alias="ADMIN_USERNAME")
    admin_password: str = Field(min_length=1, validation_alias="ADMIN_PASSWORD")
    session_secret: str = Field(min_length=32, validation_alias="SESSION_SECRET")
    cookie_secure: bool = Field(default=False, validation_alias="COOKIE_SECURE")

    port: PositiveInt = Field(default=9000, validation_alias="PORT")
    consumer_enabled: bool = Field(default=True, validation_alias="CONSUMER_ENABLED")
    consumer_idle_seconds: float = Field(
        default=0.5, gt=0, validation_alias="CONSUMER_IDLE_SECONDS"
    )
    account_health_auto_check_enabled: bool = Field(
        default=False, validation_alias="ACCOUNT_HEALTH_AUTO_CHECK_ENABLED"
    )
    account_health_interval_seconds: PositiveInt = Field(
        default=300, validation_alias="ACCOUNT_HEALTH_INTERVAL_SECONDS"
    )
    account_health_timeout_seconds: PositiveInt = Field(
        default=30, validation_alias="ACCOUNT_HEALTH_TIMEOUT_SECONDS"
    )

    def proxy_instances(self) -> tuple[ProxyInstance, ...]:
        instances = []
        if self.cliproxy_instance1_enabled:
            instances.append(
                ProxyInstance(
                    id="instance1",
                    name=self.cliproxy_instance1_name,
                    host=self.cliproxy_host,
                    port=int(self.cliproxy_port),
                    management_key=self.cliproxy_management_key,
                    queue=self.cliproxy_queue,
                    usage_instance_id=self.cliproxy_instance1_usage_instance_id,
                    management_base_url=self.cliproxy_management_base_url,
                )
            )
        if self.cliproxy_instance2_enabled:
            instances.append(
                ProxyInstance(
                    id="instance2",
                    name=self.cliproxy_instance2_name,
                    host=self.cliproxy_instance2_host,
                    port=int(self.cliproxy_instance2_port),
                    management_key=(
                        self.cliproxy_instance2_management_key
                        or self.cliproxy_management_key
                    ),
                    queue=self.cliproxy_instance2_queue,
                    usage_instance_id=self.cliproxy_instance2_usage_instance_id,
                    management_base_url=(
                        self.cliproxy_instance2_management_base_url
                        or f"http://{self.cliproxy_instance2_host}:{self.cliproxy_instance2_port}"
                    ),
                )
            )
        return tuple(instances)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

