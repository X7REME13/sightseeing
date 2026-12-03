"""Application settings loaded from environment variables and `.env`."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Typed configuration for the Sightseeing bot, AI guide, TTS, and web API."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    telegram_bot_token: str = ""
    telegram_mode: Literal["polling", "webhook"] = "polling"
    telegram_webhook_secret: str = ""

    gemini_api_key: str = ""
    gemini_text_model: str = "gemini-2.5-flash"
    gemini_tts_model: str = "gemini-2.5-flash-preview-tts"
    gemini_tts_voice: str = "Kore"

    tts_engine: Literal["auto", "gemini", "gtts", "disabled"] = "auto"

    public_base_url: str = "http://localhost:8000"
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)

    default_language: Literal["es", "en"] = "es"
    default_radius_m: int = Field(default=100, ge=30, le=3000)
    default_audio_mode: Literal["walking", "always", "off"] = "walking"
    min_move_distance_m: float = Field(default=20.0, ge=5.0, le=1000.0)
    max_gps_accuracy_m: float = Field(default=50.0, ge=10.0, le=1000.0)
    narration_cooldown_sec: int = Field(default=20, ge=0, le=3600)

    data_dir: Path = Path("data")
    log_level: str = "INFO"

    @field_validator("public_base_url")
    @classmethod
    def _strip_trailing_slash(cls, value: str) -> str:
        return value.rstrip("/")

    @field_validator("default_language", mode="before")
    @classmethod
    def _normalize_language(cls, value: str) -> str:
        normalized = str(value or "es").strip().lower()
        return "en" if normalized.startswith("en") else "es"

    @property
    def db_path(self) -> Path:
        """Path to the SQLite database file inside `data_dir`."""
        return self.data_dir / "sightseeing.db"

    @property
    def audio_cache_dir(self) -> Path:
        """Directory storing content-addressed OGG/MP3 audio files."""
        return self.data_dir / "audio"

    @property
    def is_telegram_configured(self) -> bool:
        """Return True when a non-empty Telegram bot token is present."""
        return bool(self.telegram_bot_token.strip())

    @property
    def is_gemini_configured(self) -> bool:
        """Return True when a non-empty Gemini API key is present."""
        return bool(self.gemini_api_key.strip())

    @property
    def has_public_https(self) -> bool:
        """Return True when `public_base_url` supports Telegram WebApp / Webhook HTTPS."""
        return self.public_base_url.lower().startswith("https://")
