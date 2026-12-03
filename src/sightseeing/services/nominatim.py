"""OpenStreetMap Nominatim client for reverse and forward geocoding with throttling."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

import httpx

from sightseeing.models import Coordinates, PlaceContext

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "Sightseeing/0.1 (+https://github.com/X7REME13/sightseeing)"


class NominatimService:
    """Polite async client for Nominatim reverse & forward geocoding with TTL caching."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str = "https://nominatim.openstreetmap.org",
        user_agent: str = DEFAULT_USER_AGENT,
        min_interval_sec: float = 1.0,
        cache_ttl_sec: float = 3600.0,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._user_agent = user_agent
        self._min_interval_sec = min_interval_sec
        self._cache_ttl_sec = cache_ttl_sec
        self._lock = asyncio.Lock()
        self._last_request_ts = 0.0
        self._reverse_cache: dict[tuple[float, float, str], tuple[float, PlaceContext]] = {}
        self._forward_cache: dict[tuple[str, str], tuple[float, tuple[Coordinates, PlaceContext]]] = {}

    async def _throttled_get(self, path: str, params: dict[str, Any]) -> Any:
        """Execute a GET request respecting Nominatim's 1 req/sec usage policy."""
        async with self._lock:
            now = time.monotonic()
            wait_for = self._min_interval_sec - (now - self._last_request_ts)
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            response = await self._client.get(
                f"{self._base_url}{path}",
                params=params,
                headers={"User-Agent": self._user_agent, "Accept": "application/json"},
                timeout=8.0,
            )
            self._last_request_ts = time.monotonic()
            response.raise_for_status()
            return response.json()

    @staticmethod
    def _parse_place(payload: dict[str, Any]) -> PlaceContext:
        address = payload.get("address") or {}
        neighborhood = (
            address.get("neighbourhood")
            or address.get("suburb")
            or address.get("quarter")
            or address.get("city_district")
        )
        city = (
            address.get("city")
            or address.get("town")
            or address.get("village")
            or address.get("municipality")
            or address.get("state")
        )
        return PlaceContext(
            display_name=payload.get("display_name") or city or "Unknown location",
            road=address.get("road") or address.get("pedestrian") or address.get("square"),
            house_number=address.get("house_number"),
            neighborhood=neighborhood,
            city=city,
            country=address.get("country"),
            country_code=address.get("country_code"),
        )

    async def reverse_geocode(
        self,
        lat: float,
        lon: float,
        lang: str = "es",
    ) -> PlaceContext | None:
        """Resolve coordinates to neighborhood, street, and city context."""
        cache_key = (round(lat, 4), round(lon, 4), lang)
        now = time.monotonic()
        cached = self._reverse_cache.get(cache_key)
        if cached and (now - cached[0]) < self._cache_ttl_sec:
            return cached[1]

        try:
            data = await self._throttled_get(
                "/reverse",
                {
                    "lat": f"{lat:.6f}",
                    "lon": f"{lon:.6f}",
                    "format": "jsonv2",
                    "addressdetails": 1,
                    "accept-language": lang,
                    "zoom": 18,
                },
            )
            if not isinstance(data, dict) or data.get("error"):
                return None
            place = self._parse_place(data)
            self._reverse_cache[cache_key] = (time.monotonic(), place)
            return place
        except Exception as exc:
            logger.warning("Nominatim reverse geocode failed: %s", exc)
            return None

    async def forward_geocode(
        self,
        query: str,
        lang: str = "es",
    ) -> tuple[Coordinates, PlaceContext] | None:
        """Resolve a free-text place or landmark query into WGS84 coordinates."""
        cleaned = query.strip()
        if not cleaned:
            return None

        cache_key = (cleaned.lower(), lang)
        now = time.monotonic()
        cached = self._forward_cache.get(cache_key)
        if cached and (now - cached[0]) < self._cache_ttl_sec:
            return cached[1]

        try:
            results = await self._throttled_get(
                "/search",
                {
                    "q": cleaned,
                    "format": "jsonv2",
                    "addressdetails": 1,
                    "limit": 1,
                    "accept-language": lang,
                },
            )
            if not isinstance(results, list) or not results:
                return None
            first = results[0]
            coords = Coordinates(
                latitude=float(first["lat"]),
                longitude=float(first["lon"]),
            )
            place = self._parse_place(first)
            result = (coords, place)
            self._forward_cache[cache_key] = (time.monotonic(), result)
            return result
        except Exception as exc:
            logger.warning("Nominatim forward geocode failed for %r: %s", cleaned, exc)
            return None
