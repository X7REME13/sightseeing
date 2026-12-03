"""Pydantic domain models shared across geo services, bot, engine, and web API."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class Coordinates(BaseModel):
    """WGS84 geographic position with optional GPS accuracy and compass heading."""

    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    accuracy_m: float | None = Field(default=None, ge=0.0)
    heading: float | None = Field(default=None, ge=0.0, le=360.0)


class PlaceContext(BaseModel):
    """Reverse- or forward-geocoded neighborhood/city context from Nominatim."""

    display_name: str
    road: str | None = None
    house_number: str | None = None
    neighborhood: str | None = None
    city: str | None = None
    country: str | None = None
    country_code: str | None = None


class HistoricalPOI(BaseModel):
    """Merged historical point of interest enriched from Wikipedia and OpenStreetMap."""

    poi_key: str
    name: str
    latitude: float = Field(ge=-90.0, le=90.0)
    longitude: float = Field(ge=-180.0, le=180.0)
    distance_m: float = Field(ge=0.0)
    bearing_deg: float = Field(ge=0.0, lt=360.0)
    cardinal_direction: str
    relative_direction: str | None = None
    walking_minutes: float = Field(ge=0.0)
    category: str = "landmark"
    summary: str = ""
    source_url: str | None = None
    image_url: str | None = None
    wikipedia_pageid: int | None = None
    osm_id: str | None = None
    start_date: str | None = None
    architect: str | None = None
    heritage: str | None = None
    wikidata_id: str | None = None
    architectural_style: str | None = None
    material: str | None = None
    height_m: float | None = None
    opening_hours: str | None = None
    fee: str | None = None
    website: str | None = None
    guided_tours: str | None = None
    inscription: str | None = None
    street: str | None = None
    address: str | None = None
    full_text: str = ""
    sections: dict[str, str] = Field(default_factory=dict)
    score: float = 0.0


class SpotHighlight(BaseModel):
    """Structured travel dossier highlighting architecture, history, curiosities, and visits."""

    name: str
    distance_m: float | None = None
    direction: str | None = None
    address: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    architecture: str | None = None
    history: str | None = None
    curiosity: str | None = None
    visitor_info: str | None = None


class NarrationResult(BaseModel):
    """Structured storytelling output produced by Gemini or the grounded fallback."""

    headline: str
    chat_summary: str
    audio_script: str
    provider: str
    featured_pois: list[str] = Field(default_factory=list)
    spot_cards: list[SpotHighlight] = Field(default_factory=list)


class AudioAsset(BaseModel):
    """Synthesized audio files cached on disk for Telegram voice notes and web playback."""

    audio_id: str
    engine: str
    ogg_path: str | None = None
    mp3_path: str | None = None
    duration_sec: float | None = None


class UserPreferences(BaseModel):
    """Per-user Telegram/session preferences persisted in SQLite."""

    chat_id: int
    language: Literal["es", "en"] = "es"
    radius_m: int = Field(default=100, ge=30, le=3000)
    audio_enabled: bool = True
    audio_mode: Literal["walking", "always", "off"] = "walking"
    min_move_m: float = Field(default=20.0, ge=5.0, le=1000.0)
    cooldown_sec: int = Field(default=20, ge=0, le=3600)


class TrackPoint(BaseModel):
    """Single breadcrumb coordinate recorded during a walking session."""

    latitude: float
    longitude: float
    accuracy_m: float | None = None
    heading: float | None = None
    recorded_at: datetime


class SeenPOIRecord(BaseModel):
    """Landmark discovered and recorded inside a session."""

    poi_key: str
    name: str
    latitude: float
    longitude: float
    category: str = "landmark"
    summary: str = ""
    source_url: str | None = None
    image_url: str | None = None
    start_date: str | None = None
    architect: str | None = None
    heritage: str | None = None
    narrated_summary: str | None = None
    audio_id: str | None = None
    discovered_at: datetime


class SessionSnapshot(BaseModel):
    """Complete state snapshot for the web map companion and session inspection."""

    session_id: str
    source: Literal["telegram", "web"]
    chat_id: int | None = None
    language: Literal["es", "en"] = "es"
    radius_m: int = 100
    is_active: bool = True
    current_location: Coordinates | None = None
    place: PlaceContext | None = None
    track_points: list[TrackPoint] = Field(default_factory=list)
    seen_pois: list[SeenPOIRecord] = Field(default_factory=list)
    updated_at: datetime


class DiscoveryResponse(BaseModel):
    """Result of a location discovery query with POIs, narration, and optional audio."""

    session_id: str | None = None
    coordinates: Coordinates
    place: PlaceContext | None = None
    pois: list[HistoricalPOI] = Field(default_factory=list)
    narration: NarrationResult
    audio: AudioAsset | None = None
    audio_url: str | None = None


class LiveUpdateOutcome(BaseModel):
    """Result of processing a real-time movement tick through geofencing."""

    session_id: str
    should_notify: bool
    skip_reason: str | None = None
    distance_moved_m: float | None = None
    discovery: DiscoveryResponse | None = None
