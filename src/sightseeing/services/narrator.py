"""Grounded Google Gemini tour guide narrator with deterministic fallback."""

from __future__ import annotations

import json
import logging
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from sightseeing.config import Settings
from sightseeing.models import HistoricalPOI, NarrationResult, PlaceContext

logger = logging.getLogger(__name__)


class _GeminiNarrationSchema(BaseModel):
    """Structured JSON schema enforced on Gemini text responses."""

    headline: str = Field(description="Short engaging title (max 80 chars) for this stop.")
    chat_summary: str = Field(
        description="Concise, engaging mobile chat briefing grounded strictly in provided facts (max 180 words)."
    )
    audio_script: str = Field(
        description="Natural spoken tour-guide script (35-60 seconds, plain prose without markdown or URLs)."
    )
    featured_pois: list[str] = Field(
        description="Exact names of the landmarks highlighted in this narration."
    )


def _format_location_label(place: PlaceContext | None, lang: str) -> str:
    if place is None:
        return "tu ubicación actual" if lang == "es" else "your current location"
    parts = [p for p in (place.road, place.neighborhood, place.city) if p]
    if parts:
        return ", ".join(parts[:3])
    return place.display_name


def _trim_sentences(text: str, max_chars: int = 320) -> str:
    cleaned = " ".join(text.split())
    if len(cleaned) <= max_chars:
        return cleaned
    cutoff = cleaned.rfind(".", 0, max_chars)
    if cutoff >= max_chars // 2:
        return cleaned[: cutoff + 1]
    return cleaned[: max_chars - 1].rstrip() + "…"


class GeminiNarrator:
    """Synthesizes engaging, non-hallucinating historical storytelling via Google Gemini."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: Any | None = None,
    ) -> None:
        self._settings = settings
        self._injected_client = client
        self._client: Any | None = client

    def _get_client(self) -> Any | None:
        if self._client is not None:
            return self._client
        if not self._settings.is_gemini_configured:
            return None
        self._client = genai.Client(api_key=self._settings.gemini_api_key)
        return self._client

    def _build_prompt(
        self,
        place: PlaceContext | None,
        pois: list[HistoricalPOI],
        lang: str,
        *,
        focus_single: bool,
    ) -> str:
        language_name = "Spanish" if lang == "es" else "English"
        location_label = _format_location_label(place, lang)

        fact_blocks: list[str] = []
        for idx, poi in enumerate(pois[:4], start=1):
            meta_parts: list[str] = [
                f"distance={round(poi.distance_m)}m",
                f"walk={poi.walking_minutes}min",
                f"bearing={poi.cardinal_direction}",
            ]
            if poi.relative_direction:
                meta_parts.append(f"relative={poi.relative_direction}")
            if poi.start_date:
                meta_parts.append(f"built={poi.start_date}")
            if poi.architect:
                meta_parts.append(f"architect={poi.architect}")
            if poi.heritage:
                meta_parts.append(f"heritage={poi.heritage}")
            facts = _trim_sentences(poi.summary, 850) if poi.summary else "Historic OpenStreetMap landmark."
            fact_blocks.append(
                f"{idx}. {poi.name} [{poi.category}] ({'; '.join(meta_parts)})\n"
                f"   Verified facts: {facts}"
            )

        mode_hint = (
            "Focus deeply on this single selected landmark."
            if focus_single
            else "Highlight the 1-3 most historically compelling nearby stops and mention where they are relative to the walker."
        )

        return (
            f"You are Sightseeing, a charismatic local historian walking beside a traveler in {location_label}.\n"
            f"Respond strictly in {language_name}.\n"
            "GROUNDING RULES (CRITICAL):\n"
            "- Use ONLY historical dates, names, architects, and facts present in the verified facts below.\n"
            "- Do NOT invent dates, historical figures, anecdotes, or architectural details.\n"
            "- Mention walking distances and directions naturally when helpful.\n"
            "- For audio_script: write warm, conversational spoken sentences with NO markdown, NO bullet points, NO emojis, and NO URLs.\n"
            f"- {mode_hint}\n\n"
            "VERIFIED LANDMARKS:\n"
            + "\n".join(fact_blocks)
        )

    def _build_fallback_narration(
        self,
        place: PlaceContext | None,
        pois: list[HistoricalPOI],
        lang: str,
    ) -> NarrationResult:
        location_label = _format_location_label(place, lang)

        if not pois:
            if lang == "es":
                msg = (
                    f"Estás en {location_label}, pero no encontré monumentos ni sitios históricos "
                    "documentados dentro del radio actual. Probá ampliar el radio con /radius 800 o "
                    "seguir caminando."
                )
                return NarrationResult(
                    headline=f"Sin hitos históricos cerca de {location_label}",
                    chat_summary=msg,
                    audio_script=msg,
                    provider="grounded-fallback",
                    featured_pois=[],
                )
            msg = (
                f"You are near {location_label}, but no documented historic landmarks were found "
                "within your current radius. Try expanding it with /radius 800 or keep walking."
            )
            return NarrationResult(
                headline=f"No historic landmarks near {location_label}",
                chat_summary=msg,
                audio_script=msg,
                provider="grounded-fallback",
                featured_pois=[],
            )

        featured = pois[:3]
        featured_names = [poi.name for poi in featured]
        lead = featured[0]

        if lang == "es":
            headline = f"Historia cerca de {location_label}" if len(featured) > 1 else lead.name
            chat_lines = [f"📍 Cerca de {location_label}:"]
            spoken_parts = [f"Estás cerca de {location_label}."]
            for poi in featured:
                direction = poi.relative_direction or f"hacia el {poi.cardinal_direction}"
                meta_bits = []
                if poi.start_date:
                    meta_bits.append(f"año {poi.start_date}")
                if poi.architect:
                    meta_bits.append(f"obra de {poi.architect}")
                meta_text = f" ({', '.join(meta_bits)})" if meta_bits else ""
                excerpt = (
                    _trim_sentences(poi.summary, 280)
                    if poi.summary
                    else f"Sitio catalogado como {poi.category}."
                )
                chat_lines.append(
                    f"• {poi.name}{meta_text} — a {round(poi.distance_m)} m ({direction}): {excerpt}"
                )
                spoken_parts.append(
                    f"A {round(poi.distance_m)} metros, {direction}, se encuentra {poi.name}{meta_text}. {excerpt}"
                )
            return NarrationResult(
                headline=headline,
                chat_summary="\n".join(chat_lines),
                audio_script=" ".join(spoken_parts),
                provider="grounded-fallback",
                featured_pois=featured_names,
            )

        headline = f"History near {location_label}" if len(featured) > 1 else lead.name
        chat_lines = [f"📍 Near {location_label}:"]
        spoken_parts = [f"You are near {location_label}."]
        for poi in featured:
            direction = poi.relative_direction or f"to the {poi.cardinal_direction}"
            meta_bits = []
            if poi.start_date:
                meta_bits.append(f"built {poi.start_date}")
            if poi.architect:
                meta_bits.append(f"by {poi.architect}")
            meta_text = f" ({', '.join(meta_bits)})" if meta_bits else ""
            excerpt = (
                _trim_sentences(poi.summary, 280)
                if poi.summary
                else f"Cataloged as a {poi.category}."
            )
            chat_lines.append(
                f"• {poi.name}{meta_text} — {round(poi.distance_m)} m away ({direction}): {excerpt}"
            )
            spoken_parts.append(
                f"About {round(poi.distance_m)} meters away, {direction}, stands {poi.name}{meta_text}. {excerpt}"
            )

        return NarrationResult(
            headline=headline,
            chat_summary="\n".join(chat_lines),
            audio_script=" ".join(spoken_parts),
            provider="grounded-fallback",
            featured_pois=featured_names,
        )

    async def narrate(
        self,
        place: PlaceContext | None,
        pois: list[HistoricalPOI],
        *,
        lang: str = "es",
        focus_single: bool = False,
    ) -> NarrationResult:
        """Generate grounded historical storytelling using Gemini with automatic fallback."""
        normalized_lang = "en" if lang.lower().startswith("en") else "es"
        if not pois:
            return self._build_fallback_narration(place, pois, normalized_lang)

        client = self._get_client()
        if client is None:
            return self._build_fallback_narration(place, pois, normalized_lang)

        prompt = self._build_prompt(place, pois, normalized_lang, focus_single=focus_single)
        try:
            response = await client.aio.models.generate_content(
                model=self._settings.gemini_text_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.4,
                    response_mime_type="application/json",
                    response_schema=_GeminiNarrationSchema,
                ),
            )
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, _GeminiNarrationSchema):
                data = parsed
            else:
                raw_text = (getattr(response, "text", None) or "").strip()
                data = _GeminiNarrationSchema.model_validate(json.loads(raw_text))

            return NarrationResult(
                headline=data.headline.strip(),
                chat_summary=data.chat_summary.strip(),
                audio_script=data.audio_script.strip(),
                provider=self._settings.gemini_text_model,
                featured_pois=data.featured_pois or [p.name for p in pois[:3]],
            )
        except Exception as exc:
            logger.warning("Gemini narration failed, using grounded fallback: %s", exc)
            return self._build_fallback_narration(place, pois, normalized_lang)
