"""Application settings loaded from environment variables."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

_INSECURE_SESSION_SECRETS = frozenset(
    {
        "",
        "dev-insecure-change-me-before-production",
        "change-me-to-a-long-random-secret",
    }
)


class Settings(BaseSettings):
    """Runtime configuration for CollectFlow."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "CollectFlow"
    public_base_url: str = "http://localhost:8000"
    tz: str = "Asia/Kolkata"

    database_url: str = "sqlite:///./collectflow.db"

    session_secret: str = "dev-insecure-change-me-before-production"
    cookie_secure: bool = False

    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_use_tls: bool = True
    smtp_from_email: str = "noreply@collectflow.local"

    demo_redirect_email: str = ""
    reminder_poll_minutes: int = 5

    @property
    def is_https(self) -> bool:
        """Return True when PUBLIC_BASE_URL uses HTTPS."""
        return self.public_base_url.strip().lower().startswith("https://")

    @property
    def effective_cookie_secure(self) -> bool:
        """Return True when session cookies must carry the Secure flag."""
        return self.cookie_secure or self.is_https

    def validate_production_security(self) -> None:
        """Refuse to boot with HTTPS PUBLIC_BASE_URL unless a strong SESSION_SECRET is set."""
        if not self.is_https:
            return
        secret = self.session_secret.strip()
        if secret in _INSECURE_SESSION_SECRETS or len(secret) < 16:
            raise RuntimeError(
                "SESSION_SECRET must be set to a strong random value (>=16 chars) "
                "when PUBLIC_BASE_URL starts with https://."
            )

    @property
    def normalized_database_url(self) -> str:
        """Normalize postgres:// and postgresql:// URLs to use psycopg v3."""
        url = self.database_url.strip()
        if url.startswith("postgres://"):
            return "postgresql+psycopg://" + url[len("postgres://") :]
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url[len("postgresql://") :]
        return url

    @property
    def is_sqlite(self) -> bool:
        """Return True when configured with a SQLite database."""
        return self.normalized_database_url.startswith("sqlite")


@lru_cache
def get_settings() -> Settings:
    """Return cached settings instance."""
    return Settings()
