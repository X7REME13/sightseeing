"""Concurrent multi-source POI aggregator fusing Wikipedia, Overpass, and Nominatim."""

from __future__ import annotations

import asyncio
import logging

from sightseeing.geo import (
    bearing_to_cardinal,
    estimate_walking_minutes,
    haversine_distance_m,
    initial_bearing_deg,
    normalize_poi_name,
    relative_direction,
)
from sightseeing.models import Coordinates, HistoricalPOI, PlaceContext
from sightseeing.services.nominatim import NominatimService
from sightseeing.services.overpass import OverpassCandidate, OverpassService
from sightseeing.services.wikipedia import WikipediaCandidate, WikipediaService

logger = logging.getLogger(__name__)

_HISTORIC_KEYWORDS = (
    "monument",
    "palace",
    "palacio",
    "cathedral",
    "catedral",
    "basilica",
    "church",
    "iglesia",
    "museum",
    "museo",
    "plaza",
    "square",
    "cabildo",
    "castle",
    "castillo",
    "fort",
    "memorial",
    "historic",
    "heritage",
    "ruins",
    "theater",
    "teatro",
    "obelisk",
    "obelisco",
    "arch",
    "bridge",
    "puente",
)


_MACRO_ENTITY_PREFIXES = (
    "area metropolitana",
    "metropolitan area",
    "gran ",
    "provincia de",
    "province of",
    "ciudad autonoma",
    "ciudad de ",
    "city of ",
    "comuna ",
    "departamento ",
    "municipio ",
)


def _significant_tokens(name: str) -> set[str]:
    return {tok for tok in normalize_poi_name(name).split() if len(tok) >= 4}


def _is_macro_region(title: str, place: PlaceContext | None = None) -> bool:
    norm = normalize_poi_name(title)
    if any(norm.startswith(prefix) for prefix in _MACRO_ENTITY_PREFIXES):
        return True
    if place and place.city:
        city_norm = normalize_poi_name(place.city)
        if city_norm:
            stripped_city = city_norm.removeprefix("ciudad de ").strip()
            if norm in {city_norm, stripped_city} or norm.startswith(f"{stripped_city} "):
                return True
    return False


def _matches_osm_to_wiki(osm: OverpassCandidate, wiki: WikipediaCandidate) -> bool:
    osm_norm = normalize_poi_name(osm.name)
    wiki_norm = normalize_poi_name(wiki.title)
    if not osm_norm or not wiki_norm:
        return False
    if osm_norm == wiki_norm or osm_norm in wiki_norm or wiki_norm in osm_norm:
        return True

    if osm.wikipedia_tag and ":" in osm.wikipedia_tag:
        _, tag_title = osm.wikipedia_tag.split(":", 1)
        if normalize_poi_name(tag_title) == wiki_norm:
            return True

    dist = haversine_distance_m(osm.latitude, osm.longitude, wiki.latitude, wiki.longitude)
    if dist <= 45.0:
        shared = _significant_tokens(osm.name) & _significant_tokens(wiki.title)
        if shared:
            return True
    return False


def _infer_category(title: str, summary: str, fallback: str = "landmark") -> str:
    combined = f"{title} {summary[:250]}".lower()
    for kw in _HISTORIC_KEYWORDS:
        if kw in combined:
            return kw
    return fallback


def _score_poi(
    distance_m: float,
    radius_m: int,
    *,
    title: str = "",
    place: PlaceContext | None = None,
    has_wiki_summary: bool,
    summary_len: int,
    has_heritage: bool,
    has_osm_history: bool,
) -> float:
    proximity = max(0.0, 1.0 - (distance_m / max(40.0, float(radius_m)))) * 100.0
    wiki_bonus = 18.0 if has_wiki_summary else 0.0
    depth_bonus = min(10.0, summary_len / 140.0)
    heritage_bonus = 14.0 if has_heritage else 0.0
    osm_bonus = 8.0 if has_osm_history else 0.0
    macro_penalty = -120.0 if _is_macro_region(title, place) else 0.0
    return round(
        proximity + wiki_bonus + depth_bonus + heritage_bonus + osm_bonus + macro_penalty,
        2,
    )


class GeoAggregator:
    """Queries Nominatim, Wikipedia, and Overpass concurrently and ranks merged POIs."""

    def __init__(
        self,
        nominatim: NominatimService,
        wikipedia: WikipediaService,
        overpass: OverpassService,
    ) -> None:
        self.nominatim = nominatim
        self.wikipedia = wikipedia
        self.overpass = overpass

    async def discover(
        self,
        coords: Coordinates,
        *,
        lang: str = "es",
        radius_m: int = 400,
        limit: int = 12,
    ) -> tuple[PlaceContext | None, list[HistoricalPOI]]:
        """Gather nearby historical POIs and reverse-geocoded place context."""
        place_task = self.nominatim.reverse_geocode(coords.latitude, coords.longitude, lang=lang)
        wiki_task = self.wikipedia.search_nearby(
            coords.latitude, coords.longitude, radius_m=radius_m, lang=lang, limit=limit
        )
        osm_task = self.overpass.search_nearby(
            coords.latitude, coords.longitude, radius_m=radius_m, lang=lang
        )

        place_res, wiki_res, osm_res = await asyncio.gather(
            place_task, wiki_task, osm_task, return_exceptions=True
        )

        place: PlaceContext | None = place_res if isinstance(place_res, PlaceContext) else None
        wiki_items: list[WikipediaCandidate] = wiki_res if isinstance(wiki_res, list) else []
        osm_items: list[OverpassCandidate] = osm_res if isinstance(osm_res, list) else []

        if isinstance(place_res, Exception):
            logger.warning("Place reverse geocode raised: %s", place_res)
        if isinstance(wiki_res, Exception):
            logger.warning("Wikipedia search raised: %s", wiki_res)
        if isinstance(osm_res, Exception):
            logger.warning("Overpass search raised: %s", osm_res)

        matched_osm_ids: set[str] = set()
        pois: list[HistoricalPOI] = []

        for wiki in wiki_items:
            dist = haversine_distance_m(
                coords.latitude, coords.longitude, wiki.latitude, wiki.longitude
            )
            if dist > float(radius_m):
                continue

            matched_osm: OverpassCandidate | None = None
            for osm in osm_items:
                if osm.osm_id in matched_osm_ids:
                    continue
                if _matches_osm_to_wiki(osm, wiki):
                    matched_osm = osm
                    matched_osm_ids.add(osm.osm_id)
                    break

            bearing = initial_bearing_deg(
                coords.latitude, coords.longitude, wiki.latitude, wiki.longitude
            )
            category = (
                matched_osm.category
                if matched_osm
                else _infer_category(wiki.title, wiki.summary)
            )
            summary = wiki.summary or (matched_osm.description if matched_osm else "") or ""

            pois.append(
                HistoricalPOI(
                    poi_key=wiki.poi_key,
                    name=wiki.title,
                    latitude=wiki.latitude,
                    longitude=wiki.longitude,
                    distance_m=round(dist, 1),
                    bearing_deg=round(bearing, 1),
                    cardinal_direction=bearing_to_cardinal(bearing, lang=lang),
                    relative_direction=relative_direction(coords.heading, bearing, lang=lang),
                    walking_minutes=estimate_walking_minutes(dist),
                    category=category,
                    summary=summary,
                    source_url=wiki.source_url,
                    image_url=wiki.image_url,
                    wikipedia_pageid=wiki.pageid,
                    osm_id=matched_osm.osm_id if matched_osm else None,
                    start_date=matched_osm.start_date if matched_osm else None,
                    architect=matched_osm.architect if matched_osm else None,
                    heritage=matched_osm.heritage if matched_osm else None,
                    score=_score_poi(
                        dist,
                        radius_m,
                        title=wiki.title,
                        place=place,
                        has_wiki_summary=bool(wiki.summary),
                        summary_len=len(summary),
                        has_heritage=bool(matched_osm and matched_osm.heritage),
                        has_osm_history=matched_osm is not None,
                    ),
                )
            )

        unmatched_osm: list[OverpassCandidate] = []
        titles_by_lang: dict[str, list[str]] = {}
        seen_norm_names = {normalize_poi_name(p.name) for p in pois}

        for osm in osm_items:
            if osm.osm_id in matched_osm_ids:
                continue
            norm = normalize_poi_name(osm.name)
            if not norm or norm in seen_norm_names:
                continue
            dist = haversine_distance_m(
                coords.latitude, coords.longitude, osm.latitude, osm.longitude
            )
            if dist > float(radius_m):
                continue
            seen_norm_names.add(norm)
            unmatched_osm.append(osm)
            if osm.wikipedia_tag and ":" in osm.wikipedia_tag:
                wp_lang, wp_title = osm.wikipedia_tag.split(":", 1)
                wp_lang = wp_lang.strip().lower()
                if wp_lang in ("es", "en") and wp_title.strip():
                    titles_by_lang.setdefault(wp_lang, []).append(wp_title.strip())

        wp_tag_enrichment: dict[str, tuple[str, str | None, str | None]] = {}
        if titles_by_lang and hasattr(self.wikipedia, "fetch_summaries_by_titles"):
            wp_tag_enrichment = await self.wikipedia.fetch_summaries_by_titles(titles_by_lang)

        for osm in unmatched_osm:
            dist = haversine_distance_m(
                coords.latitude, coords.longitude, osm.latitude, osm.longitude
            )
            bearing = initial_bearing_deg(
                coords.latitude, coords.longitude, osm.latitude, osm.longitude
            )
            summary = osm.description or ""
            source_url = f"https://www.openstreetmap.org/{osm.osm_id}"
            image_url: str | None = None
            has_wiki = False

            if osm.wikipedia_tag and ":" in osm.wikipedia_tag:
                wp_lang, wp_title = osm.wikipedia_tag.split(":", 1)
                enrichment = wp_tag_enrichment.get(f"{wp_lang.strip().lower()}:{wp_title.strip()}")
                if enrichment:
                    wp_summary, wp_url, wp_image = enrichment
                    if wp_summary:
                        summary = wp_summary
                        has_wiki = True
                    if wp_url:
                        source_url = wp_url
                    image_url = wp_image

            pois.append(
                HistoricalPOI(
                    poi_key=f"osm:{osm.osm_id}",
                    name=osm.name,
                    latitude=osm.latitude,
                    longitude=osm.longitude,
                    distance_m=round(dist, 1),
                    bearing_deg=round(bearing, 1),
                    cardinal_direction=bearing_to_cardinal(bearing, lang=lang),
                    relative_direction=relative_direction(coords.heading, bearing, lang=lang),
                    walking_minutes=estimate_walking_minutes(dist),
                    category=osm.category,
                    summary=summary,
                    source_url=source_url,
                    image_url=image_url,
                    wikipedia_pageid=None,
                    osm_id=osm.osm_id,
                    start_date=osm.start_date,
                    architect=osm.architect,
                    heritage=osm.heritage,
                    score=_score_poi(
                        dist,
                        radius_m,
                        title=osm.name,
                        place=place,
                        has_wiki_summary=has_wiki,
                        summary_len=len(summary),
                        has_heritage=bool(osm.heritage),
                        has_osm_history=True,
                    ),
                )
            )

        non_macro = [p for p in pois if not _is_macro_region(p.name, place)]
        if non_macro:
            pois = non_macro
        elif radius_m < 260:
            # Smart line-of-sight edge fallback for large plazas/monuments whose center pin sits slightly farther away.
            fallback_radius = min(260, max(250, radius_m * 2))
            try:
                fallback_wiki = await self.wikipedia.search_nearby(
                    coords.latitude,
                    coords.longitude,
                    radius_m=fallback_radius,
                    lang=lang,
                    limit=6,
                )
            except Exception as exc:
                logger.warning("Wikipedia edge fallback failed: %s", exc)
                fallback_wiki = []

            fallback_pois: list[HistoricalPOI] = []
            for wiki in fallback_wiki:
                if _is_macro_region(wiki.title, place):
                    continue
                dist = haversine_distance_m(
                    coords.latitude, coords.longitude, wiki.latitude, wiki.longitude
                )
                if dist > float(fallback_radius):
                    continue
                bearing = initial_bearing_deg(
                    coords.latitude, coords.longitude, wiki.latitude, wiki.longitude
                )
                fallback_pois.append(
                    HistoricalPOI(
                        poi_key=wiki.poi_key,
                        name=wiki.title,
                        latitude=wiki.latitude,
                        longitude=wiki.longitude,
                        distance_m=round(dist, 1),
                        bearing_deg=round(bearing, 1),
                        cardinal_direction=bearing_to_cardinal(bearing, lang=lang),
                        relative_direction=relative_direction(coords.heading, bearing, lang=lang),
                        walking_minutes=estimate_walking_minutes(dist),
                        category=_infer_category(wiki.title, wiki.summary),
                        summary=wiki.summary,
                        source_url=wiki.source_url,
                        image_url=wiki.image_url,
                        wikipedia_pageid=wiki.pageid,
                        score=_score_poi(
                            dist,
                            fallback_radius,
                            title=wiki.title,
                            place=place,
                            has_wiki_summary=bool(wiki.summary),
                            summary_len=len(wiki.summary),
                            has_heritage=False,
                            has_osm_history=False,
                        ),
                    )
                )
            fallback_pois.sort(key=lambda item: (item.distance_m, -item.score))
            pois = fallback_pois[:2]
        else:
            pois = []

        pois.sort(key=lambda item: (-item.score, item.distance_m))
        return place, pois[:limit]
