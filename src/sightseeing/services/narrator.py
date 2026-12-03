"""Grounded Google Gemini tour guide narrator and 4-pillar spot dossier extractor."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from sightseeing.config import Settings
from sightseeing.models import HistoricalPOI, NarrationResult, PlaceContext, SpotHighlight

logger = logging.getLogger(__name__)

_ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff]+")
_WIKI_HEADING_INLINE_RE = re.compile(r"={2,6}\s*[^=\n]+\s*={2,6}")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+(?=[A-ZÁÉÍÓÚÑÜ0-9\"«(])")
_YEAR_ANY_RE = re.compile(r"\b(1[5-9]\d{2}|20[0-2]\d)\b")

_ARCH_SECTION_KEYS = (
    "arquitectura",
    "architecture",
    "diseño",
    "design",
    "construcción",
    "construction",
    "edificio",
    "building",
    "estructura",
    "structure",
    "características",
    "characteristics",
)
_HISTORY_SECTION_KEYS = ("historia", "history", "origen", "orígenes", "origins", "antecedentes")
_CURIOSITY_SECTION_KEYS = (
    "friso",
    "aguas danzantes",
    "fuente",
    "escultura",
    "esculturas",
    "monumento",
    "monumentos",
    "curiosidades",
    "detalles",
    "interior",
    "museo",
    "leyendas",
    "features",
    "art",
    "statues",
    "fountain",
    "trivia",
)
_VISITOR_SECTION_KEYS = ("visitas", "turismo", "visitor", "tours", "museum", "horarios")

_ARCH_TEXT_TERMS = (
    "estilo",
    "neoclás",
    "barroc",
    "gótic",
    "art déco",
    "art nouveau",
    "eclectic",
    "ecléct",
    "fachada",
    "cúpula",
    "diseñ",
    "proyect",
    "traza",
    "damero",
    "ingenier",
    "arquitect",
    "mármol",
    "bronce",
    "granito",
    "hierro",
    "ladrillo",
    "neoclassic",
    "baroque",
    "gothic",
    "facade",
    "dome",
    "architect",
    "marble",
    "bronze",
    "layout",
)
_HISTORY_TEXT_TERMS = (
    "terremoto",
    "inaugur",
    "fundad",
    "fundó",
    "revolución",
    "batalla",
    "siglo",
    "construid",
    "construy",
    "decreto",
    "cread",
    "virreinato",
    "independencia",
    "earthquake",
    "inaugurated",
    "founded",
    "built",
    "century",
    "revolution",
)
_CURIOSITY_TEXT_TERMS = (
    "friso",
    "bajorrelieve",
    "relieve",
    "escultur",
    "fuente",
    "aguas danzantes",
    "subterráne",
    "estatua",
    "reloj",
    "campana",
    "placa",
    "vitral",
    "mural",
    "récord",
    "único",
    "única",
    "curios",
    "símbolo",
    "alegor",
    "frieze",
    "bas-relief",
    "sculpture",
    "fountain",
    "underground",
    "statue",
    "stained glass",
    "mural",
)
_VISITOR_TEXT_TERMS = (
    "visita guiada",
    "visitas guiadas",
    "visitas turísticas",
    "recorrido",
    "espectáculo",
    "espectaculo",
    "museo",
    "entrada gratuita",
    "entrada libre",
    "abierto al público",
    "horarios",
    "guided tour",
    "guided tours",
    "museum",
    "free entry",
    "open to the public",
)
_OUTDOOR_CATEGORIES = (
    "plaza",
    "square",
    "park",
    "monument",
    "fountain",
    "artwork",
    "viewpoint",
    "memorial",
    "arch",
    "bridge",
    "puente",
)


class _GeminiNarrationSchema(BaseModel):
    """Structured JSON schema enforced on Gemini text responses."""

    headline: str = Field(description="Short engaging title (max 80 chars) for this stop.")
    chat_summary: str = Field(
        description="Concise readable overview grounded strictly in provided facts (max 220 words)."
    )
    audio_script: str = Field(
        description="Natural spoken tour-guide script (25-40 seconds, plain prose without markdown or URLs)."
    )
    featured_pois: list[str] = Field(
        description="Exact names of the landmarks highlighted in this narration."
    )
    spot_cards: list[SpotHighlight] = Field(
        default_factory=list,
        description="Structured 4-pillar travel dossiers for the top 1-2 featured landmarks.",
    )


def _clean_text(text: str) -> str:
    no_zw = _ZERO_WIDTH_RE.sub("", text or "")
    no_headings = _WIKI_HEADING_INLINE_RE.sub(" ", no_zw)
    return " ".join(no_headings.split()).strip()


def _split_sentences(text: str) -> list[str]:
    cleaned = _clean_text(text)
    if not cleaned:
        return []
    parts = [p.strip() for p in _SENTENCE_SPLIT_RE.split(cleaned) if p.strip()]
    return [p for p in parts if len(p) >= 20]


def _trim_sentences(text: str, max_chars: int = 280) -> str:
    cleaned = _clean_text(text)
    if len(cleaned) <= max_chars:
        return cleaned
    cutoff = cleaned.rfind(".", 0, max_chars)
    if cutoff >= max_chars // 2:
        return cleaned[: cutoff + 1]
    return cleaned[: max_chars - 1].rstrip() + "…"


def _join_unique_sentences(sentences: list[str], used: set[str], max_chars: int = 280) -> str | None:
    chosen: list[str] = []
    total = 0
    for sent in sentences:
        norm = sent.lower()
        if norm in used:
            continue
        added = len(sent) + (1 if chosen else 0)
        if chosen and total + added > max_chars:
            break
        if not chosen and len(sent) > max_chars:
            clipped = _trim_sentences(sent, max_chars)
            chosen.append(clipped)
            used.add(norm)
            break
        chosen.append(sent)
        used.add(norm)
        total += added
    return " ".join(chosen) if chosen else None


def _matching_sections(sections: dict[str, str], keywords: tuple[str, ...]) -> list[tuple[str, str]]:
    matched: list[tuple[str, str]] = []
    for heading, body in sections.items():
        low = heading.lower()
        if any(kw in low for kw in keywords):
            matched.append((heading, body))
    return matched


def _extract_spot_highlight(poi: HistoricalPOI, lang: str) -> SpotHighlight:
    """Build a 4-pillar grounded dossier directly from Wikipedia sections, Wikidata, and OSM tags."""
    direction = poi.relative_direction
    sections = poi.sections or {}
    full_pool_text = " ".join(sections.values()) if sections else (poi.full_text or poi.summary)
    all_sentences = _split_sentences(full_pool_text)
    used_sentences: set[str] = set()

    # 1. History
    history_candidates: list[str] = []
    for _, body in _matching_sections(sections, _HISTORY_SECTION_KEYS):
        history_candidates.extend(_split_sentences(body))
    if not history_candidates:
        intro_text = sections.get("intro") or poi.summary
        intro_sents = _split_sentences(intro_text)
        dated = [
            s for s in intro_sents
            if _YEAR_ANY_RE.search(s) or any(t in s.lower() for t in _HISTORY_TEXT_TERMS)
        ]
        history_candidates = dated or intro_sents
    if not history_candidates:
        history_candidates = [
            s for s in all_sentences
            if _YEAR_ANY_RE.search(s) or any(t in s.lower() for t in _HISTORY_TEXT_TERMS)
        ]
    history_text = _join_unique_sentences(history_candidates, used_sentences, max_chars=290)
    if not history_text and poi.summary:
        history_text = _join_unique_sentences(_split_sentences(poi.summary), used_sentences, max_chars=250)

    # 2. Architecture
    arch_bits: list[str] = []
    if poi.architectural_style:
        arch_bits.append(
            f"Estilo {poi.architectural_style}" if lang == "es" else f"{poi.architectural_style} style"
        )
    if poi.architect:
        arch_bits.append(
            f"obra de {poi.architect}" if lang == "es" else f"designed by {poi.architect}"
        )
    if poi.start_date:
        arch_bits.append(
            f"año {poi.start_date}" if lang == "es" else f"built {poi.start_date}"
        )
    if poi.material:
        arch_bits.append(
            f"material: {poi.material}" if lang == "es" else f"material: {poi.material}"
        )
    if poi.height_m is not None:
        arch_bits.append(
            f"{poi.height_m:g} m de altura" if lang == "es" else f"{poi.height_m:g} m tall"
        )
    if poi.heritage:
        arch_bits.append(
            f"patrimonio: {poi.heritage}" if lang == "es" else f"heritage: {poi.heritage}"
        )

    arch_candidates: list[str] = []
    for _, body in _matching_sections(sections, _ARCH_SECTION_KEYS):
        for sent in _split_sentences(body):
            if any(t in sent.lower() for t in _ARCH_TEXT_TERMS):
                arch_candidates.append(sent)
    if not arch_candidates:
        arch_candidates = [
            s for s in all_sentences if any(t in s.lower() for t in _ARCH_TEXT_TERMS)
        ]
    arch_prose = _join_unique_sentences(arch_candidates, used_sentences, max_chars=240)
    if arch_bits and arch_prose:
        architecture_text: str | None = f"{', '.join(arch_bits)}. {arch_prose}"
    elif arch_bits:
        architecture_text = ", ".join(arch_bits) + "."
    else:
        architecture_text = arch_prose

    # 3. Curiosity / Visual details to notice
    curiosity_candidates: list[str] = []
    for heading, body in _matching_sections(sections, _CURIOSITY_SECTION_KEYS):
        sents = _split_sentences(body)
        if sents:
            if heading.lower() not in ("características", "characteristics", "detalles"):
                curiosity_candidates.append(f"{heading}: {sents[0]}")
                curiosity_candidates.extend(sents[1:3])
            else:
                curiosity_candidates.extend(sents[:3])
    if not curiosity_candidates:
        curiosity_candidates = [
            s for s in all_sentences if any(t in s.lower() for t in _CURIOSITY_TEXT_TERMS)
        ]
    curiosity_prose = _join_unique_sentences(curiosity_candidates, used_sentences, max_chars=270)
    if poi.inscription:
        inscr_label = (
            f"Inscripción: «{poi.inscription}»" if lang == "es" else f'Inscription: "{poi.inscription}"'
        )
        curiosity_text: str | None = (
            f"{inscr_label}. {curiosity_prose}" if curiosity_prose else inscr_label
        )
    else:
        curiosity_text = curiosity_prose

    # 4. Visitor & Guided Tour Info
    visitor_parts: list[str] = []
    if poi.opening_hours:
        visitor_parts.append(
            f"Horarios: {poi.opening_hours}" if lang == "es" else f"Hours: {poi.opening_hours}"
        )
    if poi.fee:
        low_fee = poi.fee.strip().lower()
        if low_fee in ("no", "free", "0"):
            visitor_parts.append("Entrada gratuita" if lang == "es" else "Free admission")
        else:
            visitor_parts.append(
                f"Entrada: {poi.fee}" if lang == "es" else f"Admission: {poi.fee}"
            )
    if poi.guided_tours:
        visitor_parts.append(
            f"Visitas guiadas: {poi.guided_tours}"
            if lang == "es"
            else f"Guided tours: {poi.guided_tours}"
        )

    visitor_candidates: list[str] = []
    for _, body in _matching_sections(sections, _VISITOR_SECTION_KEYS):
        visitor_candidates.extend(_split_sentences(body))
    if not visitor_candidates:
        visitor_candidates = [
            s for s in all_sentences if any(t in s.lower() for t in _VISITOR_TEXT_TERMS)
        ]
    visitor_prose = _join_unique_sentences(visitor_candidates, used_sentences, max_chars=210)
    if visitor_prose:
        visitor_parts.append(visitor_prose)

    if poi.website:
        visitor_parts.append(
            f"Web oficial: {poi.website}" if lang == "es" else f"Official site: {poi.website}"
        )

    if not visitor_parts:
        cat_low = poi.category.lower()
        if any(k in cat_low for k in _OUTDOOR_CATEGORIES):
            visitor_parts.append(
                "Acceso público libre al aire libre las 24 h (consultá circuitos o visitas guiadas en turismo municipal)."
                if lang == "es"
                else "Open-air public landmark with 24/7 free exterior access (check local tourism office for guided walks)."
            )

    visitor_info_text = " · ".join(visitor_parts) if visitor_parts else None

    return SpotHighlight(
        name=poi.name,
        distance_m=round(poi.distance_m),
        direction=direction,
        address=poi.address or poi.street,
        latitude=poi.latitude,
        longitude=poi.longitude,
        architecture=architecture_text,
        history=history_text,
        curiosity=curiosity_text,
        visitor_info=visitor_info_text,
    )


def _format_spot_card_text(card: SpotHighlight, lang: str) -> str:
    dist_label = f"{round(card.distance_m)} m" if card.distance_m is not None else ""
    loc_suffix = f" — {dist_label}" if dist_label else ""
    if card.direction:
        loc_suffix += f" ({card.direction})"
    lines = [f"🏛️ {card.name}{loc_suffix}"]

    loc_parts: list[str] = []
    if card.address:
        loc_parts.append(card.address)
    if card.latitude is not None and card.longitude is not None:
        loc_parts.append(f"{card.latitude:.6f}, {card.longitude:.6f}")
    if loc_parts:
        label = "Ubicación" if lang == "es" else "Location"
        lines.append(f"• {label}: {' · '.join(loc_parts)}")

    if lang == "es":
        if card.architecture:
            lines.append(f"• Arquitectura: {card.architecture}")
        if card.history:
            lines.append(f"• Historia: {card.history}")
        if card.curiosity:
            lines.append(f"• Qué notar: {card.curiosity}")
        if card.visitor_info:
            lines.append(f"• Visitas y datos: {card.visitor_info}")
    else:
        if card.architecture:
            lines.append(f"• Architecture: {card.architecture}")
        if card.history:
            lines.append(f"• History: {card.history}")
        if card.curiosity:
            lines.append(f"• What to notice: {card.curiosity}")
        if card.visitor_info:
            lines.append(f"• Visits & tips: {card.visitor_info}")
    return "\n".join(lines)


def _format_location_label(place: PlaceContext | None, lang: str) -> str:
    if place is None:
        return "tu ubicación actual" if lang == "es" else "your current location"
    parts = [p for p in (place.road, place.neighborhood, place.city) if p]
    if parts:
        return ", ".join(parts[:3])
    return place.display_name


def _pick_featured_pois(pois: list[HistoricalPOI], limit: int = 2) -> list[HistoricalPOI]:
    """Prefer landmarks with documented history/architecture over empty OSM stub pins."""
    informative = [
        p for p in pois
        if len(p.summary or "") >= 40
        or p.full_text
        or p.architectural_style
        or p.architect
        or p.heritage
    ]
    if informative:
        return informative[:limit]
    return pois[:limit]


class GeminiNarrator:
    """Synthesizes grounded 4-pillar historical dossiers via Google Gemini or deterministic extractor."""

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
        for idx, poi in enumerate(pois[:2], start=1):
            meta_parts: list[str] = [
                f"distance={round(poi.distance_m)}m",
                f"walk={poi.walking_minutes}min",
                f"bearing={poi.cardinal_direction}",
            ]
            if poi.relative_direction:
                meta_parts.append(f"relative={poi.relative_direction}")
            if poi.architectural_style:
                meta_parts.append(f"style={poi.architectural_style}")
            if poi.start_date:
                meta_parts.append(f"built={poi.start_date}")
            if poi.architect:
                meta_parts.append(f"architect={poi.architect}")
            if poi.material:
                meta_parts.append(f"material={poi.material}")
            if poi.height_m is not None:
                meta_parts.append(f"height={poi.height_m}m")
            if poi.heritage:
                meta_parts.append(f"heritage={poi.heritage}")
            if poi.opening_hours:
                meta_parts.append(f"hours={poi.opening_hours}")
            if poi.fee:
                meta_parts.append(f"fee={poi.fee}")
            if poi.guided_tours:
                meta_parts.append(f"guided_tours={poi.guided_tours}")
            if poi.website:
                meta_parts.append(f"website={poi.website}")
            if poi.inscription:
                meta_parts.append(f"inscription={poi.inscription}")

            if poi.sections:
                section_dump = "\n".join(
                    f"   [{sec}]: {_trim_sentences(body, 550)}"
                    for sec, body in list(poi.sections.items())[:6]
                )
            else:
                section_dump = f"   [summary]: {_trim_sentences(poi.full_text or poi.summary, 1600)}"

            fact_blocks.append(
                f"{idx}. {poi.name} [{poi.category}] ({'; '.join(meta_parts)})\n{section_dump}"
            )

        mode_hint = (
            "Focus deeply on this single selected landmark."
            if focus_single
            else "Build rich SpotHighlight cards for ONLY the 1-2 closest visible landmarks within sight."
        )

        return (
            f"You are Sightseeing, an expert local art historian and tour guide walking beside a traveler in {location_label}.\n"
            f"Respond strictly in {language_name}.\n"
            "GROUNDING RULES (CRITICAL):\n"
            "- Use ONLY dates, architects, styles, artworks, curiosities, hours, and facts present in the verified sources below.\n"
            "- Do NOT invent opening hours, ticket prices, guided tour schedules, or historical facts.\n"
            "- Populate `spot_cards` with 4 clear pillars per landmark (leave any unsupported field null):\n"
            "  * `architecture`: architectural style, architect/engineer, construction year, materials, notable silhouette\n"
            "  * `history`: founding story, key events, or urban transformation\n"
            "  * `curiosity`: specific visual detail to spot on-site (friezes, sculptures, fountains, underground museum, inscriptions, hidden quirks)\n"
            "  * `visitor_info`: verified hours, fees, guided tours, website, or free outdoor public access note\n"
            "- For `audio_script`: write warm, natural spoken prose (~25-35 seconds) highlighting the best history + 1 visual detail to look at, with NO markdown, NO bullets, NO emojis, and NO URLs.\n"
            f"- {mode_hint}\n\n"
            "VERIFIED LANDMARKS:\n"
            + "\n\n".join(fact_blocks)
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
                    f"Estás en {location_label}, pero no encontré hitos históricos documentados en esta cuadra "
                    "(dentro del radio actual). Seguí caminando o ampliá el radio con /radius 200."
                )
                return NarrationResult(
                    headline=f"Sin hitos en esta cuadra ({location_label})",
                    chat_summary=msg,
                    audio_script=msg,
                    provider="grounded-fallback",
                    featured_pois=[],
                    spot_cards=[],
                )
            msg = (
                f"You are near {location_label}, but no documented historic landmarks are on this block "
                "within your current radius. Keep walking or expand it with /radius 200."
            )
            return NarrationResult(
                headline=f"No landmarks on this block near {location_label}",
                chat_summary=msg,
                audio_script=msg,
                provider="grounded-fallback",
                featured_pois=[],
                spot_cards=[],
            )

        featured = _pick_featured_pois(pois, limit=2)
        featured_names = [poi.name for poi in featured]
        spot_cards = [_extract_spot_highlight(poi, lang) for poi in featured]
        lead = featured[0]
        lead_card = spot_cards[0]

        if lang == "es":
            headline = f"A la vista en {location_label}" if len(featured) > 1 else lead.name
            chat_blocks = [f"👀 A la vista cerca de {location_label}:"]
            for card in spot_cards:
                chat_blocks.append(_format_spot_card_text(card, "es"))

            spoken_loc = f"A {round(lead.distance_m)} metros"
            if lead_card.direction:
                spoken_loc += f" {lead_card.direction}"
            if lead_card.address:
                spoken_loc += f", en {lead_card.address},"
            else:
                spoken_loc += " de tu posición"
            spoken_parts = [f"{spoken_loc} está {lead.name}."]
            if lead_card.architecture:
                spoken_parts.append(_trim_sentences(lead_card.architecture, 140))
            if lead_card.history:
                spoken_parts.append(_trim_sentences(lead_card.history, 160))
            if lead_card.curiosity:
                spoken_parts.append(_trim_sentences(lead_card.curiosity, 150))

            return NarrationResult(
                headline=headline,
                chat_summary="\n\n".join(chat_blocks),
                audio_script=" ".join(spoken_parts)[:520],
                provider="grounded-fallback",
                featured_pois=featured_names,
                spot_cards=spot_cards,
            )

        headline = f"In sight near {location_label}" if len(featured) > 1 else lead.name
        chat_blocks = [f"👀 Within sight near {location_label}:"]
        for card in spot_cards:
            chat_blocks.append(_format_spot_card_text(card, "en"))

        spoken_loc = f"{round(lead.distance_m)} meters"
        if lead_card.direction:
            spoken_loc += f" {lead_card.direction}"
        else:
            spoken_loc += " away"
        if lead_card.address:
            spoken_loc += f", at {lead_card.address},"
        spoken_parts = [f"{spoken_loc} stands {lead.name}."]
        if lead_card.architecture:
            spoken_parts.append(_trim_sentences(lead_card.architecture, 140))
        if lead_card.history:
            spoken_parts.append(_trim_sentences(lead_card.history, 160))
        if lead_card.curiosity:
            spoken_parts.append(_trim_sentences(lead_card.curiosity, 150))

        return NarrationResult(
            headline=headline,
            chat_summary="\n\n".join(chat_blocks),
            audio_script=" ".join(spoken_parts)[:520],
            provider="grounded-fallback",
            featured_pois=featured_names,
            spot_cards=spot_cards,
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

        target_pois = _pick_featured_pois(pois, limit=2)
        prompt = self._build_prompt(place, target_pois, normalized_lang, focus_single=focus_single)
        try:
            response = await client.aio.models.generate_content(
                model=self._settings.gemini_text_model,
                contents=prompt,
                config=types.GenerateContentConfig(
                    temperature=0.35,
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

            spot_cards = data.spot_cards or [
                _extract_spot_highlight(p, normalized_lang) for p in target_pois
            ]
            by_norm_name = {p.name.strip().lower(): p for p in target_pois}
            for idx, card in enumerate(spot_cards):
                matched = by_norm_name.get(card.name.strip().lower())
                if matched is None and idx < len(target_pois):
                    matched = target_pois[idx]
                if matched is not None:
                    card.address = card.address or matched.address or matched.street
                    card.latitude = matched.latitude
                    card.longitude = matched.longitude
            return NarrationResult(
                headline=data.headline.strip(),
                chat_summary=data.chat_summary.strip(),
                audio_script=data.audio_script.strip(),
                provider=self._settings.gemini_text_model,
                featured_pois=data.featured_pois or [p.name for p in pois[:2]],
                spot_cards=spot_cards,
            )
        except Exception as exc:
            logger.warning("Gemini narration failed, using grounded fallback: %s", exc)
            return self._build_fallback_narration(place, pois, normalized_lang)
