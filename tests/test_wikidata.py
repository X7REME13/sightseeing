"""Tests for the Wikidata structured property batch client."""

from __future__ import annotations

import httpx
import pytest
import respx

from sightseeing.services.wikidata import WikidataService


@pytest.mark.asyncio
async def test_wikidata_parses_architecture_heritage_dimensions_and_caches() -> None:
    with respx.mock(assert_all_called=False) as mock:
        route = mock.get("https://www.wikidata.org/w/api.php").mock(
            side_effect=[
                # 1. Entity claims response
                httpx.Response(
                    200,
                    json={
                        "entities": {
                            "Q478926": {
                                "id": "Q478926",
                                "descriptions": {
                                    "es": {"language": "es", "value": "sede del Poder Ejecutivo de Argentina"}
                                },
                                "claims": {
                                    "P149": [
                                        {
                                            "mainsnak": {
                                                "snaktype": "value",
                                                "datavalue": {"value": {"id": "Q186363"}},
                                            }
                                        }
                                    ],
                                    "P84": [
                                        {
                                            "mainsnak": {
                                                "snaktype": "value",
                                                "datavalue": {"value": {"id": "Q5479161"}},
                                            }
                                        }
                                    ],
                                    "P571": [
                                        {
                                            "mainsnak": {
                                                "snaktype": "value",
                                                "datavalue": {"value": {"time": "+1898-01-01T00:00:00Z"}},
                                            }
                                        }
                                    ],
                                    "P1435": [
                                        {
                                            "mainsnak": {
                                                "snaktype": "value",
                                                "datavalue": {"value": {"id": "Q999001"}},
                                            }
                                        }
                                    ],
                                    "P186": [
                                        {
                                            "mainsnak": {
                                                "snaktype": "value",
                                                "datavalue": {"value": {"id": "Q999002"}},
                                            }
                                        }
                                    ],
                                    "P2048": [
                                        {
                                            "mainsnak": {
                                                "snaktype": "value",
                                                "datavalue": {
                                                    "value": {
                                                        "amount": "+28.5",
                                                        "unit": "http://www.wikidata.org/entity/Q11573",
                                                    }
                                                },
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
                # 2. Label lookup response
                httpx.Response(
                    200,
                    json={
                        "entities": {
                            "Q186363": {"labels": {"es": {"value": "eclecticismo"}}},
                            "Q5479161": {"labels": {"es": {"value": "Francesco Tamburini"}}},
                            "Q999001": {"labels": {"es": {"value": "Monumento Histórico Nacional"}}},
                            "Q999002": {"labels": {"es": {"value": "mármol y mampostería"}}},
                        }
                    },
                ),
            ]
        )

        async with httpx.AsyncClient() as client:
            service = WikidataService(client)
            first = await service.fetch_entities(["Q478926"], lang="es")
            second = await service.fetch_entities(["Q478926"], lang="es")

    assert route.call_count == 2
    assert "Q478926" in first
    facts = first["Q478926"]
    assert facts.architectural_style == "eclecticismo"
    assert facts.architect == "Francesco Tamburini"
    assert facts.start_date == "1898"
    assert facts.heritage == "Monumento Histórico Nacional"
    assert facts.material == "mármol y mampostería"
    assert facts.height_m == 28.5
    assert facts.website == "https://www.casarosada.gob.ar/"
    # Second call should come from in-memory TTL cache
    assert second["Q478926"] == facts


@pytest.mark.asyncio
async def test_wikidata_returns_empty_on_network_error() -> None:
    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://www.wikidata.org/w/api.php").mock(return_value=httpx.Response(503))
        async with httpx.AsyncClient() as client:
            service = WikidataService(client)
            res = await service.fetch_entities(["Q123"], lang="es")
    assert res == {}
