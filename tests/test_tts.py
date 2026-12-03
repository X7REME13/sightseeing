"""Tests for Google Gemini TTS, gTTS fallback, ffmpeg OGG/Opus transcoding, and caching."""

from __future__ import annotations

import math
import shutil
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sightseeing.config import Settings
from sightseeing.services.tts import GoogleTTSService, clean_speech_text


def _sine_pcm_bytes(duration_sec: float = 0.25, sample_rate: int = 24_000) -> bytes:
    samples = int(duration_sec * sample_rate)
    frames = bytearray()
    for i in range(samples):
        val = int(12_000 * math.sin(2.0 * math.pi * 440.0 * i / sample_rate))
        frames.extend(struct.pack("<h", val))
    return bytes(frames)


@pytest.mark.asyncio
async def test_gemini_tts_transcodes_pcm_to_ogg_and_mp3_and_caches(
    tmp_settings: Settings,
) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    pcm_data = _sine_pcm_bytes()
    inline = SimpleNamespace(data=pcm_data, mime_type="audio/L16;rate=24000")
    mock_response = SimpleNamespace(parts=[SimpleNamespace(inline_data=inline)])
    mock_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content=AsyncMock(return_value=mock_response)
            )
        )
    )

    cfg = Settings(
        data_dir=tmp_settings.data_dir,
        gemini_api_key="test-key",
        tts_engine="auto",
    )
    tts = GoogleTTSService(cfg, client=mock_client)
    asset = await tts.synthesize(
        "Bienvenidos a **Plaza de Mayo** https://es.wikipedia.org/wiki/Plaza_de_Mayo",
        lang="es",
    )

    assert asset is not None
    assert asset.engine == "gemini-tts"
    assert asset.ogg_path is not None
    assert asset.mp3_path is not None

    ogg_bytes = Path(asset.ogg_path).read_bytes()
    assert ogg_bytes.startswith(b"OggS")
    assert Path(asset.mp3_path).stat().st_size > 100

    # Second call with identical text should hit disk cache without calling Gemini again.
    cached = await tts.synthesize(
        "Bienvenidos a Plaza de Mayo",
        lang="es",
    )
    assert cached is not None
    assert cached.audio_id == asset.audio_id
    assert cached.engine == "cache"
    mock_client.aio.models.generate_content.assert_awaited_once()


@pytest.mark.asyncio
async def test_gtts_fallback_when_gemini_fails(tmp_settings: Settings, tmp_path: Path) -> None:
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")

    # Produce a valid tiny MP3 fixture via ffmpeg so the gTTS stub works offline.
    sample_mp3 = tmp_path / "fixture.mp3"
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.2",
            "-c:a",
            "libmp3lame",
            str(sample_mp3),
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    mp3_bytes = sample_mp3.read_bytes()

    class StubGTTS:
        def __init__(self, text: str, lang: str = "es", slow: bool = False) -> None:
            self.text = text
            self.lang = lang

        def save(self, path: str) -> None:
            Path(path).write_bytes(mp3_bytes)

    failing_client = SimpleNamespace(
        aio=SimpleNamespace(
            models=SimpleNamespace(
                generate_content=AsyncMock(side_effect=RuntimeError("quota exceeded"))
            )
        )
    )

    cfg = Settings(
        data_dir=tmp_settings.data_dir,
        gemini_api_key="test-key",
        tts_engine="auto",
    )
    tts = GoogleTTSService(cfg, client=failing_client, gtts_cls=StubGTTS)
    asset = await tts.synthesize("Hola viajero, estás frente al Cabildo.", lang="es")

    assert asset is not None
    assert asset.engine == "gtts"
    assert asset.ogg_path is not None
    assert Path(asset.ogg_path).read_bytes().startswith(b"OggS")
    assert tts.resolve_audio_file(asset.audio_id, "ogg") is not None
    assert tts.resolve_audio_file("../etc/passwd", "mp3") is None
    assert clean_speech_text("**Hola** https://example.com!") == "Hola"
