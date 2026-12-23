from pathlib import Path
from typing import Literal

from pydantic import DirectoryPath, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from core.domain.space import Space
from core.mail.models import DEFAULT_WINDOW_DAYS, MAX_WINDOW_DAYS

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR"]


class Settings(BaseSettings):
    """Settings shared by every process. Read from AF_* environment variables."""

    model_config = SettingsConfigDict(env_prefix="AF_", extra="ignore", frozen=True)

    env: Literal["local", "ci", "production"] = "local"
    log_level: LogLevel = "INFO"
    redis_url: SecretStr
    temporal_address: str = "localhost:7233"
    check_timeout_s: float = Field(default=2.0, gt=0, le=30)


class GatewaySettings(Settings):
    host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    # The gateway serves both spaces, so it holds one gateway role per space (Space.gateway_db_role)
    # and never the owner or a worker's role (ADR 0002).
    database_url_personal: SecretStr
    database_url_synaption: SecretStr
    # One bearer token per space (PLAN G10). A request acts in the space of its token.
    gateway_token_personal: SecretStr = Field(min_length=32)
    gateway_token_synaption: SecretStr = Field(min_length=32)

    def tokens(self) -> dict[Space, SecretStr]:
        return {
            Space.PERSONAL: self.gateway_token_personal,
            Space.SYNAPTION: self.gateway_token_synaption,
        }

    def database_urls(self) -> dict[Space, SecretStr]:
        return {
            Space.PERSONAL: self.database_url_personal,
            Space.SYNAPTION: self.database_url_synaption,
        }


class WorkerSettings(Settings):
    space: Space
    # Must log in as this space's role (Space.db_role); readiness fails otherwise.
    database_url: SecretStr
    health_host: str = "127.0.0.1"
    health_port: int = Field(default=8081, ge=0, le=65535)
    # The private configuration. A worker is given only its own space's folder of it, and
    # the gateway none at all (docs/ORCHESTRATION.md).
    config_dir: DirectoryPath
    # This space's own key (ADR 0002). Without one the worker starts and every run fails at
    # its first model call with `llm_not_configured`.
    anthropic_api_key: SecretStr | None = None

    # This space's key for secrets stored in the database, as `<version>:<base64 key>`
    # entries separated by commas (ADR 0005). Without it no mailbox can be authorised.
    kek: SecretStr | None = None
    # This space's own Google Cloud project (docs/GOOGLE_OAUTH.md). Without it a Google
    # mailbox cannot be authorised.
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    # The app-specific password of this space's iCloud mailbox (ADR 0005). It is read from
    # here and kept nowhere else. Without it an iCloud mailbox is not synced.
    icloud_app_password: SecretStr | None = None
    # The token of this space's own Telegram bot (docs/MESSAGING.md). Without it the
    # space has no Telegram channel and says nothing through one. It is never logged and
    # never leaves the worker.
    telegram_token: SecretStr | None = None
    # The keys the markets are read with (docs/MARKETS.md), each free and each optional.
    # Without one, what that source publishes is not told, or not checked and so not told.
    eodhd_api_key: SecretStr | None = None
    fred_api_key: SecretStr | None = None
    eia_api_key: SecretStr | None = None
    # A folder of the owner's computer that reports are written into (the job
    # applications, SPEC 5.4). Without one no report is written.
    reports_dir: Path | None = None
    # How far back a mailbox is copied, in days (docs/MAIL_SYNC.md). What is older than
    # this was never copied, so no tool, no digest and no job tracker can find it.
    # Raising it has the mailbox copied again from the new day on, once.
    mail_window_days: int = Field(default=DEFAULT_WINDOW_DAYS, ge=1, le=MAX_WINDOW_DAYS)

    @field_validator(
        "anthropic_api_key",
        "kek",
        "google_client_id",
        "google_client_secret",
        "icloud_app_password",
        "telegram_token",
        "eodhd_api_key",
        "fred_api_key",
        "eia_api_key",
        "reports_dir",
        mode="before",
    )
    @classmethod
    def _empty_is_absent(cls, value: object) -> object:
        # Compose passes an unset key on as an empty variable.
        return None if isinstance(value, str) and not value.strip() else value

    # Where the image keeps the embedding model (ADR 0004). Nothing is downloaded at run time.
    embedding_models_dir: Path = Path("/opt/af/models")
