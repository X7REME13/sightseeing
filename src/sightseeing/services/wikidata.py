"""Wikidata structured property client for architecture, heritage, dimensions, and URLs."""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "Sightseeing/0.1 (+https://github.com/X7REME13/sightseeing)"
WIKIDATA_API_URL = "https://www.wikidata.org/w/api.php"

_YEAR_RE = re.compile(r"^[+-]?(\d{3,4})")

# Claims mapping Q-IDs to human-readable labels via a single follow-up batch lookup.
_QID_PROPS = {
    "P149": "architectural_style",
    "P84": "architect",
    "P1435": "heritage",
    "P186": "material",
}


@dataclass(slots=True)
class WikidataFacts:
    """Structured factual metadata resolved from a Wikidata Q-ID."""

    wikidata_id: str
    architectural_style: str | None = None
    architect: str | None = None
    start_date: str | None = None
    heritage: str | None = None
    material: str | None = None
    height_m: float | None = None
    website: str | None = None
    description: str | None = None


def _first_claim_datavalue(claims: dict[str, Any], prop: str) -> dict[str, Any] | None:
    prop_list = claims.get(prop)
    if not isinstance(prop_list, list) or not prop_list:
        return None
    mainsnak = prop_list[0].get("mainsnak") if isinstance(prop_list[0], dict) else None
    if not isinstance(mainsnak, dict) or mainsnak.get("snaktype") != "value":
        return None
    datavalue = mainsnak.get("datavalue")
    return datavalue if isinstance(datavalue, dict) else None


def _extract_qids(claims: dict[str, Any], prop: str, max_items: int = 2) -> list[str]:
    prop_list = claims.get(prop)
    if not isinstance(prop_list, list):
        return []
    qids: list[str] = []
    for entry in prop_list[:max_items]:
        if not isinstance(entry, dict):
            continue
        mainsnak = entry.get("mainsnak") or {}
        if mainsnak.get("snaktype") != "value":
            continue
        val = (mainsnak.get("datavalue") or {}).get("value")
        if isinstance(val, dict) and isinstance(val.get("id"), str):
            qids.append(val["id"])
    return qids


def _extract_year(claims: dict[str, Any], *props: str) -> str | None:
    for prop in props:
        dv = _first_claim_datavalue(claims, prop)
        if not dv:
            continue
        raw_time = (dv.get("value") or {}).get("time")
        if isinstance(raw_time, str):
            match = _YEAR_RE.match(raw_time)
            if match:
                return match.group(1)
    return None


def _extract_height_m(claims: dict[str, Any]) -> float | None:
    dv = _first_claim_datavalue(claims, "P2048")
    if not dv:
        return None
    val = dv.get("value") or {}
    amount = val.get("amount")
    unit = str(val.get("unit") or "")
    if amount is None:
        return None
    try:
        num = float(str(amount).lstrip("+"))
    except ValueError:
        return None
    # Q11573 is meter in Wikidata units.
    if "Q174728" in unit:  # centimeter
        return round(num / 100.0, 2)
    return round(num, 2)


class WikidataService:
    """Async batch client fetching architectural & visitor facts from Wikidata."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_sec: float = 4.0,
        cache_ttl_sec: float = 7200.0,
    ) -> None:
        self._client = client
        self._user_agent = user_agent
        self._timeout_sec = timeout_sec
        self._cache_ttl_sec = cache_ttl_sec
        self._cache: dict[tuple[str, str], tuple[float, WikidataFacts]] = {}

    async def fetch_entities(
        self,
        qids: list[str],
        *,
        lang: str = "es",
    ) -> dict[str, WikidataFacts]:
        """Resolve structured architectural, historical, and visitor properties for Q-IDs."""
        short_lang = "en" if lang.lower().startswith("en") else "es"
        unique_qids = [q.strip().upper() for q in dict.fromkeys(qids) if q and q.strip().upper().startswith("Q")]
        if not unique_qids:
            return {}

        now = time.monotonic()
        results: dict[str, WikidataFacts] = {}
        missing: list[str] = []
        for qid in unique_qids:
            cached = self._cache.get((qid, short_lang))
            if cached and (now - cached[0]) < self._cache_ttl_sec:
                results[qid] = cached[1]
            else:
                missing.append(qid)

        if not missing:
            return results

        headers = {"User-Agent": self._user_agent, "Accept": "application/json"}
        try:
            resp = await self._client.get(
                WIKIDATA_API_URL,
                params={
                    "action": "wbgetentities",
                    "ids": "|".join(missing[:20]),
                    "props": "claims|descriptions",
                    "languages": "es|en",
                    "format": "json",
                },
                headers=headers,
                timeout=self._timeout_sec,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:
            logger.warning("Wikidata wbgetentities failed: %s", exc)
            return results

        entities = payload.get("entities") or {}
        referenced_qids: set[str] = set()
        raw_ref_map: dict[str, dict[str, list[str]]] = {}

        for qid in missing:
            ent = entities.get(qid)
            if not isinstance(ent, dict) or ent.get("missing") is not None:
                continue
            claims = ent.get("claims") or {}
            refs: dict[str, list[str]] = {}
            for prop, field_name in _QID_PROPS.items():
                extracted = _extract_qids(claims, prop)
                if extracted:
                    refs[field_name] = extracted
                    referenced_qids.update(extracted)
            raw_ref_map[qid] = refs

        labels_by_qid: dict[str, str] = {}
        if referenced_qids:
            try:
                lbl_resp = await self._client.get(
                    WIKIDATA_API_URL,
                    params={
                        "action": "wbgetentities",
                        "ids": "|".join(sorted(referenced_qids)[:40]),
                        "props": "labels",
                        "languages": f"{short_lang}|en|es",
                        "format": "json",
                    },
                    headers=headers,
                    timeout=self._timeout_sec,
                )
                lbl_resp.raise_for_status()
                lbl_entities = (lbl_resp.json().get("entities") or {})
                for rq_id, rent in lbl_entities.items():
                    if not isinstance(rent, dict):
                        continue
                    labels = rent.get("labels") or {}
                    chosen = (
                        labels.get(short_lang)
                        or labels.get("es")
                        or labels.get("en")
                    )
                    if isinstance(chosen, dict) and chosen.get("value"):
                        labels_by_qid[rq_id] = str(chosen["value"]).strip()
            except Exception as exc:
                logger.warning("Wikidata label lookup failed: %s", exc)

        for qid in missing:
            ent = entities.get(qid)
            if not isinstance(ent, dict) or ent.get("missing") is not None:
                continue
            claims = ent.get("claims") or {}
            refs = raw_ref_map.get(qid, {})

            def _join_labels(field_name: str) -> str | None:
                names = [labels_by_qid[r] for r in refs.get(field_name, []) if r in labels_by_qid]
                return ", ".join(names) if names else None

            website_dv = _first_claim_datavalue(claims, "P856")
            website = (
                str(website_dv["value"]).strip()
                if website_dv and isinstance(website_dv.get("value"), str)
                else None
            )
            descriptions = ent.get("descriptions") or {}
            desc_obj = descriptions.get(short_lang) or descriptions.get("es") or descriptions.get("en")
            description = (
                str(desc_obj["value"]).strip()
                if isinstance(desc_obj, dict) and desc_obj.get("value")
                else None
            )

            facts = WikidataFacts(
                wikidata_id=qid,
                architectural_style=_join_labels("architectural_style"),
                architect=_join_labels("architect"),
                start_date=_extract_year(claims, "P571", "P1619"),
                heritage=_join_labels("heritage"),
                material=_join_labels("material"),
                height_m=_extract_height_m(claims),
                website=website,
                description=description,
            )
            results[qid] = facts
            self._cache[(qid, short_lang)] = (time.monotonic(), facts)

        return results
