"""Concurrent multi-source POI aggregator fusing Wikipedia, Overpass, and Nominatim."""

from __future__ import annotations

import asyncio
import logging
from urllib.parse import unquote, urlparse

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
from sightseeing.services.wikidata import WikidataFacts, WikidataService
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


_ROAD_PREFIXES = (
    "avenida ",
    "avda ",
    "av ",
    "calle ",
    "peatonal ",
    "pasaje ",
    "paseo ",
    "boulevard ",
    "blvd ",
    "bv ",
    "diagonal ",
    "street ",
    "st ",
    "avenue ",
    "ave ",
    "road ",
    "rd ",
)


def _normalize_street(name: str) -> str:
    norm = normalize_poi_name(name)
    for prefix in _ROAD_PREFIXES:
        if norm.startswith(prefix):
            norm = norm[len(prefix) :].strip()
            break
    return norm


def _same_street(place_road: str | None, poi_street: str | None) -> bool | None:
    if not place_road or not poi_street:
        return None
    road_norm = _normalize_street(place_road)
    poi_norm = _normalize_street(poi_street)
    if not road_norm or not poi_norm:
        return None
    if road_norm == poi_norm:
        return True
    if len(road_norm) >= 4 and len(poi_norm) >= 4 and (road_norm in poi_norm or poi_norm in road_norm):
        return True
    return False


def _poi_matches_road(
    place: PlaceContext | None,
    poi_name: str,
    poi_street: str | None,
) -> bool | None:
    if place is None or not place.road:
        return None
    street_match = _same_street(place.road, poi_street)
    if street_match is not None:
        return street_match
    road_norm = _normalize_street(place.road)
    if len(road_norm) >= 5 and road_norm in normalize_poi_name(poi_name):
        return True
    return None


def _format_street_address(
    road: str | None,
    house_number: str | None = None,
    city: str | None = None,
) -> str | None:
    line = " ".join(part.strip() for part in (road, house_number) if part and part.strip())
    if not line:
        return None
    if city and city.strip() and city.strip().lower() not in line.lower():
        return f"{line}, {city.strip()}"
    return line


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
    same_street: bool | None = None,
) -> float:
    proximity = max(0.0, 1.0 - (distance_m / max(40.0, float(radius_m)))) * 85.0
    wiki_bonus = 42.0 if has_wiki_summary else 0.0
    depth_bonus = min(15.0, summary_len / 120.0)
    heritage_bonus = 16.0 if has_heritage else 0.0
    osm_bonus = 8.0 if has_osm_history else 0.0
    street_bonus = 18.0 if same_street is True else (-10.0 if same_street is False else 0.0)
    stub_penalty = -30.0 if (not has_wiki_summary and summary_len == 0 and not has_heritage) else 0.0
    macro_penalty = -120.0 if _is_macro_region(title, place) else 0.0
    return round(
        proximity
        + wiki_bonus
        + depth_bonus
        + heritage_bonus
        + osm_bonus
        + street_bonus
        + stub_penalty
        + macro_penalty,
        2,
    )


def _resolve_wiki_lookup(poi: HistoricalPOI, default_lang: str) -> tuple[str, str] | None:
    if poi.source_url and "wikipedia.org/wiki/" in poi.source_url:
        parsed = urlparse(poi.source_url)
        host_lang = parsed.netloc.split(".")[0].lower()
        title_part = parsed.path.split("/wiki/", 1)[-1]
        if host_lang in ("es", "en") and title_part:
            return host_lang, unquote(title_part).replace("_", " ")
    if poi.poi_key.startswith("wp:"):
        parts = poi.poi_key.split(":", 2)
        if len(parts) == 3:
            return parts[1], poi.name
    if poi.wikipedia_pageid is not None:
        return ("en" if default_lang.lower().startswith("en") else "es"), poi.name
    return None


class GeoAggregator:
    """Queries Nominatim, Wikipedia, Overpass, and Wikidata concurrently and ranks POIs."""

    def __init__(
        self,
        nominatim: NominatimService,
        wikipedia: WikipediaService,
        overpass: OverpassService,
        wikidata: WikidataService | None = None,
    ) -> None:
        self.nominatim = nominatim
        self.wikipedia = wikipedia
        self.overpass = overpass
        self.wikidata = wikidata

    async def discover(
        self,
        coords: Coordinates,
        *,
        lang: str = "es",
        radius_m: int = 100,
        limit: int = 12,
        enrich: bool = True,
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
                    wikidata_id=(
                        wiki.wikidata_id
                        or (matched_osm.wikidata_tag if matched_osm else None)
                    ),
                    architectural_style=matched_osm.architectural_style if matched_osm else None,
                    material=matched_osm.material if matched_osm else None,
                    opening_hours=matched_osm.opening_hours if matched_osm else None,
                    fee=matched_osm.fee if matched_osm else None,
                    website=matched_osm.website if matched_osm else None,
                    guided_tours=matched_osm.guided_tours if matched_osm else None,
                    inscription=matched_osm.inscription if matched_osm else None,
                    street=matched_osm.street if matched_osm else None,
                    address=(
                        _format_street_address(
                            matched_osm.street,
                            matched_osm.housenumber,
                            place.city if place else None,
                        )
                        if matched_osm
                        else None
                    ),
                    score=_score_poi(
                        dist,
                        radius_m,
                        title=wiki.title,
                        place=place,
                        has_wiki_summary=bool(wiki.summary),
                        summary_len=len(summary),
                        has_heritage=bool(matched_osm and matched_osm.heritage),
                        has_osm_history=matched_osm is not None,
                        same_street=_poi_matches_road(
                            place,
                            wiki.title,
                            matched_osm.street if matched_osm else None,
                        ),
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

        wp_tag_enrichment: dict[str, tuple[str, str | None, str | None, str | None]] = {}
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
            wikidata_id: str | None = osm.wikidata_tag
            has_wiki = False

            if osm.wikipedia_tag and ":" in osm.wikipedia_tag:
                wp_lang, wp_title = osm.wikipedia_tag.split(":", 1)
                enrichment = wp_tag_enrichment.get(f"{wp_lang.strip().lower()}:{wp_title.strip()}")
                if enrichment:
                    wp_summary, wp_url, wp_image = enrichment[:3]
                    wp_qid = enrichment[3] if len(enrichment) > 3 else None
                    if wp_summary:
                        summary = wp_summary
                        has_wiki = True
                    if wp_url:
                        source_url = wp_url
                    image_url = wp_image
                    if wp_qid and not wikidata_id:
                        wikidata_id = wp_qid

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
                    wikidata_id=wikidata_id,
                    architectural_style=osm.architectural_style,
                    material=osm.material,
                    opening_hours=osm.opening_hours,
                    fee=osm.fee,
                    website=osm.website,
                    guided_tours=osm.guided_tours,
                    inscription=osm.inscription,
                    street=osm.street,
                    address=_format_street_address(
                        osm.street,
                        osm.housenumber,
                        place.city if place else None,
                    ),
                    score=_score_poi(
                        dist,
                        radius_m,
                        title=osm.name,
                        place=place,
                        has_wiki_summary=has_wiki,
                        summary_len=len(summary),
                        has_heritage=bool(osm.heritage),
                        has_osm_history=True,
                        same_street=_poi_matches_road(place, osm.name, osm.street),
                    ),
                )
            )

        pois = [p for p in pois if not _is_macro_region(p.name, place)]

        if radius_m <= 120 and place and place.road:
            corner_sightline_m = max(45.0, float(radius_m) * 0.55)
            pois = [
                p
                for p in pois
                if not (
                    _same_street(place.road, p.street) is False
                    and p.distance_m > corner_sightline_m
                )
            ]

        pois.sort(key=lambda item: (-item.score, item.distance_m))
        top_pois = pois[:limit]
        if enrich:
            await self.enrich_pois(top_pois, lang=lang, max_items=2)
        return place, top_pois

    async def enrich_pois(
        self,
        pois: list[HistoricalPOI],
        *,
        lang: str = "es",
        max_items: int = 2,
    ) -> None:
        """Enrich top ranked POIs concurrently with full Wikipedia sections and Wikidata facts."""
        targets = pois[:max_items]
        if not targets:
            return

        wiki_lookups: dict[int, tuple[str, str]] = {}
        for idx, poi in enumerate(targets):
            if not poi.full_text or not poi.sections:
                resolved = _resolve_wiki_lookup(poi, lang)
                if resolved:
                    wiki_lookups[idx] = resolved

        qids = [poi.wikidata_id for poi in targets if poi.wikidata_id]

        wiki_task = (
            self.wikipedia.fetch_full_articles(list(wiki_lookups.values()))
            if wiki_lookups and hasattr(self.wikipedia, "fetch_full_articles")
            else None
        )
        wd_task = (
            self.wikidata.fetch_entities(qids, lang=lang)
            if qids and self.wikidata is not None
            else None
        )

        articles: dict[str, tuple[str, dict[str, str]]] = {}
        wd_map: dict[str, WikidataFacts] = {}

        if wiki_task is not None and wd_task is not None:
            res_a, res_b = await asyncio.gather(wiki_task, wd_task, return_exceptions=True)
            if isinstance(res_a, dict):
                articles = res_a
            if isinstance(res_b, dict):
                wd_map = res_b
        elif wiki_task is not None:
            res_a = await wiki_task
            if isinstance(res_a, dict):
                articles = res_a
        elif wd_task is not None:
            res_b = await wd_task
            if isinstance(res_b, dict):
                wd_map = res_b

        for idx, poi in enumerate(targets):
            lookup = wiki_lookups.get(idx)
            if lookup:
                art = articles.get(f"{lookup[0]}:{lookup[1]}")
                if art:
                    full_text, sections = art
                    if full_text and not poi.full_text:
                        poi.full_text = full_text
                    if sections and not poi.sections:
                        poi.sections = sections

            if poi.wikidata_id:
                facts = wd_map.get(poi.wikidata_id.upper())
                if facts:
                    if not poi.architectural_style and facts.architectural_style:
                        poi.architectural_style = facts.architectural_style
                    if not poi.architect and facts.architect:
                        poi.architect = facts.architect
                    if not poi.start_date and facts.start_date:
                        poi.start_date = facts.start_date
                    if not poi.heritage and facts.heritage:
                        poi.heritage = facts.heritage
                    if not poi.material and facts.material:
                        poi.material = facts.material
                    if poi.height_m is None and facts.height_m is not None:
                        poi.height_m = facts.height_m
                    if not poi.website and facts.website:
                        poi.website = facts.website

            if not poi.address and self.nominatim is not None:
                try:
                    poi_place = await self.nominatim.reverse_geocode(
                        poi.latitude, poi.longitude, lang=lang
                    )
                except Exception as exc:
                    logger.warning("POI reverse geocode failed for %r: %s", poi.name, exc)
                    poi_place = None
                if poi_place:
                    formatted = _format_street_address(
                        poi_place.road, poi_place.house_number, poi_place.city
                    )
                    poi.address = formatted or poi_place.display_name
                    if not poi.street and poi_place.road:
                        poi.street = poi_place.road
