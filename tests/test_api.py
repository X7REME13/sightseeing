"""Integration tests for FastAPI endpoints, session streaming, and audio safety."""

from __future__ import annotations

import httpx
import pytest
import respx

from sightseeing.config import Settings
from sightseeing.models import AudioAsset
from sightseeing.web.app import create_app


@pytest.mark.asyncio
async def test_fastapi_endpoints_end_to_end_mocked(tmp_settings: Settings) -> None:
    app = create_app(tmp_settings)

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://nominatim.openstreetmap.org/reverse").mock(
            return_value=httpx.Response(
                200,
                json={
                    "display_name": "Plaza de Mayo, Buenos Aires",
                    "address": {"city": "Buenos Aires", "country": "Argentina"},
                },
            )
        )
        mock.get("https://nominatim.openstreetmap.org/search").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "lat": "-34.6083",
                        "lon": "-58.3712",
                        "display_name": "Plaza de Mayo, Buenos Aires",
                        "address": {"city": "Buenos Aires"},
                    }
                ],
            )
        )
        mock.get("https://es.wikipedia.org/w/api.php").mock(
            return_value=httpx.Response(
                200,
                json={
                    "query": {
                        "geosearch": [
                            {"pageid": 501, "title": "Casa Rosada", "lat": -34.60805, "lon": -58.37027},
                            {"pageid": 502, "title": "Plaza de Mayo", "lat": -34.60833, "lon": -58.37211},
                            {"pageid": 503, "title": "Cabildo", "lat": -34.60883, "lon": -58.37380},
                        ]
                    }
                },
            )
        )
        mock.post("https://overpass.openstreetmap.fr/api/interpreter").mock(return_value=httpx.Response(200, json={"elements": []}))
        mock.post("https://overpass-api.de/api/interpreter").mock(return_value=httpx.Response(200, json={"elements": []}))

        async with app.router.lifespan_context(app):
            # Stub TTS inside app state to return a valid cached audio file quickly
            audio_id = "0123456789abcdef01234567"
            mp3_file = tmp_settings.audio_cache_dir / f"{audio_id}.mp3"
            ogg_file = tmp_settings.audio_cache_dir / f"{audio_id}.ogg"
            mp3_file.write_bytes(b"ID3dummy-mp3")
            ogg_file.write_bytes(b"OggSdummy-ogg")

            async def _stub_synth(text: str, *, lang: str = "es") -> AudioAsset:
                return AudioAsset(
                    audio_id=audio_id,
                    engine="stub",
                    ogg_path=str(ogg_file),
                    mp3_path=str(mp3_file),
                    duration_sec=3.0,
                )

            app.state.engine.tts.synthesize = _stub_synth  # type: ignore[method-assign]

            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. HTML & Health
                home = await client.get("/")
                assert home.status_code == 200
                assert "Sightseeing" in home.text
                assert "Nearby Places" in home.text
                assert "Start Live GPS" in home.text
                assert "recenter-gps-btn" in home.text
                assert "Visited Places" in home.text
                assert "explore-form" not in home.text
                assert "explore-input" not in home.text
                assert "Walk Simulator" not in home.text
                assert "sim-dialog" not in home.text

                health = await client.get("/api/health")
                assert health.status_code == 200
                assert health.json()["status"] == "ok"

                fav = await client.get("/favicon.ico")
                assert fav.status_code == 204

                # 2. Create session (supporting tight 80m radius)
                sess_resp = await client.post("/api/sessions", json={"language": "es", "radius_m": 450})
                assert sess_resp.status_code == 200
                session_id = sess_resp.json()["session_id"]

                tight_sess = await client.post("/api/sessions", json={"language": "es", "radius_m": 80})
                assert tight_sess.status_code == 200

                # 3. Explore place
                exp_resp = await client.post(
                    "/api/explore",
                    json={"query": "Plaza de Mayo", "session_id": session_id, "audio": False},
                )
                assert exp_resp.status_code == 200
                exp_data = exp_resp.json()
                assert len(exp_data["pois"]) == 3
                assert exp_data["audio_url"] is None

                # 3b. On-demand session audio endpoint
                audio_post = await client.post(f"/api/sessions/{session_id}/audio")
                assert audio_post.status_code == 200
                assert audio_post.json()["audio_url"] == f"/api/audio/{audio_id}"

                # 4. Audio retrieval & path traversal defense
                mp3_resp = await client.get(f"/api/audio/{audio_id}")
                assert mp3_resp.status_code == 200
                assert mp3_resp.headers["content-type"].startswith("audio/mpeg")

                ogg_resp = await client.get(f"/api/audio/{audio_id}?format=ogg")
                assert ogg_resp.status_code == 200
                assert ogg_resp.headers["content-type"].startswith("audio/ogg")

                bad_audio = await client.get("/api/audio/invalid_id!!")
                assert bad_audio.status_code == 400

                # 5. Session snapshot, read-only /api/nearby, & reset
                snap_resp = await client.get(f"/api/sessions/{session_id}")
                assert snap_resp.status_code == 200
                assert len(snap_resp.json()["seen_pois"]) == 3

                nearby_resp = await client.post(
                    "/api/nearby",
                    json={"latitude": -34.6083, "longitude": -58.3712, "radius_m": 350, "language": "es"},
                )
                assert nearby_resp.status_code == 200
                nearby_data = nearby_resp.json()
                assert nearby_data["radius_m"] == 350
                assert len(nearby_data["pois"]) == 3
                distances = [p["distance_m"] for p in nearby_data["pois"]]
                assert distances == sorted(distances)
                snap_after_nearby = await client.get(f"/api/sessions/{session_id}")
                assert len(snap_after_nearby.json()["seen_pois"]) == 3

                narrate_poi = await client.post(
                    f"/api/sessions/{session_id}/poi/wp:es:501/narrate"
                )
                assert narrate_poi.status_code == 200
                assert narrate_poi.json()["poi"]["name"] == "Casa Rosada"

                reset_resp = await client.post(f"/api/sessions/{session_id}/reset")
                assert reset_resp.status_code == 200
                assert reset_resp.json()["cleared"] == 3
