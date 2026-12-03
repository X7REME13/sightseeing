# Sightseeing Technical Architecture

This document details the internal protocols, geospatial calculations, audio transcoding pipeline, and concurrency design powering Sightseeing.

## 1. Telegram Real-Time Live Location Protocol

Telegram's Bot API represents a **Live Location** session differently from static pins:

1. **Session Start (`Update.message`):** When a mobile user taps *Share My Live Location* (`15 min`, `1 hour`, or `8 hours`), Telegram delivers a regular `message` update with `location.live_period > 0`.
2. **Continuous Streaming (`Update.edited_message`):** Every subsequent GPS tick (~10–60s depending on speed and OS battery policy) **mutates that same message in place** and arrives as an `edited_message` update.
3. **Strict Filter Separation:** In `src/sightseeing/bot/handlers.py`, Sightseeing binds:
   - `filters.UpdateType.MESSAGE & filters.LOCATION` -> `on_location` (`is_initial=True`)
   - `filters.UpdateType.EDITED_MESSAGE & filters.LOCATION` -> `on_edited_location` (`is_initial=False`)

Both polling (`Updater.start_polling`) and webhook mode (`POST /telegram/webhook`) explicitly subscribe to `allowed_updates=["message", "edited_message", "callback_query"]` inside FastAPI's `lifespan` event loop.

## 2. Geospatial Math & Geofencing Anti-Spam Pipeline

Located in `src/sightseeing/geo.py` and `src/sightseeing/services/engine.py`:

- **Great-Circle Distance (`haversine_distance_m`):** Uses IUGG mean Earth radius ($R = 6\,371\,008.8\text{ m}$) to measure movement deltas and POI proximity accurately.
- **Bearing & Relative Orientation:** Computes forward azimuth (`initial_bearing_deg` in $[0^\circ, 360^\circ)$) and compares it against the user's travel `heading` to produce natural directional hints (*"just ahead of you"*, *"to your right"*).
- **4-Gate Live Update Filter:**
  1. **Accuracy gate:** Rejects background pings with `horizontal_accuracy > max_gps_accuracy_m` (default `50 m`).
  2. **Movement threshold:** Skips micro-jitter below `min_move_distance_m` (default `20 m`) from `last_query_lat/lon`.
  3. **Cooldown gate:** Enforces `narration_cooldown_sec` (default `20 s`) between proactive notifications.
  4. **Deduplication (`seen_pois`):** Filters out any `poi_key` already recorded in SQLite for the active `session_id`. Only genuinely new landmarks trigger a message and voice note.
  5. **Strict Same-Block Geofencing (default `100 m`):** `GeoAggregator` never silently expands beyond `radius_m`; in block mode (`radius_m <= 120`), OSM landmarks tagged with `addr:street` on a parallel/different road beyond a `~55 m` corner sightline (`max(45.0, radius_m * 0.55)`) are excluded so recommendations stay on the user's current block.

## 3. Multi-Source Geo Aggregation & Grounded Gemini RAG

`GeoAggregator` (`src/sightseeing/services/aggregator.py`) executes three async queries concurrently via `asyncio.gather(..., return_exceptions=True)`:

1. **Nominatim (`nominatim.py`):** Rate-limited (`1 req/sec` lock + TTL cache) reverse/forward geocoding providing street (`road`), neighborhood, and city context.
2. **Wikipedia (`wikipedia.py`):** `list=geosearch` followed by batch `prop=extracts|pageimages|info|pageprops` with automatic `es -> en` fallback when localized hits are sparse, plus concurrent single-page sectioned fetches for top POIs.
3. **OpenStreetMap Overpass (`overpass.py`):** Races `[historic]`, `[heritage]`, and cultural `[tourism]` queries concurrently across redundant mirrors (`overpass.openstreetmap.fr`, `overpass-api.de`).

OSM tags (`start_date`, `architect`, `heritage`, `addr:street`) and Wikidata claims are merged into matching Wikipedia entries using normalized NFKD token matching and `< 45 m` spatial proximity.

`GeminiNarrator` (`src/sightseeing/services/narrator.py`) uses `google-genai` (`client.aio.models.generate_content`) with Pydantic structured JSON output (`response_schema`), restricting Gemini strictly to verified facts from those sources. When `GEMINI_API_KEY` is absent or unavailable, a deterministic formatter constructs grounded summaries and spoken scripts automatically.

## 4. Google TTS & OGG/Opus Transcoding Pipeline

Telegram's `send_voice` endpoint renders interactive waveform voice bubbles **only** for `.ogg` files encoded with `libopus`, while web `<audio>` elements expect widely supported `.mp3` files.

`GoogleTTSService` (`src/sightseeing/services/tts.py`) handles both transparently:

1. **Cache Lookup:** Computes a 24-hex SHA-256 content key over `(engine, lang, voice, clean_text)` inside `data/audio/`.
2. **Primary Engine (Gemini Native TTS):** Calls `gemini-2.5-flash-preview-tts` with `response_modalities=["AUDIO"]` and `PrebuiltVoiceConfig(voice_name=...)`. Raw PCM bytes (`audio/L16;rate=24000`) are wrapped into a standard RIFF WAV container via Python's `wave` module.
3. **Automatic Fallback (Google `gTTS`):** Generates an `.mp3` in a background thread (`asyncio.to_thread`) when Gemini TTS is unconfigured or fails.
4. **FFmpeg Transcoding:** Async subprocess invokes `ffmpeg` to produce both `.ogg` (`libopus`, `48k`, `voip`) and `.mp3` (`libmp3lame`, `96k`).
