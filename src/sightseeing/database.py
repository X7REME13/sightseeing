"""Async SQLite persistence layer with WAL mode for sessions, breadcrumbs, and POIs."""

from __future__ import annotations

import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import aiosqlite

from sightseeing.models import (
    Coordinates,
    HistoricalPOI,
    PlaceContext,
    SeenPOIRecord,
    SessionSnapshot,
    TrackPoint,
    UserPreferences,
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_dt(value: str | None) -> datetime:
    if not value:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


class Database:
    """Async SQLite repository storing preferences, walking sessions, breadcrumbs, and POIs."""

    def __init__(
        self,
        db_path: Path,
        default_language: str = "es",
        default_radius_m: int = 150,
        default_audio_mode: Literal["walking", "always", "off"] = "walking",
    ) -> None:
        self.db_path = db_path
        self.default_language: Literal["es", "en"] = (
            "en" if default_language.lower().startswith("en") else "es"
        )
        self.default_radius_m = default_radius_m
        self.default_audio_mode: Literal["walking", "always", "off"] = default_audio_mode
        self._conn: aiosqlite.Connection | None = None

    @property
    def conn(self) -> aiosqlite.Connection:
        """Return active SQLite connection or raise if uninitialized."""
        if self._conn is None:
            raise RuntimeError("Database is not initialized. Call await db.init() first.")
        return self._conn

    async def init(self) -> None:
        """Open connection, enable WAL concurrency, and create schema tables/indexes."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self.db_path)
        self._conn.row_factory = aiosqlite.Row

        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.execute("PRAGMA busy_timeout=5000;")

        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS user_preferences (
                chat_id INTEGER PRIMARY KEY,
                language TEXT NOT NULL DEFAULT 'es',
                radius_m INTEGER NOT NULL DEFAULT 150,
                audio_enabled INTEGER NOT NULL DEFAULT 1,
                audio_mode TEXT NOT NULL DEFAULT 'walking',
                min_move_m REAL NOT NULL DEFAULT 25.0,
                cooldown_sec INTEGER NOT NULL DEFAULT 20,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                chat_id INTEGER,
                telegram_message_id INTEGER,
                language TEXT NOT NULL DEFAULT 'es',
                radius_m INTEGER NOT NULL DEFAULT 150,
                is_active INTEGER NOT NULL DEFAULT 1,
                last_lat REAL,
                last_lon REAL,
                last_accuracy_m REAL,
                last_heading REAL,
                last_query_lat REAL,
                last_query_lon REAL,
                last_narration_at TEXT,
                last_headline TEXT,
                last_audio_script TEXT,
                place_json TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_sessions_chat_active
                ON sessions (chat_id, is_active);

            CREATE TABLE IF NOT EXISTS track_points (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                accuracy_m REAL,
                heading REAL,
                recorded_at TEXT NOT NULL,
                FOREIGN KEY (session_id) REFERENCES sessions (session_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_track_points_session_time
                ON track_points (session_id, recorded_at, id);

            CREATE TABLE IF NOT EXISTS seen_pois (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                session_id TEXT NOT NULL,
                poi_key TEXT NOT NULL,
                name TEXT NOT NULL,
                latitude REAL NOT NULL,
                longitude REAL NOT NULL,
                category TEXT NOT NULL DEFAULT 'landmark',
                summary TEXT NOT NULL DEFAULT '',
                source_url TEXT,
                image_url TEXT,
                start_date TEXT,
                architect TEXT,
                heritage TEXT,
                narrated_summary TEXT,
                audio_id TEXT,
                discovered_at TEXT NOT NULL,
                UNIQUE (session_id, poi_key),
                FOREIGN KEY (session_id) REFERENCES sessions (session_id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_seen_pois_session_time
                ON seen_pois (session_id, discovered_at DESC, id DESC);
            """
        )
        await self._ensure_column("user_preferences", "audio_mode", "TEXT NOT NULL DEFAULT 'walking'")
        await self._ensure_column("sessions", "last_headline", "TEXT")
        await self._ensure_column("sessions", "last_audio_script", "TEXT")
        await self._conn.commit()

    async def _ensure_column(self, table: str, column: str, definition: str) -> None:
        async with self.conn.execute(f"PRAGMA table_info({table})") as cursor:
            cols = {row["name"] for row in await cursor.fetchall()}
        if column not in cols:
            await self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")

    async def close(self) -> None:
        """Close the underlying SQLite connection gracefully."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    async def get_or_create_preferences(
        self,
        chat_id: int,
        *,
        min_move_m: float = 25.0,
        cooldown_sec: int = 20,
    ) -> UserPreferences:
        """Fetch preferences for `chat_id` or insert defaults if absent."""
        async with self.conn.execute(
            "SELECT * FROM user_preferences WHERE chat_id = ?",
            (chat_id,),
        ) as cursor:
            row = await cursor.fetchone()

        if row is None:
            now = _utc_now_iso()
            audio_enabled = self.default_audio_mode != "off"
            await self.conn.execute(
                """
                INSERT INTO user_preferences (
                    chat_id, language, radius_m, audio_enabled, audio_mode, min_move_m, cooldown_sec, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_id,
                    self.default_language,
                    self.default_radius_m,
                    int(audio_enabled),
                    self.default_audio_mode,
                    min_move_m,
                    cooldown_sec,
                    now,
                ),
            )
            await self.conn.commit()
            return UserPreferences(
                chat_id=chat_id,
                language=self.default_language,
                radius_m=self.default_radius_m,
                audio_enabled=audio_enabled,
                audio_mode=self.default_audio_mode,
                min_move_m=min_move_m,
                cooldown_sec=cooldown_sec,
            )

        raw_mode = row["audio_mode"] if "audio_mode" in row.keys() else None
        if raw_mode not in ("walking", "always", "off"):
            mode: Literal["walking", "always", "off"] = "walking" if row["audio_enabled"] else "off"
        else:
            mode = raw_mode

        return UserPreferences(
            chat_id=row["chat_id"],
            language="en" if row["language"] == "en" else "es",
            radius_m=row["radius_m"],
            audio_enabled=(mode != "off"),
            audio_mode=mode,
            min_move_m=row["min_move_m"],
            cooldown_sec=row["cooldown_sec"],
        )

    async def update_preferences(
        self,
        chat_id: int,
        *,
        language: Literal["es", "en"] | None = None,
        radius_m: int | None = None,
        audio_enabled: bool | None = None,
        audio_mode: Literal["walking", "always", "off"] | None = None,
        min_move_m: float | None = None,
        cooldown_sec: int | None = None,
    ) -> UserPreferences:
        """Update one or more user preference fields and mirror language/radius to active sessions."""
        current = await self.get_or_create_preferences(chat_id)
        if audio_mode is not None:
            resolved_mode: Literal["walking", "always", "off"] = audio_mode
            resolved_enabled = audio_mode != "off"
        elif audio_enabled is not None:
            resolved_enabled = audio_enabled
            resolved_mode = (
                "walking"
                if audio_enabled and current.audio_mode == "off"
                else (current.audio_mode if audio_enabled else "off")
            )
        else:
            resolved_mode = current.audio_mode
            resolved_enabled = current.audio_enabled

        updated = UserPreferences(
            chat_id=chat_id,
            language=language if language is not None else current.language,
            radius_m=radius_m if radius_m is not None else current.radius_m,
            audio_enabled=resolved_enabled,
            audio_mode=resolved_mode,
            min_move_m=min_move_m if min_move_m is not None else current.min_move_m,
            cooldown_sec=cooldown_sec if cooldown_sec is not None else current.cooldown_sec,
        )
        now = _utc_now_iso()
        await self.conn.execute(
            """
            UPDATE user_preferences
            SET language = ?, radius_m = ?, audio_enabled = ?, audio_mode = ?,
                min_move_m = ?, cooldown_sec = ?, updated_at = ?
            WHERE chat_id = ?
            """,
            (
                updated.language,
                updated.radius_m,
                int(updated.audio_enabled),
                updated.audio_mode,
                updated.min_move_m,
                updated.cooldown_sec,
                now,
                chat_id,
            ),
        )
        await self.conn.execute(
            """
            UPDATE sessions
            SET language = ?, radius_m = ?, updated_at = ?
            WHERE chat_id = ? AND is_active = 1
            """,
            (updated.language, updated.radius_m, now, chat_id),
        )
        await self.conn.commit()
        return updated

    async def create_web_session(
        self,
        *,
        language: Literal["es", "en"] | None = None,
        radius_m: int | None = None,
    ) -> str:
        """Create a new browser-originated walking session and return its ID."""
        session_id = secrets.token_urlsafe(12)
        now = _utc_now_iso()
        lang = language or self.default_language
        rad = radius_m or self.default_radius_m
        await self.conn.execute(
            """
            INSERT INTO sessions (
                session_id, source, chat_id, telegram_message_id, language, radius_m,
                is_active, created_at, updated_at
            ) VALUES (?, 'web', NULL, NULL, ?, ?, 1, ?, ?)
            """,
            (session_id, lang, rad, now, now),
        )
        await self.conn.commit()
        return session_id

    async def create_or_get_telegram_session(
        self,
        chat_id: int,
        telegram_message_id: int | None = None,
        *,
        force_new: bool = False,
    ) -> dict:
        """Return an active Telegram session for `chat_id` or create a fresh one."""
        prefs = await self.get_or_create_preferences(chat_id)
        if not force_new:
            row = await self.get_active_session_for_chat(chat_id)
            if row is not None:
                if telegram_message_id is not None and row["telegram_message_id"] != telegram_message_id:
                    await self.conn.execute(
                        "UPDATE sessions SET telegram_message_id = ?, updated_at = ? WHERE session_id = ?",
                        (telegram_message_id, _utc_now_iso(), row["session_id"]),
                    )
                    await self.conn.commit()
                    row = await self.get_session(row["session_id"])
                return row  # type: ignore[return-value]

        now = _utc_now_iso()
        await self.conn.execute(
            "UPDATE sessions SET is_active = 0, updated_at = ? WHERE chat_id = ? AND is_active = 1",
            (now, chat_id),
        )
        session_id = secrets.token_urlsafe(12)
        await self.conn.execute(
            """
            INSERT INTO sessions (
                session_id, source, chat_id, telegram_message_id, language, radius_m,
                is_active, created_at, updated_at
            ) VALUES (?, 'telegram', ?, ?, ?, ?, 1, ?, ?)
            """,
            (session_id, chat_id, telegram_message_id, prefs.language, prefs.radius_m, now, now),
        )
        await self.conn.commit()
        return (await self.get_session(session_id))  # type: ignore[return-value]

    async def get_session(self, session_id: str) -> dict | None:
        """Fetch raw session metadata row as a dictionary."""
        async with self.conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?",
            (session_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def get_active_session_for_chat(self, chat_id: int) -> dict | None:
        """Fetch the latest active session for a Telegram `chat_id`."""
        async with self.conn.execute(
            """
            SELECT * FROM sessions
            WHERE chat_id = ? AND is_active = 1
            ORDER BY updated_at DESC
            LIMIT 1
            """,
            (chat_id,),
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def update_session_location(
        self,
        session_id: str,
        coords: Coordinates,
        *,
        place: PlaceContext | None = None,
    ) -> None:
        """Update latest known coordinates and optional reverse-geocoded place context."""
        now = _utc_now_iso()
        if place is not None:
            await self.conn.execute(
                """
                UPDATE sessions
                SET last_lat = ?, last_lon = ?, last_accuracy_m = ?, last_heading = ?,
                    place_json = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    coords.latitude,
                    coords.longitude,
                    coords.accuracy_m,
                    coords.heading,
                    place.model_dump_json(),
                    now,
                    session_id,
                ),
            )
        else:
            await self.conn.execute(
                """
                UPDATE sessions
                SET last_lat = ?, last_lon = ?, last_accuracy_m = ?, last_heading = ?, updated_at = ?
                WHERE session_id = ?
                """,
                (
                    coords.latitude,
                    coords.longitude,
                    coords.accuracy_m,
                    coords.heading,
                    now,
                    session_id,
                ),
            )
        await self.conn.commit()

    async def mark_session_queried(
        self,
        session_id: str,
        lat: float,
        lon: float,
        *,
        narrated: bool = False,
        place: PlaceContext | None = None,
    ) -> None:
        """Record the reference coordinates used for the last geo query and optional narration."""
        now = _utc_now_iso()
        if narrated:
            await self.conn.execute(
                """
                UPDATE sessions
                SET last_query_lat = ?, last_query_lon = ?, last_narration_at = ?,
                    place_json = COALESCE(?, place_json), updated_at = ?
                WHERE session_id = ?
                """,
                (lat, lon, now, place.model_dump_json() if place else None, now, session_id),
            )
        else:
            await self.conn.execute(
                """
                UPDATE sessions
                SET last_query_lat = ?, last_query_lon = ?,
                    place_json = COALESCE(?, place_json), updated_at = ?
                WHERE session_id = ?
                """,
                (lat, lon, place.model_dump_json() if place else None, now, session_id),
            )
        await self.conn.commit()

    async def save_last_narration(
        self,
        session_id: str,
        headline: str,
        audio_script: str,
    ) -> None:
        """Persist the latest narration script on a session for on-demand audio playback."""
        await self.conn.execute(
            """
            UPDATE sessions
            SET last_headline = ?, last_audio_script = ?, updated_at = ?
            WHERE session_id = ?
            """,
            (headline, audio_script, _utc_now_iso(), session_id),
        )
        await self.conn.commit()

    async def deactivate_session(self, session_id: str) -> None:
        """Mark a walking session inactive."""
        await self.conn.execute(
            "UPDATE sessions SET is_active = 0, updated_at = ? WHERE session_id = ?",
            (_utc_now_iso(), session_id),
        )
        await self.conn.commit()

    async def add_track_point(self, session_id: str, coords: Coordinates) -> TrackPoint:
        """Append a GPS breadcrumb point to the session trail."""
        now = _utc_now_iso()
        await self.conn.execute(
            """
            INSERT INTO track_points (session_id, latitude, longitude, accuracy_m, heading, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (session_id, coords.latitude, coords.longitude, coords.accuracy_m, coords.heading, now),
        )
        await self.conn.commit()
        return TrackPoint(
            latitude=coords.latitude,
            longitude=coords.longitude,
            accuracy_m=coords.accuracy_m,
            heading=coords.heading,
            recorded_at=_parse_dt(now),
        )

    async def get_track_points(self, session_id: str, limit: int = 500) -> list[TrackPoint]:
        """Return ordered breadcrumb points for a session."""
        async with self.conn.execute(
            """
            SELECT latitude, longitude, accuracy_m, heading, recorded_at
            FROM track_points
            WHERE session_id = ?
            ORDER BY id ASC
            LIMIT ?
            """,
            (session_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()

        return [
            TrackPoint(
                latitude=row["latitude"],
                longitude=row["longitude"],
                accuracy_m=row["accuracy_m"],
                heading=row["heading"],
                recorded_at=_parse_dt(row["recorded_at"]),
            )
            for row in rows
        ]

    async def get_seen_poi_keys(self, session_id: str) -> set[str]:
        """Return the set of POI keys already discovered in `session_id`."""
        async with self.conn.execute(
            "SELECT poi_key FROM seen_pois WHERE session_id = ?",
            (session_id,),
        ) as cursor:
            rows = await cursor.fetchall()
        return {row["poi_key"] for row in rows}

    async def record_seen_pois(
        self,
        session_id: str,
        pois: list[HistoricalPOI],
        *,
        narrated_summary: str | None = None,
        audio_id: str | None = None,
        mark_featured_keys: set[str] | None = None,
    ) -> None:
        """Persist discovered POIs idempotently (unique per `(session_id, poi_key)`)."""
        if not pois:
            return
        now = _utc_now_iso()
        for poi in pois:
            is_featured = mark_featured_keys is None or poi.poi_key in mark_featured_keys
            summary_to_save = narrated_summary if is_featured else None
            audio_to_save = audio_id if is_featured else None
            await self.conn.execute(
                """
                INSERT INTO seen_pois (
                    session_id, poi_key, name, latitude, longitude, category, summary,
                    source_url, image_url, start_date, architect, heritage,
                    narrated_summary, audio_id, discovered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_id, poi_key) DO UPDATE SET
                    narrated_summary = COALESCE(excluded.narrated_summary, seen_pois.narrated_summary),
                    audio_id = COALESCE(excluded.audio_id, seen_pois.audio_id)
                """,
                (
                    session_id,
                    poi.poi_key,
                    poi.name,
                    poi.latitude,
                    poi.longitude,
                    poi.category,
                    poi.summary,
                    poi.source_url,
                    poi.image_url,
                    poi.start_date,
                    poi.architect,
                    poi.heritage,
                    summary_to_save,
                    audio_to_save,
                    now,
                ),
            )
        await self.conn.commit()

    async def get_session_pois(self, session_id: str) -> list[SeenPOIRecord]:
        """Return all discovered POIs for a session, newest first."""
        async with self.conn.execute(
            """
            SELECT * FROM seen_pois
            WHERE session_id = ?
            ORDER BY id DESC
            """,
            (session_id,),
        ) as cursor:
            rows = await cursor.fetchall()

        return [
            SeenPOIRecord(
                poi_key=row["poi_key"],
                name=row["name"],
                latitude=row["latitude"],
                longitude=row["longitude"],
                category=row["category"],
                summary=row["summary"],
                source_url=row["source_url"],
                image_url=row["image_url"],
                start_date=row["start_date"],
                architect=row["architect"],
                heritage=row["heritage"],
                narrated_summary=row["narrated_summary"],
                audio_id=row["audio_id"],
                discovered_at=_parse_dt(row["discovered_at"]),
            )
            for row in rows
        ]

    async def get_seen_poi(self, session_id: str, poi_key: str) -> SeenPOIRecord | None:
        """Fetch a single discovered POI in a session by `poi_key`."""
        async with self.conn.execute(
            "SELECT * FROM seen_pois WHERE session_id = ? AND poi_key = ?",
            (session_id, poi_key),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            return None
        return SeenPOIRecord(
            poi_key=row["poi_key"],
            name=row["name"],
            latitude=row["latitude"],
            longitude=row["longitude"],
            category=row["category"],
            summary=row["summary"],
            source_url=row["source_url"],
            image_url=row["image_url"],
            start_date=row["start_date"],
            architect=row["architect"],
            heritage=row["heritage"],
            narrated_summary=row["narrated_summary"],
            audio_id=row["audio_id"],
            discovered_at=_parse_dt(row["discovered_at"]),
        )

    async def reset_session_pois(self, session_id: str) -> int:
        """Clear discovered POIs and last query reference so a walk can repeat narration."""
        cursor = await self.conn.execute(
            "DELETE FROM seen_pois WHERE session_id = ?",
            (session_id,),
        )
        await self.conn.execute(
            """
            UPDATE sessions
            SET last_query_lat = NULL, last_query_lon = NULL, last_narration_at = NULL, updated_at = ?
            WHERE session_id = ?
            """,
            (_utc_now_iso(), session_id),
        )
        await self.conn.commit()
        return cursor.rowcount

    async def get_session_snapshot(self, session_id: str) -> SessionSnapshot | None:
        """Assemble full `SessionSnapshot` including track breadcrumbs and discovered POIs."""
        row = await self.get_session(session_id)
        if row is None:
            return None

        current_location = (
            Coordinates(
                latitude=row["last_lat"],
                longitude=row["last_lon"],
                accuracy_m=row["last_accuracy_m"],
                heading=row["last_heading"],
            )
            if row["last_lat"] is not None and row["last_lon"] is not None
            else None
        )
        place = (
            PlaceContext(**json.loads(row["place_json"]))
            if row["place_json"]
            else None
        )
        track_points = await self.get_track_points(session_id)
        seen_pois = await self.get_session_pois(session_id)

        return SessionSnapshot(
            session_id=row["session_id"],
            source="telegram" if row["source"] == "telegram" else "web",
            chat_id=row["chat_id"],
            language="en" if row["language"] == "en" else "es",
            radius_m=row["radius_m"],
            is_active=bool(row["is_active"]),
            current_location=current_location,
            place=place,
            track_points=track_points,
            seen_pois=seen_pois,
            updated_at=_parse_dt(row["updated_at"]),
        )
