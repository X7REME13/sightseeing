"""OpenStreetMap Overpass API client for historic, heritage, and cultural POIs."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "Sightseeing/0.1 (+https://github.com/X7REME13/sightseeing)"

DEFAULT_OVERPASS_MIRRORS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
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


class OverpassService:
    """Queries OpenStreetMap Overpass mirrors with fast timeout and graceful fallback."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        mirrors: tuple[str, ...] = DEFAULT_OVERPASS_MIRRORS,
        timeout_sec: float = 8.0,
    ) -> None:
        self._client = client
        self._mirrors = mirrors
        self._timeout_sec = timeout_sec

    @staticmethod
    def _build_query(lat: float, lon: float, radius_m: int) -> str:
        r = max(50, min(3000, int(radius_m)))
        return (
            "[out:json][timeout:8];("
            f"node(around:{r},{lat:.6f},{lon:.6f})[historic];"
            f"way(around:{r},{lat:.6f},{lon:.6f})[historic];"
            f"node(around:{r},{lat:.6f},{lon:.6f})[heritage];"
            f"way(around:{r},{lat:.6f},{lon:.6f})[heritage];"
            f'node(around:{r},{lat:.6f},{lon:.6f})["tourism"~"museum|attraction|artwork|monument|viewpoint"];'
            f'way(around:{r},{lat:.6f},{lon:.6f})["tourism"~"museum|attraction|monument"];'
            ");out center tags 20;"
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
        for key in ("historic", "tourism", "heritage"):
            value = tags.get(key)
            if isinstance(value, str) and value.strip() and value.lower() != "yes":
                return value.strip().replace("_", " ")
        if "heritage" in tags:
            return "heritage site"
        return "historic site"

    async def search_nearby(
        self,
        lat: float,
        lon: float,
        radius_m: int = 400,
        lang: str = "es",
    ) -> list[OverpassCandidate]:
        """Query OSM Overpass for historic, heritage, and museum nodes/ways."""
        query = self._build_query(lat, lon, radius_m)
        payload: dict[str, Any] | None = None

        for mirror_url in self._mirrors:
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
                    payload = data
                    break
            except Exception as exc:
                logger.warning("Overpass mirror %s failed: %s", mirror_url, exc)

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

            candidates.append(
                OverpassCandidate(
                    osm_id=osm_id,
                    name=str(name).strip(),
                    latitude=float(elem_lat),
                    longitude=float(elem_lon),
                    category=self._extract_category(tags),
                    start_date=str(tags["start_date"]).strip() if tags.get("start_date") else None,
                    architect=str(tags["architect"]).strip() if tags.get("architect") else None,
                    heritage=heritage_val,
                    description=(
                        str(tags.get(f"description:{lang}") or tags.get("description") or "").strip()
                        or None
                    ),
                    wikipedia_tag=str(tags["wikipedia"]).strip() if tags.get("wikipedia") else None,
                )
            )
        return candidates
