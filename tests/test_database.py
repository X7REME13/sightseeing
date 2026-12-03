"""Tests for the async SQLite WAL persistence repository."""

from __future__ import annotations

import pytest

from sightseeing.database import Database
from sightseeing.models import Coordinates, HistoricalPOI, PlaceContext


@pytest.mark.asyncio
async def test_preferences_and_session_lifecycle(db: Database) -> None:
    async with db.conn.execute("PRAGMA journal_mode;") as cursor:
        mode = (await cursor.fetchone())[0]
    assert str(mode).lower() == "wal"

    prefs = await db.get_or_create_preferences(1001)
    assert prefs.language == "es"
    assert prefs.radius_m == 400
    assert prefs.audio_enabled is True

    session = await db.create_or_get_telegram_session(1001, telegram_message_id=55)
    assert session["source"] == "telegram"
    assert session["telegram_message_id"] == 55

    updated = await db.update_preferences(1001, language="en", radius_m=750, audio_enabled=False)
    assert updated.language == "en"
    assert updated.radius_m == 750
    assert updated.audio_enabled is False

    refreshed_session = await db.get_session(session["session_id"])
    assert refreshed_session is not None
    assert refreshed_session["language"] == "en"
    assert refreshed_session["radius_m"] == 750

    # Creating a forced new live session deactivates the previous one.
    session2 = await db.create_or_get_telegram_session(1001, telegram_message_id=77, force_new=True)
    assert session2["session_id"] != session["session_id"]
    old_row = await db.get_session(session["session_id"])
    assert old_row is not None and old_row["is_active"] == 0


@pytest.mark.asyncio
async def test_breadcrumbs_pois_and_reset(db: Database) -> None:
    session_id = await db.create_web_session(language="es", radius_m=500)
    place = PlaceContext(display_name="Plaza de Mayo, Buenos Aires", city="Buenos Aires")
    coords1 = Coordinates(latitude=-34.6083, longitude=-58.3721, accuracy_m=8.0, heading=90.0)
    coords2 = Coordinates(latitude=-34.6081, longitude=-58.3705, accuracy_m=10.0, heading=90.0)

    await db.update_session_location(session_id, coords1, place=place)
    await db.add_track_point(session_id, coords1)
    await db.add_track_point(session_id, coords2)
    await db.update_session_location(session_id, coords2)

    poi = HistoricalPOI(
        poi_key="wp:es:1234",
        name="Casa Rosada",
        latitude=-34.6081,
        longitude=-58.3703,
        distance_m=20.0,
        bearing_deg=90.0,
        cardinal_direction="E",
        walking_minutes=0.2,
        category="palace",
        summary="Seat of the executive branch of Argentina.",
        start_date="1898",
    )
    await db.record_seen_pois(session_id, [poi], narrated_summary="Casa Rosada story", audio_id="abcd" * 6)
    # Re-inserting same poi_key should be idempotent.
    await db.record_seen_pois(session_id, [poi], narrated_summary=None, audio_id=None)

    seen_keys = await db.get_seen_poi_keys(session_id)
    assert seen_keys == {"wp:es:1234"}

    snapshot = await db.get_session_snapshot(session_id)
    assert snapshot is not None
    assert len(snapshot.track_points) == 2
    assert len(snapshot.seen_pois) == 1
    assert snapshot.seen_pois[0].narrated_summary == "Casa Rosada story"
    assert snapshot.place is not None and snapshot.place.city == "Buenos Aires"

    cleared = await db.reset_session_pois(session_id)
    assert cleared == 1
    assert await db.get_seen_poi_keys(session_id) == set()

    await db.save_last_narration(session_id, "Casa Rosada", "Frente a vos está la Casa Rosada.")
    row = await db.get_session(session_id)
    assert row is not None
    assert row["last_headline"] == "Casa Rosada"
    assert "Casa Rosada" in row["last_audio_script"]
