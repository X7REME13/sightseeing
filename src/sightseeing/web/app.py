"""FastAPI application integrating REST API, SSE live sync, static Leaflet UI, and Telegram."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from telegram import Update

from sightseeing import __version__
from sightseeing.bot.runner import (
    build_telegram_application,
    start_telegram_bot,
    stop_telegram_bot,
)
from sightseeing.config import Settings
from sightseeing.database import Database
from sightseeing.models import (
    Coordinates,
    DiscoveryResponse,
    HistoricalPOI,
    LiveUpdateOutcome,
    NarrationResult,
    PlaceContext,
    SessionSnapshot,
)
from sightseeing.services.aggregator import GeoAggregator
from sightseeing.services.engine import SessionEventBus, TourismEngine
from sightseeing.services.narrator import GeminiNarrator
from sightseeing.services.nominatim import NominatimService
from sightseeing.services.overpass import OverpassService
from sightseeing.services.tts import GoogleTTSService
from sightseeing.services.wikidata import WikidataService
from sightseeing.services.wikipedia import WikipediaService

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "static"
_AUDIO_ID_RE = re.compile(r"^[a-f0-9]{16,64}$")


class DiscoverRequest(BaseModel):
    """Payload for `POST /api/discover`."""

    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    accuracy_m: float | None = Field(default=None, ge=0.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)
    language: Literal["es", "en"] | None = None
    radius_m: int | None = Field(default=None, ge=30, le=3000)
    audio: bool = True
    session_id: str | None = None


class ExploreRequest(BaseModel):
    """Payload for `POST /api/explore`."""

    query: str = Field(min_length=2, max_length=200)
    language: Literal["es", "en"] | None = None
    radius_m: int | None = Field(default=None, ge=30, le=3000)
    audio: bool = True
    session_id: str | None = None


class CreateSessionRequest(BaseModel):
    """Payload for `POST /api/sessions`."""

    language: Literal["es", "en"] | None = None
    radius_m: int | None = Field(default=None, ge=30, le=3000)


class SessionLocationRequest(BaseModel):
    """Payload for `POST /api/sessions/{session_id}/location`."""

    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    accuracy_m: float | None = Field(default=None, ge=0.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)
    is_initial: bool = False
    audio: bool = True
    language: Literal["es", "en"] | None = None
    radius_m: int | None = Field(default=None, ge=30, le=3000)


class NarratePoiResponse(BaseModel):
    """Response for `POST /api/sessions/{session_id}/poi/{poi_key}/narrate`."""

    poi: HistoricalPOI
    narration: NarrationResult
    audio_url: str | None = None


class NearbyRequest(BaseModel):
    """Payload for `POST /api/nearby`."""

    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)
    language: Literal["es", "en"] | None = None
    radius_m: int = Field(default=300, ge=30, le=3000)
    limit: int = Field(default=15, ge=1, le=30)


class NearbyResponse(BaseModel):
    """Read-only nearby landmarks payload without mutating session history."""

    coordinates: Coordinates
    place: PlaceContext | None = None
    radius_m: int
    pois: list[HistoricalPOI] = Field(default_factory=list)


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the unified FastAPI + Telegram Bot application."""
    cfg = settings or Settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        logging.basicConfig(
            level=getattr(logging, cfg.log_level.upper(), logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        cfg.audio_cache_dir.mkdir(parents=True, exist_ok=True)

        db = Database(
            cfg.db_path,
            default_language=cfg.default_language,
            default_radius_m=cfg.default_radius_m,
            default_audio_mode=cfg.default_audio_mode,
        )
        await db.init()

        http_client = httpx.AsyncClient(follow_redirects=True)
        nominatim = NominatimService(http_client)
        wikipedia = WikipediaService(http_client)
        overpass = OverpassService(http_client)
        wikidata = WikidataService(http_client)
        aggregator = GeoAggregator(nominatim, wikipedia, overpass, wikidata=wikidata)
        narrator = GeminiNarrator(cfg)
        tts = GoogleTTSService(cfg)
        event_bus = SessionEventBus()

        engine = TourismEngine(
            settings=cfg,
            db=db,
            aggregator=aggregator,
            narrator=narrator,
            tts=tts,
            event_bus=event_bus,
        )

        ptb_app = build_telegram_application(cfg, engine)
        if ptb_app is not None:
            await start_telegram_bot(ptb_app, cfg)

        app.state.settings = cfg
        app.state.db = db
        app.state.http_client = http_client
        app.state.engine = engine
        app.state.ptb_app = ptb_app

        try:
            yield
        finally:
            if ptb_app is not None:
                await stop_telegram_bot(ptb_app)
            await http_client.aclose()
            await db.close()

    app = FastAPI(
        title="Sightseeing",
        version=__version__,
        description="Real-time historical tourism assistant with Telegram Live Location, Gemini AI, and Leaflet.",
        lifespan=lifespan,
    )

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon() -> Response:
        return Response(status_code=204)

    @app.get("/api/health")
    async def health(request: Request) -> dict[str, object]:
        ptb = getattr(request.app.state, "ptb_app", None)
        return {
            "status": "ok",
            "version": __version__,
            "telegram_configured": cfg.is_telegram_configured,
            "telegram_active": ptb is not None,
            "telegram_mode": cfg.telegram_mode,
            "gemini_configured": cfg.is_gemini_configured,
            "tts_engine": cfg.tts_engine,
            "default_language": cfg.default_language,
            "default_radius_m": cfg.default_radius_m,
            "default_audio_mode": cfg.default_audio_mode,
        }

    @app.post("/api/discover", response_model=DiscoveryResponse)
    async def api_discover(body: DiscoverRequest, request: Request) -> DiscoveryResponse:
        engine: TourismEngine = request.app.state.engine
        if body.session_id:
            session = await engine.db.get_session(body.session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Session not found.")

        coords = Coordinates(
            latitude=body.latitude,
            longitude=body.longitude,
            accuracy_m=body.accuracy_m,
            heading=body.heading,
        )
        return await engine.discover(
            coords,
            lang=body.language or cfg.default_language,
            radius_m=body.radius_m or cfg.default_radius_m,
            generate_audio=body.audio,
            session_id=body.session_id,
        )

    @app.post("/api/explore", response_model=DiscoveryResponse)
    async def api_explore(body: ExploreRequest, request: Request) -> DiscoveryResponse:
        engine: TourismEngine = request.app.state.engine
        if body.session_id:
            session = await engine.db.get_session(body.session_id)
            if session is None:
                raise HTTPException(status_code=404, detail="Session not found.")

        result = await engine.explore_place(
            body.query,
            lang=body.language or cfg.default_language,
            radius_m=body.radius_m or cfg.default_radius_m,
            generate_audio=body.audio,
            session_id=body.session_id,
        )
        if result is None:
            raise HTTPException(status_code=404, detail=f"Place not found: {body.query}")
        return result

    @app.post("/api/nearby", response_model=NearbyResponse)
    async def api_nearby(body: NearbyRequest, request: Request) -> NearbyResponse:
        engine: TourismEngine = request.app.state.engine
        coords = Coordinates(
            latitude=body.latitude,
            longitude=body.longitude,
            heading=body.heading,
        )
        place, pois = await engine.aggregator.discover(
            coords,
            lang=body.language or cfg.default_language,
            radius_m=body.radius_m,
            limit=body.limit,
            enrich=False,
        )
        pois.sort(key=lambda item: (item.distance_m, -item.score))
        return NearbyResponse(
            coordinates=coords,
            place=place,
            radius_m=body.radius_m,
            pois=pois,
        )

    @app.post("/api/sessions")
    async def api_create_session(
        request: Request,
        body: CreateSessionRequest | None = None,
    ) -> dict[str, object]:
        engine: TourismEngine = request.app.state.engine
        lang = (body.language if body and body.language else cfg.default_language)
        radius = (body.radius_m if body and body.radius_m else cfg.default_radius_m)
        session_id = await engine.db.create_web_session(language=lang, radius_m=radius)
        return {
            "session_id": session_id,
            "language": lang,
            "radius_m": radius,
            "map_url": f"{cfg.public_base_url}/?session={session_id}",
        }

    @app.get("/api/sessions/{session_id}", response_model=SessionSnapshot)
    async def api_get_session(session_id: str, request: Request) -> SessionSnapshot:
        engine: TourismEngine = request.app.state.engine
        snapshot = await engine.db.get_session_snapshot(session_id)
        if snapshot is None:
            raise HTTPException(status_code=404, detail="Session not found.")
        return snapshot

    @app.post("/api/sessions/{session_id}/location", response_model=LiveUpdateOutcome)
    async def api_session_location(
        session_id: str,
        body: SessionLocationRequest,
        request: Request,
    ) -> LiveUpdateOutcome:
        engine: TourismEngine = request.app.state.engine
        session = await engine.db.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found.")

        coords = Coordinates(
            latitude=body.latitude,
            longitude=body.longitude,
            accuracy_m=body.accuracy_m,
            heading=body.heading,
        )
        return await engine.handle_session_location(
            session_id,
            coords,
            is_initial=body.is_initial,
            lang=body.language,
            radius_m=body.radius_m,
            audio_enabled=body.audio,
        )

    @app.post("/api/sessions/{session_id}/poi/{poi_key:path}/narrate", response_model=NarratePoiResponse)
    async def api_narrate_poi(
        session_id: str,
        poi_key: str,
        request: Request,
        lang: Literal["es", "en"] | None = Query(default=None),
        audio: bool = Query(default=True),
    ) -> NarratePoiResponse:
        engine: TourismEngine = request.app.state.engine
        result = await engine.narrate_poi_from_session(
            session_id,
            poi_key,
            lang=lang,
            generate_audio=audio,
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Session or POI not found.")
        poi, narration, audio_asset = result
        return NarratePoiResponse(
            poi=poi,
            narration=narration,
            audio_url=engine.build_audio_url(audio_asset),
        )

    @app.post("/api/sessions/{session_id}/audio")
    async def api_session_audio(
        session_id: str,
        request: Request,
        lang: Literal["es", "en"] | None = Query(default=None),
    ) -> dict[str, str | None]:
        engine: TourismEngine = request.app.state.engine
        result = await engine.synthesize_session_latest_audio(session_id, lang=lang)
        if result is None:
            raise HTTPException(
                status_code=404,
                detail="No narration available for audio synthesis in this session.",
            )
        headline, audio = result
        return {
            "headline": headline,
            "audio_url": engine.build_audio_url(audio),
        }

    @app.post("/api/sessions/{session_id}/reset")
    async def api_reset_session(session_id: str, request: Request) -> dict[str, object]:
        engine: TourismEngine = request.app.state.engine
        session = await engine.db.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found.")
        cleared = await engine.db.reset_session_pois(session_id)
        engine.event_bus.publish(session_id, "session_reset", {"cleared": cleared})
        return {"session_id": session_id, "cleared": cleared}

    @app.get("/api/sessions/{session_id}/stream")
    async def api_session_stream(session_id: str, request: Request) -> StreamingResponse:
        engine: TourismEngine = request.app.state.engine
        session = await engine.db.get_session(session_id)
        if session is None:
            raise HTTPException(status_code=404, detail="Session not found.")

        queue = engine.event_bus.subscribe(session_id)

        async def _event_generator() -> AsyncIterator[str]:
            try:
                yield f"event: connected\ndata: {json.dumps({'session_id': session_id})}\n\n"
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        payload = json.dumps(event["data"], ensure_ascii=False)
                        yield f"event: {event['type']}\ndata: {payload}\n\n"
                    except asyncio.TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                engine.event_bus.unsubscribe(session_id, queue)

        return StreamingResponse(
            _event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    @app.get("/api/audio/{audio_id}")
    async def api_get_audio(
        audio_id: str,
        request: Request,
        format: Literal["mp3", "ogg"] = Query(default="mp3"),
    ) -> FileResponse:
        if not _AUDIO_ID_RE.fullmatch(audio_id):
            raise HTTPException(status_code=400, detail="Invalid audio ID format.")
        engine: TourismEngine = request.app.state.engine
        file_path = engine.tts.resolve_audio_file(audio_id, fmt=format)
        if file_path is None:
            raise HTTPException(status_code=404, detail="Audio asset not found.")
        media_type = "audio/ogg" if format == "ogg" else "audio/mpeg"
        return FileResponse(
            file_path,
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    @app.post("/telegram/webhook")
    async def telegram_webhook(request: Request) -> dict[str, str]:
        ptb = getattr(request.app.state, "ptb_app", None)
        if ptb is None:
            raise HTTPException(status_code=503, detail="Telegram bot is not active.")
        if cfg.telegram_webhook_secret:
            token = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
            if token != cfg.telegram_webhook_secret:
                raise HTTPException(status_code=403, detail="Invalid webhook secret.")
        payload = await request.json()
        update = Update.de_json(payload, ptb.bot)
        if update is not None:
            await ptb.process_update(update)
        return {"status": "ok"}

    return app
