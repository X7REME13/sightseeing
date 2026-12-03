"""Tests for Nominatim, Wikipedia, Overpass, and GeoAggregator merging."""

from __future__ import annotations

import httpx
import pytest
import respx

from sightseeing.models import Coordinates
from sightseeing.services.aggregator import GeoAggregator
from sightseeing.services.nominatim import NominatimService
from sightseeing.services.overpass import OverpassService
from sightseeing.services.wikipedia import WikipediaService


@pytest.mark.asyncio
async def test_aggregator_merges_wikipedia_and_overpass_with_fallback() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nominatim.openstreetmap.org/reverse").mock(
            return_value=httpx.Response(
                200,
                json={
                    "display_name": "Plaza de Mayo, Monserrat, Buenos Aires, Argentina",
                    "address": {
                        "road": "Avenida Rivadavia",
                        "suburb": "Monserrat",
                        "city": "Buenos Aires",
                        "country": "Argentina",
                        "country_code": "ar",
                    },
                },
            )
        )

        # Spanish Wikipedia returns only 1 hit (< 3), triggering English Wikipedia fallback.
        mock.get("https://es.wikipedia.org/w/api.php").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "geosearch": [
                                {"pageid": 101, "title": "Casa Rosada", "lat": -34.60805, "lon": -58.37027}
                            ]
                        }
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "pages": [
                                {
                                    "pageid": 101,
                                    "title": "Casa Rosada",
                                    "extract": "La Casa Rosada es la sede del Poder Ejecutivo nacional.",
                                    "fullurl": "https://es.wikipedia.org/wiki/Casa_Rosada",
                                    "thumbnail": {"source": "https://upload.wikimedia.org/casa.jpg"},
                                }
                            ]
                        }
                    },
                ),
            ]
        )

        mock.get("https://en.wikipedia.org/w/api.php").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "geosearch": [
                                {"pageid": 202, "title": "Cabildo de Buenos Aires", "lat": -34.60883, "lon": -58.3738}
                            ]
                        }
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "pages": [
                                {
                                    "pageid": 202,
                                    "title": "Cabildo de Buenos Aires",
                                    "extract": "Colonial building used as seat of the viceroyalty council.",
                                    "fullurl": "https://en.wikipedia.org/wiki/Buenos_Aires_Cabildo",
                                }
                            ]
                        }
                    },
                ),
            ]
        )

        # First Overpass mirror times out (504), second mirror succeeds.
        mock.post("https://overpass-api.de/api/interpreter").mock(return_value=httpx.Response(504))
        mock.post("https://overpass.kumi.systems/api/interpreter").mock(
            return_value=httpx.Response(
                200,
                json={
                    "elements": [
                        {
                            "type": "way",
                            "id": 9001,
                            "center": {"lat": -34.60806, "lon": -58.37028},
                            "tags": {
                                "name": "Casa Rosada",
                                "historic": "palace",
                                "start_date": "1898",
                                "architect": "Francesco Tamburini",
                                "heritage": "1",
                            },
                        },
                        {
                            "type": "node",
                            "id": 9002,
                            "lat": -34.60832,
                            "lon": -58.37218,
                            "tags": {
                                "name": "Pirámide de Mayo",
                                "historic": "monument",
                                "start_date": "1811",
                            },
                        },
                    ]
                },
            )
        )

        async with httpx.AsyncClient() as client:
            nominatim = NominatimService(client, min_interval_sec=0.0)
            wikipedia = WikipediaService(client)
            overpass = OverpassService(client)
            aggregator = GeoAggregator(nominatim, wikipedia, overpass)

            coords = Coordinates(latitude=-34.6083, longitude=-58.3712, heading=90.0)
            place, pois = await aggregator.discover(coords, lang="es", radius_m=500)

    assert place is not None
    assert place.city == "Buenos Aires"
    assert len(pois) == 3

    by_name = {p.name: p for p in pois}
    assert "Casa Rosada" in by_name
    # Casa Rosada should have merged Wikipedia summary + Overpass architect/start_date
    casa = by_name["Casa Rosada"]
    assert casa.start_date == "1898"
    assert casa.architect == "Francesco Tamburini"
    assert "Poder Ejecutivo" in casa.summary
    assert casa.relative_direction is not None

    # Cabildo came from English Wikipedia fallback
    assert "Cabildo de Buenos Aires" in by_name

    # Pirámide de Mayo came solely from Overpass
    assert "Pirámide de Mayo" in by_name
    assert by_name["Pirámide de Mayo"].osm_id == "node/9002"
