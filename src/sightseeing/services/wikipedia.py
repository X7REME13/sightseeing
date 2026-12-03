"""Wikipedia GeoSearch, batch extracts, and full-section article parser client."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = "Sightseeing/0.1 (+https://github.com/X7REME13/sightseeing)"

_HEADING_RE = re.compile(r"^\s*={2,6}\s*(.+?)\s*={2,6}\s*$")

_BOILERPLATE_SECTIONS = frozenset(
    {
        "referencias",
        "enlaces externos",
        "véase también",
        "vease tambien",
        "bibliografía",
        "bibliografia",
        "notas",
        "notas y referencias",
        "galería",
        "galeria",
        "references",
        "external links",
        "see also",
        "further reading",
        "notes",
        "gallery",
    }
)


def parse_wiki_sections(text: str) -> dict[str, str]:
    """Split MediaWiki plain-text extract headings (`== ... ==`) into clean section text."""
    if not text or not text.strip():
        return {}

    sections: dict[str, list[str]] = {}
    current_heading = "intro"
    sections[current_heading] = []

    for line in text.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            heading = match.group(1).strip()
            if heading.lower() in _BOILERPLATE_SECTIONS:
                current_heading = "__skip__"
            else:
                current_heading = heading
                sections.setdefault(current_heading, [])
            continue
        if current_heading == "__skip__":
            continue
        stripped = line.strip()
        if stripped:
            sections.setdefault(current_heading, []).append(stripped)

    return {
        heading: " ".join(lines).strip()
        for heading, lines in sections.items()
        if lines and heading != "__skip__"
    }


@dataclass(slots=True)
class WikipediaCandidate:
    """Raw geotagged Wikipedia article enriched with summary extract and Wikidata ID."""

    poi_key: str
    pageid: int
    lang: str
    title: str
    latitude: float
    longitude: float
    summary: str
    source_url: str | None = None
    image_url: str | None = None
    wikidata_id: str | None = None


class WikipediaService:
    """Fetches geotagged Wikipedia articles, summaries, and full sectioned text."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        user_agent: str = DEFAULT_USER_AGENT,
        article_cache_ttl_sec: float = 3600.0,
    ) -> None:
        self._client = client
        self._user_agent = user_agent
        self._article_cache_ttl_sec = article_cache_ttl_sec
        self._article_cache: dict[tuple[str, str], tuple[float, tuple[str, dict[str, str]]]] = {}

    async def _query_edition(
        self,
        lat: float,
        lon: float,
        radius_m: int,
        lang: str,
        limit: int,
    ) -> list[WikipediaCandidate]:
        api_url = f"https://{lang}.wikipedia.org/w/api.php"
        clamped_radius = max(30, min(10_000, int(radius_m)))
        headers = {"User-Agent": self._user_agent, "Accept": "application/json"}

        try:
            geo_resp = await self._client.get(
                api_url,
                params={
                    "action": "query",
                    "list": "geosearch",
                    "gscoord": f"{lat:.6f}|{lon:.6f}",
                    "gsradius": clamped_radius,
                    "gslimit": limit,
                    "format": "json",
                    "formatversion": 2,
                },
                headers=headers,
                timeout=8.0,
            )
            geo_resp.raise_for_status()
            geo_data = geo_resp.json()
        except Exception as exc:
            logger.warning("Wikipedia geosearch (%s) failed: %s", lang, exc)
            return []

        raw_hits: list[dict[str, Any]] = (geo_data.get("query") or {}).get("geosearch") or []
        if not raw_hits:
            return []

        page_ids = [str(item["pageid"]) for item in raw_hits if item.get("pageid")]
        if not page_ids:
            return []

        pages_by_id: dict[int, dict[str, Any]] = {}
        try:
            detail_resp = await self._client.get(
                api_url,
                params={
                    "action": "query",
                    "pageids": "|".join(page_ids),
                    "prop": "extracts|pageimages|info|pageprops",
                    "exintro": 1,
                    "explaintext": 1,
                    "exchars": 1400,
                    "inprop": "url",
                    "piprop": "thumbnail",
                    "pithumbsize": 640,
                    "ppprop": "wikibase_item",
                    "format": "json",
                    "formatversion": 2,
                },
                headers=headers,
                timeout=8.0,
            )
            detail_resp.raise_for_status()
            detail_data = detail_resp.json()
            for page in (detail_data.get("query") or {}).get("pages") or []:
                if isinstance(page, dict) and "pageid" in page:
                    pages_by_id[int(page["pageid"])] = page
        except Exception as exc:
            logger.warning("Wikipedia batch enrichment (%s) failed: %s", lang, exc)

        candidates: list[WikipediaCandidate] = []
        for hit in raw_hits:
            pageid = int(hit["pageid"])
            detail = pages_by_id.get(pageid, {})
            title = str(detail.get("title") or hit.get("title") or "").strip()
            if not title:
                continue

            extract = str(detail.get("extract") or "").strip()
            thumbnail = detail.get("thumbnail")
            image_url = thumbnail.get("source") if isinstance(thumbnail, dict) else None
            source_url = detail.get("fullurl") or f"https://{lang}.wikipedia.org/?curid={pageid}"
            pageprops = detail.get("pageprops")
            wikidata_id = (
                str(pageprops["wikibase_item"]).strip()
                if isinstance(pageprops, dict) and pageprops.get("wikibase_item")
                else None
            )

            candidates.append(
                WikipediaCandidate(
                    poi_key=f"wp:{lang}:{pageid}",
                    pageid=pageid,
                    lang=lang,
                    title=title,
                    latitude=float(hit["lat"]),
                    longitude=float(hit["lon"]),
                    summary=extract,
                    source_url=source_url,
                    image_url=image_url,
                    wikidata_id=wikidata_id,
                )
            )
        return candidates

    async def search_nearby(
        self,
        lat: float,
        lon: float,
        radius_m: int = 100,
        lang: str = "es",
        limit: int = 12,
    ) -> list[WikipediaCandidate]:
        """Fetch nearby Wikipedia articles in `lang`, falling back to `en` if sparse."""
        primary_lang = "en" if lang.lower().startswith("en") else "es"
        results = await self._query_edition(lat, lon, radius_m, primary_lang, limit)

        # If localized edition has fewer than 3 hits, augment from English Wikipedia.
        if primary_lang != "en" and len(results) < 3:
            en_results = await self._query_edition(lat, lon, radius_m, "en", limit)
            seen_titles = {item.title.lower() for item in results}
            for item in en_results:
                if item.title.lower() not in seen_titles:
                    results.append(item)
                    seen_titles.add(item.title.lower())

        return results

    async def fetch_summaries_by_titles(
        self,
        titles_by_lang: dict[str, list[str]],
    ) -> dict[str, tuple[str, str | None, str | None, str | None]]:
        """Batch-fetch `(summary, fullurl, image_url, wikidata_id)` keyed by `'lang:Title'`."""
        enriched: dict[str, tuple[str, str | None, str | None, str | None]] = {}
        headers = {"User-Agent": self._user_agent, "Accept": "application/json"}

        for lang, raw_titles in titles_by_lang.items():
            titles = [t.strip() for t in dict.fromkeys(raw_titles) if t.strip()]
            if not titles:
                continue
            api_url = f"https://{lang}.wikipedia.org/w/api.php"
            try:
                resp = await self._client.get(
                    api_url,
                    params={
                        "action": "query",
                        "titles": "|".join(titles[:20]),
                        "redirects": 1,
                        "prop": "extracts|pageimages|info|pageprops",
                        "exintro": 1,
                        "explaintext": 1,
                        "exchars": 900,
                        "inprop": "url",
                        "piprop": "thumbnail",
                        "pithumbsize": 640,
                        "ppprop": "wikibase_item",
                        "format": "json",
                        "formatversion": 2,
                    },
                    headers=headers,
                    timeout=8.0,
                )
                resp.raise_for_status()
                data = resp.json()
            except Exception as exc:
                logger.warning("Wikipedia title batch fetch (%s) failed: %s", lang, exc)
                continue

            query_block = data.get("query") or {}
            redirect_map = {
                str(r["from"]): str(r["to"])
                for r in (query_block.get("redirects") or [])
                if isinstance(r, dict) and r.get("from") and r.get("to")
            }
            norm_map = {
                str(n["from"]): str(n["to"])
                for n in (query_block.get("normalized") or [])
                if isinstance(n, dict) and n.get("from") and n.get("to")
            }
            pages_by_title = {
                str(page.get("title")): page
                for page in (query_block.get("pages") or [])
                if isinstance(page, dict) and page.get("title") and not page.get("missing")
            }

            for orig_title in titles:
                canonical = orig_title.replace("_", " ")
                canonical = norm_map.get(canonical, canonical)
                canonical = redirect_map.get(canonical, canonical)
                page = pages_by_title.get(canonical)
                if not page:
                    continue
                extract = str(page.get("extract") or "").strip()
                if not extract:
                    continue
                thumb = page.get("thumbnail")
                image_url = thumb.get("source") if isinstance(thumb, dict) else None
                fullurl = page.get("fullurl")
                pageprops = page.get("pageprops")
                wikidata_id = (
                    str(pageprops["wikibase_item"]).strip()
                    if isinstance(pageprops, dict) and pageprops.get("wikibase_item")
                    else None
                )
                enriched[f"{lang}:{orig_title}"] = (extract, fullurl, image_url, wikidata_id)

        return enriched

    async def _fetch_single_full_article(
        self,
        lang: str,
        title: str,
    ) -> tuple[str, tuple[str, dict[str, str]]]:
        key = (lang, title)
        now = time.monotonic()
        cached = self._article_cache.get(key)
        if cached and (now - cached[0]) < self._article_cache_ttl_sec:
            return f"{lang}:{title}", cached[1]

        api_url = f"https://{lang}.wikipedia.org/w/api.php"
        headers = {"User-Agent": self._user_agent, "Accept": "application/json"}
        try:
            resp = await self._client.get(
                api_url,
                params={
                    "action": "query",
                    "titles": title,
                    "redirects": 1,
                    "prop": "extracts",
                    "explaintext": 1,
                    "format": "json",
                    "formatversion": 2,
                },
                headers=headers,
                timeout=4.5,
            )
            resp.raise_for_status()
            data = resp.json()
            pages = (data.get("query") or {}).get("pages") or []
            if not pages or not isinstance(pages[0], dict):
                return f"{lang}:{title}", ("", {})
            raw_extract = str(pages[0].get("extract") or "").strip()
            if not raw_extract:
                return f"{lang}:{title}", ("", {})
            truncated = raw_extract[:6000].strip()
            sections = parse_wiki_sections(truncated)
            value = (truncated, sections)
            self._article_cache[key] = (time.monotonic(), value)
            return f"{lang}:{title}", value
        except Exception as exc:
            logger.warning("Wikipedia full article fetch failed (%s:%s): %s", lang, title, exc)
            return f"{lang}:{title}", ("", {})

    async def fetch_full_articles(
        self,
        items: list[tuple[str, str]],
    ) -> dict[str, tuple[str, dict[str, str]]]:
        """Fetch full plain-text sectioned articles concurrently for `(lang, title)` pairs."""
        unique = list(dict.fromkeys((lang.strip().lower(), title.strip()) for lang, title in items if title.strip()))
        if not unique:
            return {}

        results = await asyncio.gather(
            *(self._fetch_single_full_article(lang, title) for lang, title in unique),
            return_exceptions=True,
        )
        out: dict[str, tuple[str, dict[str, str]]] = {}
        for item in results:
            if isinstance(item, tuple):
                key, value = item
                if value[0] or value[1]:
                    out[key] = value
        return out
