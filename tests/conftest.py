"""Shared pytest fixtures for Sightseeing unit and integration tests."""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from sightseeing.config import Settings
from sightseeing.database import Database


@pytest.fixture
def tmp_settings(tmp_path: Path) -> Settings:
    """Return isolated Settings pointing to pytest's temporary directory."""
    return Settings(
        data_dir=tmp_path / "data",
        telegram_bot_token="",
        gemini_api_key="",
        tts_engine="auto",
        default_language="es",
        default_radius_m=400,
        min_move_distance_m=40.0,
        max_gps_accuracy_m=80.0,
        narration_cooldown_sec=45,
    )


@pytest_asyncio.fixture
async def db(tmp_settings: Settings) -> Database:
    """Provide an initialized SQLite WAL Database fixture."""
    database = Database(
        tmp_settings.db_path,
        default_language=tmp_settings.default_language,
        default_radius_m=tmp_settings.default_radius_m,
    )
    await database.init()
    try:
        yield database
    finally:
        await database.close()
