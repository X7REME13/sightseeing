# Sightseeing — Real-Time Historical Tourism Assistant

Sightseeing is a location-aware historical tour guide combining a **Telegram Live Location Bot**, **grounded Google Gemini storytelling**, **Google Text-to-Speech (OGG/Opus voice notes & MP3)**, and a **FastAPI + Leaflet live map companion**.

Share your **Live Location** in Telegram while walking through any city: as you move, Sightseeing tracks GPS updates safely, queries Wikipedia GeoSearch, OpenStreetMap Overpass, and Nominatim concurrently, narrates verified local history without inventing facts, and delivers hands-free audio notes alongside a real-time synchronized map.

## Features

- **Telegram Live Location Streaming:** Handles both initial `message.location` drops and continuous `edited_message.location` updates with accuracy filtering, Haversine movement thresholds, cooldown timers, and SQLite POI deduplication.
- **Grounded Multi-Source Knowledge (Zero Hallucinations):** Concurrently gathers facts from Wikipedia GeoSearch (with batch extracts/thumbnails), OpenStreetMap Overpass (`historic`, `heritage`, `tourism`), and Nominatim reverse geocoding, then grounds Google Gemini (`gemini-2.5-flash`) strictly on those verified sources (with an automatic deterministic fallback if offline or without an API key).
- **Google Audio Guide (`sendVoice` & Browser Player):** Primary synthesis via **Google Gemini Native TTS** (`gemini-2.5-flash-preview-tts`) with automatic fallback to **Google `gTTS`**, transcoded via `ffmpeg` into **OGG/Opus** for Telegram voice notes and **MP3** for web playback, cached on disk by content hash.
- **Interactive Leaflet Map Companion:** Mobile-first web app powered by FastAPI and Server-Sent Events (SSE) featuring Live GPS tracking (`watchPosition`), permanent visited-landmark markers on the map, click-to-discover pins, and a read-only **Nearby Places** browser (`100 m`, `300 m`, `600 m`).

## Architecture

```mermaid
flowchart LR
    TG["Telegram Mobile Client<br/>(message & edited_message)"] -->|Polling / Webhook| PTB["python-telegram-bot v21+"]
    Web["Leaflet Companion UI<br/>(Live GPS / Visited Pins / Nearby)"] -->|REST + SSE| API["FastAPI Lifespan App"]
    PTB --> Engine["TourismEngine<br/>(Geofencing & Deduplication)"]
    API --> Engine
    Engine --> Agg["GeoAggregator<br/>(Wikipedia + Overpass + Nominatim)"]
    Engine --> DB[("SQLite WAL<br/>Sessions, Breadcrumbs, Seen POIs")]
    Engine --> Gemini["GeminiNarrator<br/>(gemini-2.5-flash + Grounded Fallback)"]
    Engine --> TTS["GoogleTTSService<br/>(Gemini TTS -> gTTS + ffmpeg Opus/MP3)"]
    Engine --> Bus["SessionEventBus<br/>(Live SSE Map Sync)"]
```

For deep implementation mechanics (Telegram `edited_message` protocol, Haversine/bearing math, PCM-to-Opus transcoding, and SQLite WAL schemas), see [`docs/architecture.md`](docs/architecture.md).

## Quick Start

### Prerequisites

- Python `3.11+`
- `ffmpeg` installed on `PATH` (for OGG/Opus Telegram voice notes and MP3 conversion)
- Optional: a Telegram Bot token from `@BotFather`
- Optional: a Google Gemini API key from Google AI Studio (without it, Sightseeing automatically runs with grounded Wikipedia/OSM summaries and Google `gTTS` voice notes!)

### Installation

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# Edit .env to add TELEGRAM_BOT_TOKEN and/or GEMINI_API_KEY
```

### Run Locally

```bash
sightseeing
# or:
uvicorn sightseeing.web.app:create_app --factory --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` in your browser, start **Live GPS**, tap anywhere on the map to stamp visited landmarks, or open **Nearby Places**.

### Run with Docker Compose

```bash
cp .env.example .env
docker compose up -d --build
```

## Using the Telegram Bot

1. Open your bot in Telegram and send `/start`.
2. **Live Walking Mode:** Tap the attachment clip -> **Location** -> **Share My Live Location** (`15 min`, `1 hour`, or `8 hours`). Walk around with headphones on — the bot filters GPS noise and only notifies you when genuinely new landmarks come within range.
3. **Explore Remotely:** Send `/explore Plaza de Mayo, Buenos Aires` or drop any static map pin.

### Commands

| Command | Description |
| :--- | :--- |
| `/start` | Welcome message and live location guide |
| `/explore <place>` | Forward-geocode and narrate any city or landmark |
| `/nearby` | Re-analyze landmarks around your latest position |
| `/map` | Get the live map URL (or Telegram Mini App button over HTTPS) |
| `/audio [walking\|always\|off]` | Audio mode (`walking`: auto while walking; `always`; or `off`) |
| `/lang [es\|en]` | Switch narration and Wikipedia language |
| `/radius <30-3000>` | Adjust block search radius in meters (default `100 m`) |
| `/status` | Inspect active walking session stats |
| `/reset` | Clear seen landmarks for a fresh repeat walk |
| `/help` | Show command summary |

## REST & SSE Endpoints

- `GET /api/health` — Service readiness and active integrations
- `POST /api/discover` — Discover historical POIs around `{latitude, longitude}`
- `POST /api/nearby` — Read-only nearby places lookup around `{latitude, longitude}` without mutating session history
- `POST /api/explore` — Forward-geocode `{query}` and discover nearby history
- `POST /api/sessions` — Create a new web walking session
- `GET /api/sessions/{session_id}` — Fetch full snapshot (`track_points`, `seen_pois`, settings)
- `POST /api/sessions/{session_id}/location` — Ingest a live GPS update through geofencing
- `POST /api/sessions/{session_id}/poi/{poi_key}/narrate` — Deep-dive narration + audio for a specific POI
- `POST /api/sessions/{session_id}/reset` — Reset seen POIs for the session
- `GET /api/sessions/{session_id}/stream` — Server-Sent Events stream for real-time map sync
- `GET /api/audio/{audio_id}?format=mp3|ogg` — Serve cached audio file

## Testing

```bash
pytest -v
```
