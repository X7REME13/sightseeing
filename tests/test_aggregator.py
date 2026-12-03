"""Tests for Nominatim, Wikipedia, Overpass, and GeoAggregator merging."""

from __future__ import annotations

import httpx
import pytest
import respx

from sightseeing.models import Coordinates
from sightseeing.services.aggregator import GeoAggregator
from sightseeing.services.nominatim import NominatimService
from sightseeing.services.overpass import OverpassService
from sightseeing.services.wikidata import WikidataService
from sightseeing.services.wikipedia import WikipediaService, parse_wiki_sections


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

        # First two Overpass mirrors fail (504), third mirror succeeds.
        mock.post("https://overpass.openstreetmap.fr/api/interpreter").mock(return_value=httpx.Response(504))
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


@pytest.mark.asyncio
async def test_aggregator_strict_radius_macro_exclusion_and_osm_wiki_enrichment() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nominatim.openstreetmap.org/reverse").mock(
            return_value=httpx.Response(
                200,
                json={
                    "display_name": "Sarmiento, Ciudad de Mendoza, Mendoza, Argentina",
                    "address": {"road": "Sarmiento", "city": "Ciudad de Mendoza", "country": "Argentina"},
                },
            )
        )

        mock.get("https://es.wikipedia.org/w/api.php").mock(
            side_effect=[
                # 1. GeoSearch returns macro city pages + a distant theatre outside 120 m
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "geosearch": [
                                {"pageid": 10, "title": "Mendoza (Argentina)", "lat": -32.8901, "lon": -68.8424},
                                {"pageid": 11, "title": "Gran Mendoza", "lat": -32.8901, "lon": -68.8424},
                                {"pageid": 12, "title": "Teatro Independencia", "lat": -32.8935, "lon": -68.8450},
                            ]
                        }
                    },
                ),
                # 2. Batch page details for GeoSearch
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "pages": [
                                {"pageid": 10, "title": "Mendoza (Argentina)", "extract": "Ciudad capital de Mendoza."},
                                {"pageid": 11, "title": "Gran Mendoza", "extract": "Aglomerado urbano."},
                                {"pageid": 12, "title": "Teatro Independencia", "extract": "Teatro histórico."},
                            ]
                        }
                    },
                ),
                # 3. English fallback ignored or empty, wait: len == 3 so no en fallback!
                # 3. Title batch fetch for OSM wikipedia tag enrichment
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "pages": [
                                {
                                    "pageid": 280781,
                                    "title": "Plaza Independencia (Mendoza)",
                                    "extract": "La Plaza Independencia es el principal espacio verde de la ciudad de Mendoza.",
                                    "fullurl": "https://es.wikipedia.org/wiki/Plaza_Independencia_(Mendoza)",
                                }
                            ]
                        }
                    },
                ),
            ]
        )

        mock.post("https://overpass.openstreetmap.fr/api/interpreter").mock(
            return_value=httpx.Response(
                200,
                json={
                    "elements": [
                        {
                            "type": "way",
                            "id": 777,
                            "center": {"lat": -32.8903, "lon": -68.8431},
                            "tags": {
                                "name": "Plaza Independencia",
                                "leisure": "park",
                                "wikipedia": "es:Plaza Independencia (Mendoza)",
                            },
                        }
                    ]
                },
            )
        )

        async with httpx.AsyncClient() as client:
            nominatim = NominatimService(client, min_interval_sec=0.0)
            wikipedia = WikipediaService(client)
            overpass = OverpassService(client)
            aggregator = GeoAggregator(nominatim, wikipedia, overpass)

            coords = Coordinates(latitude=-32.890124, longitude=-68.842349)
            _, pois = await aggregator.discover(coords, lang="es", radius_m=120)

    assert len(pois) == 1
    assert pois[0].name == "Plaza Independencia"
    assert pois[0].distance_m <= 120.0
    assert "principal espacio verde" in pois[0].summary
    assert pois[0].source_url == "https://es.wikipedia.org/wiki/Plaza_Independencia_(Mendoza)"


@pytest.mark.asyncio
async def test_aggregator_edge_fallback_when_overpass_down_and_tight_radius_empty() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nominatim.openstreetmap.org/reverse").mock(
            return_value=httpx.Response(
                200,
                json={
                    "display_name": "Sarmiento, Ciudad de Mendoza, Mendoza, Argentina",
                    "address": {"road": "Sarmiento", "city": "Ciudad de Mendoza", "country": "Argentina"},
                },
            )
        )

        # Primary 150m pass has 0 hits on es & en; fallback 260m pass finds Mendoza (macro) + Plaza Independencia (237m)
        mock.get("https://es.wikipedia.org/w/api.php").mock(
            side_effect=[
                httpx.Response(200, json={"query": {"geosearch": []}}),
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "geosearch": [
                                {"pageid": 10, "title": "Mendoza (Argentina)", "lat": -32.8901, "lon": -68.8424},
                                {"pageid": 280781, "title": "Plaza Independencia (Mendoza)", "lat": -32.8901, "lon": -68.8449},
                            ]
                        }
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "pages": [
                                {"pageid": 10, "title": "Mendoza (Argentina)", "extract": "Capital provincial."},
                                {
                                    "pageid": 280781,
                                    "title": "Plaza Independencia (Mendoza)",
                                    "extract": "La Plaza Independencia es la plaza mayor de Mendoza.",
                                    "fullurl": "https://es.wikipedia.org/wiki/Plaza_Independencia_(Mendoza)",
                                },
                            ]
                        }
                    },
                ),
            ]
        )
        mock.get("https://en.wikipedia.org/w/api.php").mock(
            return_value=httpx.Response(200, json={"query": {"geosearch": []}})
        )

        # All Overpass mirrors fail quickly
        mock.post("https://overpass.openstreetmap.fr/api/interpreter").mock(return_value=httpx.Response(504))
        mock.post("https://overpass-api.de/api/interpreter").mock(return_value=httpx.Response(502))
        mock.post("https://overpass.kumi.systems/api/interpreter").mock(return_value=httpx.Response(200, text="<html></html>"))

        async with httpx.AsyncClient() as client:
            nominatim = NominatimService(client, min_interval_sec=0.0)
            wikipedia = WikipediaService(client)
            overpass = OverpassService(client)
            aggregator = GeoAggregator(nominatim, wikipedia, overpass)

            coords = Coordinates(latitude=-32.890124, longitude=-68.842349)
            _, pois = await aggregator.discover(coords, lang="es", radius_m=150)

    assert len(pois) == 1
    assert pois[0].name == "Plaza Independencia (Mendoza)"
    assert 200.0 <= pois[0].distance_m <= 260.0


@pytest.mark.asyncio
async def test_aggregator_enriches_top_pois_with_wiki_sections_and_wikidata() -> None:
    sample_article = (
        "La Casa Rosada es la sede del Poder Ejecutivo.\n\n"
        "== Historia ==\nInaugurada sobre los cimientos del Fuerte de Buenos Aires en 1898.\n\n"
        "== Referencias ==\nBibliografía omitida."
    )
    sections = parse_wiki_sections(sample_article)
    assert "Historia" in sections
    assert "Referencias" not in sections

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nominatim.openstreetmap.org/reverse").mock(
            return_value=httpx.Response(
                200,
                json={"display_name": "Plaza de Mayo, Buenos Aires", "address": {"city": "Buenos Aires"}},
            )
        )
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
                                    "extract": "La Casa Rosada es la sede del Poder Ejecutivo nacional de la República Argentina.",
                                    "fullurl": "https://es.wikipedia.org/wiki/Casa_Rosada",
                                    "pageprops": {"wikibase_item": "Q478926"},
                                }
                            ]
                        }
                    },
                ),
                # Full article fetch during enrich_pois
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "pages": [{"pageid": 101, "title": "Casa Rosada", "extract": sample_article}]
                        }
                    },
                ),
            ]
        )
        mock.get("https://en.wikipedia.org/w/api.php").mock(
            return_value=httpx.Response(200, json={"query": {"geosearch": []}})
        )
        mock.post("https://overpass.openstreetmap.fr/api/interpreter").mock(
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
                                "opening_hours": "Sa-Su 10:00-18:00",
                                "guided_tour": "yes",
                            },
                        }
                    ]
                },
            )
        )
        mock.get("https://www.wikidata.org/w/api.php").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "entities": {
                            "Q478926": {
                                "id": "Q478926",
                                "claims": {
                                    "P149": [
                                        {
                                            "mainsnak": {
                                                "snaktype": "value",
                                                "datavalue": {"value": {"id": "Q186363"}},
                                            }
                                        }
                                    ],
                                    "P856": [
                                        {
                                            "mainsnak": {
                                                "snaktype": "value",
                                                "datavalue": {"value": "https://www.casarosada.gob.ar/"},
                                            }
                                        }
                                    ],
                                },
                            }
                        }
                    },
                ),
                httpx.Response(
                    200,
                    json={"entities": {"Q186363": {"labels": {"es": {"value": "eclecticismo"}}}}},
                ),
            ]
        )

        async with httpx.AsyncClient() as client:
            nominatim = NominatimService(client, min_interval_sec=0.0)
            wikipedia = WikipediaService(client)
            overpass = OverpassService(client)
            wikidata = WikidataService(client)
            aggregator = GeoAggregator(nominatim, wikipedia, overpass, wikidata=wikidata)

            coords = Coordinates(latitude=-34.6083, longitude=-58.3712)
            _, pois = await aggregator.discover(coords, lang="es", radius_m=150)

    assert len(pois) == 1
    casa = pois[0]
    assert casa.wikidata_id == "Q478926"
    assert casa.architectural_style == "eclecticismo"
    assert casa.website == "https://www.casarosada.gob.ar/"
    assert casa.opening_hours == "Sa-Su 10:00-18:00"
    assert casa.guided_tours == "yes"
    assert "Historia" in casa.sections
    assert "Fuerte de Buenos Aires" in casa.sections["Historia"]
