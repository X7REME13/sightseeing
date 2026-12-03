"""Tests for the grounded Gemini narrator and deterministic fallback."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sightseeing.config import Settings
from sightseeing.models import HistoricalPOI, PlaceContext
from sightseeing.services.narrator import GeminiNarrator, _GeminiNarrationSchema


def _sample_poi() -> HistoricalPOI:
    return HistoricalPOI(
        poi_key="wp:es:101",
        name="Cabildo de Buenos Aires",
        latitude=-34.6088,
        longitude=-58.3738,
        distance_m=120.0,
        bearing_deg=260.0,
        cardinal_direction="O",
        relative_direction="justo delante de vos",
        walking_minutes=1.5,
        category="historic",
        summary="El Cabildo fue construido en el siglo XVIII y fue escenario de la Revolución de Mayo en 1810.",
        start_date="1725",
    )


@pytest.mark.asyncio
async def test_narrator_fallback_without_gemini_key(tmp_settings: Settings) -> None:
    narrator = GeminiNarrator(tmp_settings)
    place = PlaceContext(display_name="Plaza de Mayo, Buenos Aires", city="Buenos Aires")
    result = await narrator.narrate(place, [_sample_poi()], lang="es")

    assert result.provider == "grounded-fallback"
    assert "Cabildo de Buenos Aires" in result.chat_summary
    assert "1810" in result.audio_script
    assert result.featured_pois == ["Cabildo de Buenos Aires"]


@pytest.mark.asyncio
async def test_narrator_handles_empty_pois(tmp_settings: Settings) -> None:
    narrator = GeminiNarrator(tmp_settings)
    result = await narrator.narrate(None, [], lang="en")
    assert result.provider == "grounded-fallback"
    assert "no documented historic landmarks" in result.chat_summary.lower()
    assert result.featured_pois == []


@pytest.mark.asyncio
async def test_narrator_uses_gemini_structured_output(tmp_settings: Settings) -> None:
    payload = _GeminiNarrationSchema(
        headline="Revolución frente al Cabildo",
        chat_summary="Frente a vos se alza el Cabildo de 1725, epicentro de 1810.",
        audio_script="Justo delante de vos se encuentra el histórico Cabildo de Buenos Aires.",
        featured_pois=["Cabildo de Buenos Aires"],
    )
    mock_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content=AsyncMock(return_value=SimpleNamespace(parsed=payload, text=""))
            )
        )
    )
    cfg = Settings(data_dir=tmp_settings.data_dir, gemini_api_key="test-key")
    narrator = GeminiNarrator(cfg, client=mock_client)
    result = await narrator.narrate(None, [_sample_poi()], lang="es")

    assert result.provider == cfg.gemini_text_model
    assert result.headline == "Revolución frente al Cabildo"
    assert "Cabildo" in result.audio_script
    mock_client.aio.models.generate_content.assert_awaited_once()
