"""Tests for Nominatim, Wikipedia, Overpass, and GeoAggregator merging."""

from __future__ import annotations

import httpx
import pytest
import respx

from sightseeing.config import Settings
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

        # First Overpass mirror fails (504), second mirror succeeds.
        mock.post("https://overpass.openstreetmap.fr/api/interpreter").mock(return_value=httpx.Response(504))
        mock.post("https://overpass-api.de/api/interpreter").mock(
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
async def test_aggregator_enforces_strict_same_block_radius_no_expansion() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nominatim.openstreetmap.org/reverse").mock(
            return_value=httpx.Response(
                200,
                json={
                    "display_name": "9 de Julio, Ciudad de Mendoza, Mendoza, Argentina",
                    "address": {"road": "9 de Julio", "city": "Ciudad de Mendoza", "country": "Argentina"},
                },
            )
        )

        # Even if Wikipedia returns a distant POI (~240 m) and Overpass fails, never expand beyond 100 m.
        es_route = mock.get("https://es.wikipedia.org/w/api.php").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "query": {
                            "geosearch": [
                                {
                                    "pageid": 7023788,
                                    "title": "Edificio Gómez (Mendoza)",
                                    "lat": -32.890944,
                                    "lon": -68.839278,
                                }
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
                                    "pageid": 7023788,
                                    "title": "Edificio Gómez (Mendoza)",
                                    "extract": "Edificio histórico en Avenida San Martín.",
                                }
                            ]
                        }
                    },
                ),
            ]
        )
        en_route = mock.get("https://en.wikipedia.org/w/api.php").mock(
            return_value=httpx.Response(200, json={"query": {"geosearch": []}})
        )

        mock.post("https://overpass.openstreetmap.fr/api/interpreter").mock(return_value=httpx.Response(504))
        mock.post("https://overpass-api.de/api/interpreter").mock(return_value=httpx.Response(502))

        async with httpx.AsyncClient() as client:
            nominatim = NominatimService(client, min_interval_sec=0.0)
            wikipedia = WikipediaService(client)
            overpass = OverpassService(client)
            aggregator = GeoAggregator(nominatim, wikipedia, overpass)

            coords = Coordinates(latitude=-32.889466, longitude=-68.840612)
            _, pois = await aggregator.discover(coords, lang="es", radius_m=100)

    assert pois == []
    geosearch_radii = [
        int(call.request.url.params["gsradius"])
        for call in list(es_route.calls) + list(en_route.calls)
        if call.request.url.params.get("list") == "geosearch"
    ]
    assert geosearch_radii == [100, 100]


@pytest.mark.asyncio
async def test_aggregator_same_block_street_filtering_and_heritage_category() -> None:
    cfg = Settings(_env_file=None, telegram_bot_token="", gemini_api_key="")
    assert cfg.default_radius_m == 100

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nominatim.openstreetmap.org/reverse").mock(
            return_value=httpx.Response(
                200,
                json={
                    "display_name": "Espejo, Ciudad de Mendoza, Mendoza, Argentina",
                    "address": {"road": "Espejo", "city": "Ciudad de Mendoza", "country": "Argentina"},
                },
            )
        )
        mock.get("https://es.wikipedia.org/w/api.php").mock(
            return_value=httpx.Response(200, json={"query": {"geosearch": []}})
        )
        mock.get("https://en.wikipedia.org/w/api.php").mock(
            return_value=httpx.Response(200, json={"query": {"geosearch": []}})
        )
        mock.post("https://overpass-api.de/api/interpreter").mock(return_value=httpx.Response(504))
        mock.post("https://overpass.openstreetmap.fr/api/interpreter").mock(
            return_value=httpx.Response(
                200,
                json={
                    "elements": [
                        {
                            "type": "node",
                            "id": 1001,
                            "lat": -32.89026,
                            "lon": -68.84080,
                            "tags": {
                                "name": "Templo Paralelo",
                                "amenity": "place_of_worship",
                                "addr:street": "Sarmiento",
                            },
                        },
                        {
                            "type": "node",
                            "id": 1002,
                            "lat": -32.88950,
                            "lon": -68.84040,
                            "tags": {
                                "name": "Esquina Patrimonial",
                                "heritage": "4",
                                "addr:street": "9 de Julio",
                            },
                        },
                        {
                            "type": "way",
                            "id": 1003,
                            "center": {"lat": -32.88950, "lon": -68.84150},
                            "tags": {
                                "name": "Teatro Espejo",
                                "amenity": "theatre",
                                "addr:street": "Espejo",
                                "heritage": "1",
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

            coords = Coordinates(latitude=-32.88950, longitude=-68.84080)
            _, pois = await aggregator.discover(coords, lang="es", radius_m=100)

    names = [p.name for p in pois]
    assert "Templo Paralelo" not in names
    assert set(names) == {"Esquina Patrimonial", "Teatro Espejo"}
    assert all(p.distance_m <= 100.0 for p in pois)

    by_name = {p.name: p for p in pois}
    assert by_name["Esquina Patrimonial"].category == "heritage site"
    assert by_name["Teatro Espejo"].street == "Espejo"
    assert by_name["Teatro Espejo"].score > by_name["Esquina Patrimonial"].score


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
                json={
                    "display_name": "Plaza de Mayo, Buenos Aires",
                    "address": {"road": "Balcarce", "house_number": "50", "city": "Buenos Aires"},
                },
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
            _, pois = await aggregator.discover(coords, lang="es", radius_m=100)

    assert len(pois) == 1
    casa = pois[0]
    assert casa.wikidata_id == "Q478926"
    assert casa.address == "Balcarce 50, Buenos Aires"
    assert casa.architectural_style == "eclecticismo"
    assert casa.website == "https://www.casarosada.gob.ar/"
    assert casa.opening_hours == "Sa-Su 10:00-18:00"
    assert casa.guided_tours == "yes"
    assert "Historia" in casa.sections
    assert "Fuerte de Buenos Aires" in casa.sections["Historia"]
