from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"

    telegram_bot_token: str = ""
    admin_chat_id: str = ""
    admin_telegram_id: int = 0
    webhook_secret: str = ""
    public_webhook_url: str = ""

    # Web admin panel (/admin) — protected by HTTP Basic auth.
    # If the password is empty, the panel stays disabled (returns 503).
    admin_panel_username: str = "admin"
    admin_panel_password: str = ""

    database_url: str = "sqlite:///./data/store.db"

    store_name: str = "عالم الحاسوب"
    store_currency: str = "USD"
    # Optional USD -> YER exchange rate. Set to > 0 in Render (e.g. 530) to show
    # approximate Yemeni Rial prices alongside USD. Leave 0 to show USD only.
    usd_to_yer_rate: float = 0.0

    # Per-user AI rate limits (applied only to Gemini calls; admin is exempt).
    # Set to 0 to disable either limit.
    ai_rate_limit_per_min: int = 10
    ai_rate_limit_per_day: int = 80

    @property
    def normalized_database_url(self) -> str:
        url = self.database_url.strip()
        # Neon / Render may provide postgres:// or postgresql:// URLs.
        # SQLAlchemy's default PostgreSQL dialect is psycopg2, so force the
        # psycopg (v3) dialect explicitly: postgresql+psycopg://
        if url.startswith("postgres://"):
            return "postgresql+psycopg://" + url.removeprefix("postgres://")
        if url.startswith("postgresql://"):
            return "postgresql+psycopg://" + url.removeprefix("postgresql://")
        return url


settings = Settings()

# Ensure local data directory exists when using SQLite
if settings.normalized_database_url.startswith("sqlite:///./"):
    Path("data").mkdir(parents=True, exist_ok=True)
