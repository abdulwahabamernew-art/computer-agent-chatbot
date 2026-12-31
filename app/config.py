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
    webhook_secret: str = ""
    public_webhook_url: str = ""

    database_url: str = "sqlite:///./data/store.db"

    store_name: str = "عالم الحاسوب"
    store_currency: str = "USD"

    @property
    def normalized_database_url(self) -> str:
        url = self.database_url.strip()
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql://", 1)
        return url


settings = Settings()

# Ensure local data directory exists when using SQLite
if settings.normalized_database_url.startswith("sqlite:///./"):
    Path("data").mkdir(parents=True, exist_ok=True)
