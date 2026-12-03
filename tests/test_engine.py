"""Tests for TourismEngine live geofencing, deduplication, and SSE event publishing."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from sightseeing.config import Settings
from sightseeing.database import Database
from sightseeing.models import AudioAsset, Coordinates, HistoricalPOI, PlaceContext
from sightseeing.services.engine import SessionEventBus, TourismEngine
from sightseeing.services.narrator import GeminiNarrator


def _make_poi(key: str, name: str, lat: float, lon: float, dist: float = 50.0) -> HistoricalPOI:
    return HistoricalPOI(
        poi_key=key,
        name=name,
        latitude=lat,
        longitude=lon,
        distance_m=dist,
        bearing_deg=90.0,
        cardinal_direction="E",
        walking_minutes=0.6,
        category="monument",
        summary=f"{name} historical summary.",
        source_url=f"https://es.wikipedia.org/wiki/{name.replace(' ', '_')}",
    )


class StubAggregator:
    def __init__(self, responses: list[list[HistoricalPOI]]) -> None:
        self._responses = responses
        self.calls = 0

    async def discover(self, coords: Coordinates, *, lang: str = "es", radius_m: int = 400):
        idx = min(self.calls, len(self._responses) - 1)
        self.calls += 1
        place = PlaceContext(display_name="Plaza de Mayo, Buenos Aires", city="Buenos Aires")
        return place, self._responses[idx]


class StubTTS:
    async def synthesize(self, text: str, *, lang: str = "es") -> AudioAsset:
        return AudioAsset(
            audio_id="a1b2c3d4e5f6a1b2c3d4e5f6",
            engine="stub-tts",
            ogg_path="/tmp/stub.ogg",
            mp3_path="/tmp/stub.mp3",
            duration_sec=4.0,
        )


@pytest.mark.asyncio
async def test_live_walking_geofencing_and_sse_events(
    tmp_settings: Settings,
    db: Database,
) -> None:
    poi_piramide = _make_poi("wp:es:1", "Pirámide de Mayo", -34.6083, -58.3721, 30.0)
    poi_cabildo = _make_poi("wp:es:2", "Cabildo de Buenos Aires", -34.6088, -58.3738, 60.0)

    aggregator = StubAggregator(
        [
            [poi_piramide],                 # Step 1: initial
            [poi_piramide],                 # Step 4: after cooldown, same POI -> silent
            [poi_piramide, poi_cabildo],    # Step 5: new POI arrives -> narrate only Cabildo!
        ]
    )
    bus = SessionEventBus()
    engine = TourismEngine(
        settings=tmp_settings,
        db=db,
        aggregator=aggregator,  # type: ignore[arg-type]
        narrator=GeminiNarrator(tmp_settings),
        tts=StubTTS(),          # type: ignore[arg-type]
        event_bus=bus,
    )

    session_id = await db.create_web_session(language="es", radius_m=400)
    sub_queue = bus.subscribe(session_id)

    # 1. Initial live location ping -> notifies immediately
    out1 = await engine.handle_session_location(
        session_id,
        Coordinates(latitude=-34.60830, longitude=-58.37210, accuracy_m=10.0),
        is_initial=True,
    )
    assert out1.should_notify is True
    assert out1.discovery is not None
    assert out1.discovery.narration.featured_pois == ["Pirámide de Mayo"]

    # Verify SSE emitted location_update + narration
    evt1 = sub_queue.get_nowait()
    evt2 = sub_queue.get_nowait()
    assert evt1["type"] == "location_update"
    assert evt2["type"] == "narration"

    # 2. Low-accuracy indoor jump -> skipped silently
    out2 = await engine.handle_session_location(
        session_id,
        Coordinates(latitude=-34.60950, longitude=-58.37210, accuracy_m=150.0),
        is_initial=False,
    )
    assert out2.should_notify is False
    assert out2.skip_reason == "low_accuracy"

    # 3. Micro jitter (< 40m) -> skipped silently
    out3 = await engine.handle_session_location(
        session_id,
        Coordinates(latitude=-34.60835, longitude=-58.37210, accuracy_m=10.0),
        is_initial=False,
    )
    assert out3.should_notify is False
    assert out3.skip_reason == "insufficient_movement"

    # 4. Walk 80m during cooldown -> skipped by cooldown
    out4 = await engine.handle_session_location(
        session_id,
        Coordinates(latitude=-34.60830, longitude=-58.37300, accuracy_m=10.0),
        is_initial=False,
    )
    assert out4.should_notify is False
    assert out4.skip_reason == "cooldown"

    # Expire cooldown manually in SQLite, then walk another 80m where no new POIs exist
    past = (datetime.now(timezone.utc) - timedelta(seconds=120)).isoformat()
    await db.conn.execute(
        "UPDATE sessions SET last_narration_at = ? WHERE session_id = ?", (past, session_id)
    )
    await db.conn.commit()

    out5 = await engine.handle_session_location(
        session_id,
        Coordinates(latitude=-34.60830, longitude=-58.37380, accuracy_m=10.0),
        is_initial=False,
    )
    assert out5.should_notify is False
    assert out5.skip_reason == "no_new_pois"

    # 5. Walk another 70m -> discovers Cabildo; Pirámide should NOT be re-narrated!
    out6 = await engine.handle_session_location(
        session_id,
        Coordinates(latitude=-34.60880, longitude=-58.37380, accuracy_m=10.0),
        is_initial=False,
    )
    assert out6.should_notify is True
    assert out6.discovery is not None
    assert out6.discovery.narration.featured_pois == ["Cabildo de Buenos Aires"]
