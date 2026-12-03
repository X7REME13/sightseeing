"""Core tourism orchestration engine, live geofencing state machine, and SSE event bus."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from sightseeing.config import Settings
from sightseeing.database import Database
from sightseeing.geo import (
    bearing_to_cardinal,
    estimate_walking_minutes,
    haversine_distance_m,
    initial_bearing_deg,
    relative_direction,
    should_skip_live_update,
)
from sightseeing.models import (
    AudioAsset,
    Coordinates,
    DiscoveryResponse,
    HistoricalPOI,
    LiveUpdateOutcome,
    NarrationResult,
    PlaceContext,
)
from sightseeing.services.aggregator import GeoAggregator
from sightseeing.services.narrator import GeminiNarrator
from sightseeing.services.tts import GoogleTTSService


class SessionEventBus:
    """In-memory pub/sub broadcasting live session updates to connected SSE clients."""

    def __init__(self) -> None:
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)

    def subscribe(self, session_id: str) -> asyncio.Queue[dict[str, Any]]:
        """Register a subscriber queue for `session_id`."""
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=64)
        self._subscribers[session_id].add(queue)
        return queue

    def unsubscribe(self, session_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Remove a subscriber queue cleanly when an SSE stream disconnects."""
        queues = self._subscribers.get(session_id)
        if not queues:
            return
        queues.discard(queue)
        if not queues:
            self._subscribers.pop(session_id, None)

    def publish(self, session_id: str, event_type: str, payload: dict[str, Any]) -> None:
        """Publish an event to every active SSE subscriber of `session_id`."""
        queues = self._subscribers.get(session_id)
        if not queues:
            return
        event = {"type": event_type, "data": payload}
        for queue in list(queues):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                pass


class TourismEngine:
    """Coordinates geo discovery, Gemini narration, Google TTS, SQLite, and live SSE sync."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        aggregator: GeoAggregator,
        narrator: GeminiNarrator,
        tts: GoogleTTSService,
        event_bus: SessionEventBus | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.aggregator = aggregator
        self.narrator = narrator
        self.tts = tts
        self.event_bus = event_bus or SessionEventBus()

    @staticmethod
    def build_audio_url(audio: AudioAsset | None) -> str | None:
        """Return API endpoint path for a generated `AudioAsset`."""
        if audio is None:
            return None
        return f"/api/audio/{audio.audio_id}"

    async def discover(
        self,
        coords: Coordinates,
        *,
        lang: str = "es",
        radius_m: int = 150,
        generate_audio: bool = True,
        session_id: str | None = None,
    ) -> DiscoveryResponse:
        """Run one-shot discovery at `coords`, generate narration & audio, and optionally persist."""
        normalized_lang = "en" if lang.lower().startswith("en") else "es"
        place, pois = await self.aggregator.discover(
            coords, lang=normalized_lang, radius_m=radius_m
        )
        narration = await self.narrator.narrate(place, pois, lang=normalized_lang)

        audio: AudioAsset | None = None
        if generate_audio and narration.audio_script:
            audio = await self.tts.synthesize(narration.audio_script, lang=normalized_lang)

        if session_id:
            await self.db.update_session_location(session_id, coords, place=place)
            track_point = await self.db.add_track_point(session_id, coords)
            featured_keys = {
                poi.poi_key for poi in pois if poi.name in set(narration.featured_pois)
            }
            if not featured_keys and pois:
                featured_keys = {pois[0].poi_key}
            await self.db.record_seen_pois(
                session_id,
                pois,
                narrated_summary=narration.chat_summary,
                audio_id=audio.audio_id if audio else None,
                mark_featured_keys=featured_keys,
            )
            await self.db.mark_session_queried(
                session_id,
                coords.latitude,
                coords.longitude,
                narrated=True,
                place=place,
            )
            await self.db.save_last_narration(
                session_id,
                narration.headline,
                narration.audio_script,
            )
            self.event_bus.publish(
                session_id,
                "location_update",
                {
                    "coordinates": coords.model_dump(mode="json"),
                    "place": place.model_dump(mode="json") if place else None,
                    "track_point": track_point.model_dump(mode="json"),
                },
            )
            self.event_bus.publish(
                session_id,
                "narration",
                {
                    "narration": narration.model_dump(mode="json"),
                    "pois": [p.model_dump(mode="json") for p in pois],
                    "audio_url": self.build_audio_url(audio),
                },
            )

        return DiscoveryResponse(
            session_id=session_id,
            coordinates=coords,
            place=place,
            pois=pois,
            narration=narration,
            audio=audio,
            audio_url=self.build_audio_url(audio),
        )

    async def explore_place(
        self,
        query: str,
        *,
        lang: str = "es",
        radius_m: int = 150,
        generate_audio: bool = True,
        session_id: str | None = None,
    ) -> DiscoveryResponse | None:
        """Forward-geocode a city/landmark name and run historical discovery there."""
        resolved = await self.aggregator.nominatim.forward_geocode(query, lang=lang)
        if resolved is None:
            return None
        coords, _ = resolved
        return await self.discover(
            coords,
            lang=lang,
            radius_m=radius_m,
            generate_audio=generate_audio,
            session_id=session_id,
        )

    async def handle_session_location(
        self,
        session_id: str,
        coords: Coordinates,
        *,
        is_initial: bool = False,
        lang: str | None = None,
        radius_m: int | None = None,
        audio_enabled: bool = True,
        min_move_m: float | None = None,
        cooldown_sec: int | None = None,
    ) -> LiveUpdateOutcome:
        """Process a live GPS coordinate through accuracy, distance, cooldown, and deduplication."""
        session = await self.db.get_session(session_id)
        if session is None:
            raise ValueError(f"Unknown session_id: {session_id}")

        effective_lang = lang or session["language"] or self.settings.default_language
        effective_radius = radius_m or session["radius_m"] or self.settings.default_radius_m
        effective_min_move = (
            min_move_m if min_move_m is not None else self.settings.min_move_distance_m
        )
        effective_cooldown = (
            cooldown_sec if cooldown_sec is not None else self.settings.narration_cooldown_sec
        )

        # Drop noisy GPS jumps during continuous background updates.
        if (
            not is_initial
            and coords.accuracy_m is not None
            and coords.accuracy_m > self.settings.max_gps_accuracy_m
        ):
            return LiveUpdateOutcome(
                session_id=session_id,
                should_notify=False,
                skip_reason="low_accuracy",
            )

        await self.db.update_session_location(session_id, coords)
        track_point = await self.db.add_track_point(session_id, coords)
        self.event_bus.publish(
            session_id,
            "location_update",
            {
                "coordinates": coords.model_dump(mode="json"),
                "track_point": track_point.model_dump(mode="json"),
            },
        )

        distance_moved: float | None = None
        if not is_initial:
            should_skip, reason, dist = should_skip_live_update(
                session["last_query_lat"],
                session["last_query_lon"],
                coords.latitude,
                coords.longitude,
                coords.accuracy_m,
                effective_min_move,
                self.settings.max_gps_accuracy_m,
            )
            distance_moved = None if dist == float("inf") else round(dist, 1)
            if should_skip:
                return LiveUpdateOutcome(
                    session_id=session_id,
                    should_notify=False,
                    skip_reason=reason,
                    distance_moved_m=distance_moved,
                )

            last_narration_raw = session.get("last_narration_at")
            if last_narration_raw and effective_cooldown > 0:
                last_dt = datetime.fromisoformat(last_narration_raw)
                if last_dt.tzinfo is None:
                    last_dt = last_dt.replace(tzinfo=timezone.utc)
                elapsed = (datetime.now(timezone.utc) - last_dt).total_seconds()
                if elapsed < effective_cooldown:
                    return LiveUpdateOutcome(
                        session_id=session_id,
                        should_notify=False,
                        skip_reason="cooldown",
                        distance_moved_m=distance_moved,
                    )

        place, pois = await self.aggregator.discover(
            coords, lang=effective_lang, radius_m=effective_radius
        )
        seen_keys = await self.db.get_seen_poi_keys(session_id)
        unseen_pois = [poi for poi in pois if poi.poi_key not in seen_keys]

        await self.db.mark_session_queried(
            session_id,
            coords.latitude,
            coords.longitude,
            narrated=False,
            place=place,
        )

        if not unseen_pois and not is_initial:
            return LiveUpdateOutcome(
                session_id=session_id,
                should_notify=False,
                skip_reason="no_new_pois",
                distance_moved_m=distance_moved,
            )

        target_pois = unseen_pois if unseen_pois else pois
        narration = await self.narrator.narrate(place, target_pois, lang=effective_lang)

        audio: AudioAsset | None = None
        if audio_enabled and narration.audio_script and (unseen_pois or is_initial):
            audio = await self.tts.synthesize(narration.audio_script, lang=effective_lang)

        featured_keys = {
            poi.poi_key for poi in target_pois if poi.name in set(narration.featured_pois)
        }
        if not featured_keys and target_pois:
            featured_keys = {target_pois[0].poi_key}

        await self.db.record_seen_pois(
            session_id,
            unseen_pois,
            narrated_summary=narration.chat_summary,
            audio_id=audio.audio_id if audio else None,
            mark_featured_keys=featured_keys,
        )
        await self.db.mark_session_queried(
            session_id,
            coords.latitude,
            coords.longitude,
            narrated=True,
            place=place,
        )
        await self.db.save_last_narration(
            session_id,
            narration.headline,
            narration.audio_script,
        )

        response = DiscoveryResponse(
            session_id=session_id,
            coordinates=coords,
            place=place,
            pois=pois,
            narration=narration,
            audio=audio,
            audio_url=self.build_audio_url(audio),
        )
        self.event_bus.publish(
            session_id,
            "narration",
            {
                "narration": narration.model_dump(mode="json"),
                "pois": [p.model_dump(mode="json") for p in pois],
                "place": place.model_dump(mode="json") if place else None,
                "audio_url": response.audio_url,
            },
        )

        return LiveUpdateOutcome(
            session_id=session_id,
            should_notify=True,
            distance_moved_m=distance_moved,
            discovery=response,
        )

    async def handle_telegram_location(
        self,
        chat_id: int,
        telegram_message_id: int,
        coords: Coordinates,
        *,
        is_live_session: bool,
        is_initial: bool,
        generate_audio: bool | None = None,
    ) -> LiveUpdateOutcome:
        """Entry point for Telegram `message.location` and `edited_message.location`."""
        prefs = await self.db.get_or_create_preferences(
            chat_id,
            min_move_m=self.settings.min_move_distance_m,
            cooldown_sec=self.settings.narration_cooldown_sec,
        )
        session = await self.db.create_or_get_telegram_session(
            chat_id,
            telegram_message_id=telegram_message_id,
            force_new=(is_initial and is_live_session),
        )
        audio_flag = prefs.audio_enabled if generate_audio is None else generate_audio
        return await self.handle_session_location(
            session["session_id"],
            coords,
            is_initial=is_initial,
            lang=prefs.language,
            radius_m=prefs.radius_m,
            audio_enabled=audio_flag,
            min_move_m=prefs.min_move_m,
            cooldown_sec=prefs.cooldown_sec,
        )

    async def synthesize_discovery_audio(
        self,
        discovery: DiscoveryResponse,
        *,
        lang: str = "es",
    ) -> AudioAsset | None:
        """Synthesize TTS audio for an already-prepared discovery and broadcast SSE `audio_ready`."""
        script = discovery.narration.audio_script
        if not script:
            return None

        audio = await self.tts.synthesize(script, lang=lang)
        if audio is None:
            return None

        discovery.audio = audio
        discovery.audio_url = self.build_audio_url(audio)

        if discovery.session_id:
            featured_keys = {
                poi.poi_key
                for poi in discovery.pois
                if poi.name in set(discovery.narration.featured_pois)
            }
            if not featured_keys and discovery.pois:
                featured_keys = {discovery.pois[0].poi_key}
            if discovery.pois:
                await self.db.record_seen_pois(
                    discovery.session_id,
                    discovery.pois,
                    narrated_summary=discovery.narration.chat_summary,
                    audio_id=audio.audio_id,
                    mark_featured_keys=featured_keys,
                )
            self.event_bus.publish(
                discovery.session_id,
                "audio_ready",
                {
                    "audio_url": discovery.audio_url,
                    "headline": discovery.narration.headline,
                },
            )
        return audio

    async def synthesize_session_latest_audio(
        self,
        session_id: str,
        *,
        lang: str | None = None,
    ) -> tuple[str, AudioAsset] | None:
        """Generate on-demand TTS audio for the latest stored narration in `session_id`."""
        session = await self.db.get_session(session_id)
        if session is None:
            return None
        script = session.get("last_audio_script")
        if not script:
            return None
        headline = session.get("last_headline") or "Sightseeing"
        effective_lang = lang or session.get("language") or self.settings.default_language
        audio = await self.tts.synthesize(script, lang=effective_lang)
        if audio is None:
            return None

        self.event_bus.publish(
            session_id,
            "audio_ready",
            {
                "audio_url": self.build_audio_url(audio),
                "headline": headline,
            },
        )
        return headline, audio

    async def narrate_poi_from_session(
        self,
        session_id: str,
        poi_key: str,
        *,
        lang: str | None = None,
        generate_audio: bool = True,
    ) -> tuple[HistoricalPOI, NarrationResult, AudioAsset | None] | None:
        """Generate a focused single-landmark story and voice note for a saved POI."""
        session = await self.db.get_session(session_id)
        record = await self.db.get_seen_poi(session_id, poi_key)
        if session is None or record is None:
            return None

        effective_lang = lang or session["language"] or self.settings.default_language
        ref_lat = session["last_lat"] if session["last_lat"] is not None else record.latitude
        ref_lon = session["last_lon"] if session["last_lon"] is not None else record.longitude
        dist = haversine_distance_m(ref_lat, ref_lon, record.latitude, record.longitude)
        bearing = initial_bearing_deg(ref_lat, ref_lon, record.latitude, record.longitude)

        poi = HistoricalPOI(
            poi_key=record.poi_key,
            name=record.name,
            latitude=record.latitude,
            longitude=record.longitude,
            distance_m=round(dist, 1),
            bearing_deg=round(bearing, 1),
            cardinal_direction=bearing_to_cardinal(bearing, lang=effective_lang),
            relative_direction=relative_direction(
                session["last_heading"], bearing, lang=effective_lang
            ),
            walking_minutes=estimate_walking_minutes(dist),
            category=record.category,
            summary=record.summary,
            source_url=record.source_url,
            image_url=record.image_url,
            start_date=record.start_date,
            architect=record.architect,
            heritage=record.heritage,
            score=100.0,
        )

        snapshot = await self.db.get_session_snapshot(session_id)
        place: PlaceContext | None = snapshot.place if snapshot else None
        if hasattr(self.aggregator, "enrich_pois"):
            await self.aggregator.enrich_pois([poi], lang=effective_lang, max_items=1)
        narration = await self.narrator.narrate(
            place, [poi], lang=effective_lang, focus_single=True
        )
        audio: AudioAsset | None = None
        if generate_audio and narration.audio_script:
            audio = await self.tts.synthesize(narration.audio_script, lang=effective_lang)

        await self.db.record_seen_pois(
            session_id,
            [poi],
            narrated_summary=narration.chat_summary,
            audio_id=audio.audio_id if audio else None,
            mark_featured_keys={poi.poi_key},
        )
        await self.db.save_last_narration(
            session_id,
            narration.headline,
            narration.audio_script,
        )
        self.event_bus.publish(
            session_id,
            "narration",
            {
                "narration": narration.model_dump(mode="json"),
                "pois": [poi.model_dump(mode="json")],
                "audio_url": self.build_audio_url(audio),
            },
        )
        return poi, narration, audio
