"""OpenStreetMap Overpass API client for historic, heritage, and cultural POIs."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "Sightseeing/0.1 (+https://github.com/X7REME13/sightseeing)"

DEFAULT_OVERPASS_MIRRORS = (
    "https://overpass.openstreetmap.fr/api/interpreter",
    "https://overpass-api.de/api/interpreter",
)


@dataclass(slots=True)
class OverpassCandidate:
    """Historic or heritage element returned by OpenStreetMap Overpass."""

    osm_id: str
    name: str
    latitude: float
    longitude: float
    category: str
    start_date: str | None = None
    architect: str | None = None
    heritage: str | None = None
    description: str | None = None
    wikipedia_tag: str | None = None
    architectural_style: str | None = None
    material: str | None = None
    opening_hours: str | None = None
    fee: str | None = None
    website: str | None = None
    guided_tours: str | None = None
    inscription: str | None = None
    wikidata_tag: str | None = None
    street: str | None = None
    housenumber: str | None = None


class OverpassService:
    """Queries OpenStreetMap Overpass mirrors with fast timeout and graceful fallback."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        mirrors: tuple[str, ...] = DEFAULT_OVERPASS_MIRRORS,
        timeout_sec: float = 4.0,
    ) -> None:
        self._client = client
        self._mirrors = mirrors
        self._timeout_sec = timeout_sec

    @staticmethod
    def _build_query(lat: float, lon: float, radius_m: int) -> str:
        r = max(30, min(3000, int(radius_m)))
        return (
            "[out:json][timeout:4];("
            f"nwr(around:{r},{lat:.6f},{lon:.6f})[historic];"
            f"nwr(around:{r},{lat:.6f},{lon:.6f})[heritage];"
            f'nwr(around:{r},{lat:.6f},{lon:.6f})["tourism"~"museum|attraction|artwork|monument|viewpoint|gallery"];'
            f'nwr(around:{r},{lat:.6f},{lon:.6f})["amenity"~"place_of_worship|theatre|arts_centre|fountain|library|townhall"][name];'
            f'nwr(around:{r},{lat:.6f},{lon:.6f})["place"="square"][name];'
            f'nwr(around:{r},{lat:.6f},{lon:.6f})["leisure"~"park|garden"][name];'
            ");out center tags 25;"
        )

    @staticmethod
    def _extract_name(tags: dict[str, Any], lang: str) -> str | None:
        short = "en" if lang.lower().startswith("en") else "es"
        return (
            tags.get(f"name:{short}")
            or tags.get("name")
            or tags.get("name:en")
            or tags.get("alt_name")
        )

    @staticmethod
    def _extract_category(tags: dict[str, Any]) -> str:
        amenity_map = {
            "place_of_worship": "church / temple",
            "theatre": "theatre",
            "arts_centre": "cultural center",
            "fountain": "fountain",
            "library": "library",
            "townhall": "civic building",
        }
        for key in ("historic", "tourism", "heritage"):
            value = tags.get(key)
            if isinstance(value, str):
                cleaned = value.strip()
                if cleaned and cleaned.lower() != "yes" and not cleaned.isdigit():
                    return cleaned.replace("_", " ")
        amenity = tags.get("amenity")
        if isinstance(amenity, str) and amenity in amenity_map:
            return amenity_map[amenity]
        if tags.get("place") == "square":
            return "square / plaza"
        if tags.get("leisure") in ("park", "garden"):
            return "plaza / park"
        if "heritage" in tags:
            return "heritage site"
        return "historic site"

    async def _fetch_mirror(self, mirror_url: str, query: str) -> dict[str, Any] | None:
        try:
            resp = await self._client.post(
                mirror_url,
                data={"data": query},
                headers={
                    "User-Agent": DEFAULT_USER_AGENT,
                    "Accept": "application/json",
                },
                timeout=self._timeout_sec,
            )
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and "elements" in data:
                return data
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Overpass mirror %s failed: %s", mirror_url, exc)
        return None

    async def search_nearby(
        self,
        lat: float,
        lon: float,
        radius_m: int = 100,
        lang: str = "es",
    ) -> list[OverpassCandidate]:
        """Race OSM Overpass mirrors concurrently so slow mirrors never stall discovery."""
        query = self._build_query(lat, lon, radius_m)
        payload: dict[str, Any] | None = None

        pending: set[asyncio.Task[dict[str, Any] | None]] = {
            asyncio.create_task(self._fetch_mirror(mirror_url, query))
            for mirror_url in self._mirrors
        }
        try:
            while pending:
                done, pending = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    try:
                        result = task.result()
                    except Exception:
                        result = None
                    if result is not None:
                        payload = result
                        break
                if payload is not None:
                    break
        finally:
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)

        if not isinstance(payload, dict):
            return []

        candidates: list[OverpassCandidate] = []
        for elem in payload.get("elements") or []:
            if not isinstance(elem, dict):
                continue
            tags = elem.get("tags") or {}
            name = self._extract_name(tags, lang)
            if not name:
                continue

            elem_lat = elem.get("lat")
            elem_lon = elem.get("lon")
            if (elem_lat is None or elem_lon is None) and isinstance(elem.get("center"), dict):
                elem_lat = elem["center"].get("lat")
                elem_lon = elem["center"].get("lon")
            if elem_lat is None or elem_lon is None:
                continue

            elem_type = elem.get("type", "node")
            elem_num = elem.get("id")
            osm_id = f"{elem_type}/{elem_num}"

            heritage_val = tags.get("heritage:operator") or tags.get("heritage")
            if heritage_val is not None:
                heritage_val = str(heritage_val)

            architect_val = tags.get("architect") or tags.get("artist_name")
            arch_style_val = tags.get("building:architecture") or tags.get("architecture")
            material_val = tags.get("material")
            hours_val = tags.get("opening_hours")
            fee_val = tags.get("fee") or tags.get("charge")
            website_val = tags.get("website") or tags.get("contact:website")
            tours_val = tags.get("guided_tour") or tags.get("tours")
            inscription_val = tags.get("inscription") or tags.get("memorial:text")
            wikidata_val = tags.get("wikidata")
            street_val = tags.get("addr:street")
            housenumber_val = tags.get("addr:housenumber")

            candidates.append(
                OverpassCandidate(
                    osm_id=osm_id,
                    name=str(name).strip(),
                    latitude=float(elem_lat),
                    longitude=float(elem_lon),
                    category=self._extract_category(tags),
                    start_date=str(tags["start_date"]).strip() if tags.get("start_date") else None,
                    architect=str(architect_val).strip() if architect_val else None,
                    heritage=heritage_val,
                    description=(
                        str(tags.get(f"description:{lang}") or tags.get("description") or "").strip()
                        or None
                    ),
                    wikipedia_tag=str(tags["wikipedia"]).strip() if tags.get("wikipedia") else None,
                    architectural_style=str(arch_style_val).strip().replace("_", " ") if arch_style_val else None,
                    material=str(material_val).strip().replace("_", " ") if material_val else None,
                    opening_hours=str(hours_val).strip() if hours_val else None,
                    fee=str(fee_val).strip() if fee_val else None,
                    website=str(website_val).strip() if website_val else None,
                    guided_tours=str(tours_val).strip() if tours_val else None,
                    inscription=str(inscription_val).strip() if inscription_val else None,
                    wikidata_tag=str(wikidata_val).strip() if wikidata_val else None,
                    street=str(street_val).strip() if street_val else None,
                    housenumber=str(housenumber_val).strip() if housenumber_val else None,
                )
            )
        return candidates
