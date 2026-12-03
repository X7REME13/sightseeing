"""Tests for the grounded Gemini narrator and deterministic fallback."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sightseeing.config import Settings
from sightseeing.models import HistoricalPOI, PlaceContext, SpotHighlight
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
    assert len(result.spot_cards) == 1
    mock_client.aio.models.generate_content.assert_awaited_once()


@pytest.mark.asyncio
async def test_narrator_extracts_four_pillar_dossier_from_sections_and_tags(
    tmp_settings: Settings,
) -> None:
    poi = HistoricalPOI(
        poi_key="wp:es:280781",
        name="Plaza Independencia (Mendoza)",
        latitude=-32.8901,
        longitude=-68.8449,
        distance_m=140.0,
        bearing_deg=270.0,
        cardinal_direction="O",
        walking_minutes=1.7,
        category="plaza",
        address="Patricias Mendocinas 1100, Ciudad de Mendoza",
        summary="La Plaza Independencia es un espacio urbano inaugurado en 1863.",
        architect="Julio Balloffet",
        architectural_style="neoclásico",
        start_date="1863",
        heritage="Patrimonio Provincial",
        opening_hours="24/7",
        guided_tours="Circuitos guiados diarios desde la oficina de turismo",
        website="https://ciudaddemendoza.gob.ar",
        full_text=(
            "La Plaza Independencia fue inaugurada en 1863. "
            "Luego del terremoto de 1861, el ingeniero Julio Balloffet proyectó la nueva traza en damero. "
            "En el centro se luce una fuente de aguas danzantes y debajo funciona el Museo Municipal de Arte Moderno."
        ),
        sections={
            "intro": "La Plaza Independencia es un espacio urbano inaugurado en 1863.",
            "Historia": (
                "Luego del terremoto de 1861 que devastó la ciudad antigua, "
                "el ingeniero Julio Balloffet diseñó la reconstrucción con traza en damero y cinco plazas."
            ),
            "Friso": (
                "En la parte posterior de la fuente central destaca un friso en bajorrelieve de la escultora Eliana Molinelli."
            ),
            "Aguas Danzantes": (
                "La fuente principal ofrece un espectáculo nocturno de aguas danzantes acompañado de música clásica."
            ),
        },
    )

    narrator = GeminiNarrator(tmp_settings)
    place = PlaceContext(display_name="Sarmiento, Ciudad de Mendoza", city="Ciudad de Mendoza")
    result = await narrator.narrate(place, [poi], lang="es")

    assert result.provider == "grounded-fallback"
    assert len(result.spot_cards) == 1
    card = result.spot_cards[0]
    assert isinstance(card, SpotHighlight)
    assert card.address == "Patricias Mendocinas 1100, Ciudad de Mendoza"
    assert card.latitude == poi.latitude
    assert card.longitude == poi.longitude
    assert card.direction is None
    assert "Patricias Mendocinas 1100" in result.audio_script
    assert "hacia el O" not in result.audio_script
    assert card.architecture is not None and "neoclásico" in card.architecture
    assert card.history is not None and "1861" in card.history
    assert card.curiosity is not None and ("Friso" in card.curiosity or "Aguas Danzantes" in card.curiosity)
    assert card.visitor_info is not None and "Circuitos guiados" in card.visitor_info
    assert "Arquitectura" in result.chat_summary
    assert "Historia" in result.chat_summary
    assert "Qué notar" in result.chat_summary
    assert "Visitas y datos" in result.chat_summary


@pytest.mark.asyncio
async def test_narrator_gemini_spot_cards_preserved(tmp_settings: Settings) -> None:
    card = SpotHighlight(
        name="Cabildo de Buenos Aires",
        distance_m=120.0,
        direction="justo delante de vos",
        architecture="Estilo colonial neoclásico diseñado por Andrés Blanqui en 1725.",
        history="Fue sede de los históricos debates de la Revolución de Mayo en 1810.",
        curiosity="Notá que sus arcos laterales fueron recortados al abrir la Avenida de Mayo.",
        visitor_info="Museo abierto de miércoles a domingo con visitas guiadas.",
    )
    payload = _GeminiNarrationSchema(
        headline="Cabildo histórico",
        chat_summary="Resumen del Cabildo.",
        audio_script="Delante tuyo está el Cabildo de Buenos Aires.",
        featured_pois=["Cabildo de Buenos Aires"],
        spot_cards=[card],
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

    assert len(result.spot_cards) == 1
    assert result.spot_cards[0].curiosity == card.curiosity
    assert result.spot_cards[0].visitor_info == card.visitor_info
