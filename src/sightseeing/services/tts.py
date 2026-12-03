"""Google Text-to-Speech service (Gemini Native TTS + gTTS fallback + ffmpeg Opus/MP3)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import logging
import re
import shutil
import wave
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types
from gtts import gTTS

from sightseeing.config import Settings
from sightseeing.models import AudioAsset

logger = logging.getLogger(__name__)

_RATE_RE = re.compile(r"rate=(\d+)", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+")
_MARKDOWN_RE = re.compile(r"[*_`#>]+")


def clean_speech_text(text: str) -> str:
    """Strip markdown artifacts and URLs so TTS engines read natural prose."""
    no_urls = _URL_RE.sub("", text)
    no_md = _MARKDOWN_RE.sub("", no_urls)
    return " ".join(no_md.split()).strip()


def wrap_pcm_in_wav(
    pcm_bytes: bytes,
    *,
    channels: int = 1,
    sample_rate: int = 24_000,
    sample_width: int = 2,
) -> bytes:
    """Wrap raw linear PCM bytes in a standard RIFF WAV container using stdlib `wave`."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sample_width)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


def _extract_sample_rate(mime_type: str | None) -> int:
    if not mime_type:
        return 24_000
    match = _RATE_RE.search(mime_type)
    if match:
        return int(match.group(1))
    return 24_000


def _decode_inline_bytes(raw: bytes | str) -> bytes:
    if isinstance(raw, (bytes, bytearray)):
        return bytes(raw)
    return base64.b64decode(raw)


class GoogleTTSService:
    """Synthesizes audio guides using Google Gemini TTS with gTTS fallback and ffmpeg caching."""

    def __init__(
        self,
        settings: Settings,
        *,
        client: Any | None = None,
        gtts_cls: Any = gTTS,
    ) -> None:
        self._settings = settings
        self._client: Any | None = client
        self._gtts_cls = gtts_cls
        self._ffmpeg_bin = shutil.which("ffmpeg")
        self._ffprobe_bin = shutil.which("ffprobe")

    def _get_client(self) -> Any | None:
        if self._client is not None:
            return self._client
        if not self._settings.is_gemini_configured:
            return None
        self._client = genai.Client(api_key=self._settings.gemini_api_key)
        return self._client

    def _cache_key(self, text: str, lang: str) -> str:
        raw = f"{self._settings.tts_engine}:{lang}:{self._settings.gemini_tts_voice}:{text}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    async def _run_ffmpeg(self, args: list[str]) -> bool:
        if not self._ffmpeg_bin:
            logger.warning("ffmpeg binary not found; cannot transcode audio.")
            return False
        proc = await asyncio.create_subprocess_exec(
            self._ffmpeg_bin,
            "-y",
            "-loglevel",
            "error",
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0:
            logger.warning("ffmpeg exited with %s: %s", proc.returncode, stderr.decode(errors="ignore"))
            return False
        return True

    async def _probe_duration(self, path: Path, fallback_text: str) -> float:
        if self._ffprobe_bin and path.exists():
            proc = await asyncio.create_subprocess_exec(
                self._ffprobe_bin,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            if proc.returncode == 0:
                try:
                    return round(float(stdout.decode().strip()), 1)
                except ValueError:
                    pass
        words = max(1, len(fallback_text.split()))
        return round(words / 2.4, 1)

    async def _synthesize_gemini(
        self,
        text: str,
        lang: str,
        ogg_path: Path,
        mp3_path: Path,
    ) -> bool:
        client = self._get_client()
        if client is None or not self._ffmpeg_bin:
            return False

        instruction = (
            "Read the following tour guide narration naturally and warmly in Spanish:\n"
            if lang == "es"
            else "Read the following tour guide narration naturally and warmly in English:\n"
        )
        try:
            response = await client.aio.models.generate_content(
                model=self._settings.gemini_tts_model,
                contents=f"{instruction}{text}",
                config=types.GenerateContentConfig(
                    response_modalities=["AUDIO"],
                    speech_config=types.SpeechConfig(
                        voice_config=types.VoiceConfig(
                            prebuilt_voice_config=types.PrebuiltVoiceConfig(
                                voice_name=self._settings.gemini_tts_voice
                            )
                        )
                    ),
                ),
            )
        except Exception as exc:
            logger.warning("Gemini native TTS failed: %s", exc)
            return False

        audio_bytes: bytes | None = None
        mime_type: str | None = None

        parts = getattr(response, "parts", None)
        if not parts:
            try:
                parts = response.candidates[0].content.parts
            except (AttributeError, IndexError):
                parts = []

        for part in parts or []:
            inline = getattr(part, "inline_data", None)
            if inline and getattr(inline, "data", None):
                audio_bytes = _decode_inline_bytes(inline.data)
                mime_type = getattr(inline, "mime_type", None)
                break

        if not audio_bytes:
            logger.warning("Gemini TTS response contained no inline audio data.")
            return False

        is_wav = (mime_type and "wav" in mime_type.lower()) or audio_bytes.startswith(b"RIFF")
        wav_bytes = (
            audio_bytes
            if is_wav
            else wrap_pcm_in_wav(audio_bytes, sample_rate=_extract_sample_rate(mime_type))
        )

        wav_tmp = ogg_path.with_suffix(".wav")
        wav_tmp.write_bytes(wav_bytes)
        try:
            ogg_ok = await self._run_ffmpeg(
                ["-i", str(wav_tmp), "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", "-application", "voip", str(ogg_path)]
            )
            mp3_ok = await self._run_ffmpeg(
                ["-i", str(wav_tmp), "-c:a", "libmp3lame", "-b:a", "96k", str(mp3_path)]
            )
            return ogg_ok and mp3_ok
        finally:
            wav_tmp.unlink(missing_ok=True)

    async def _synthesize_gtts(
        self,
        text: str,
        lang: str,
        ogg_path: Path,
        mp3_path: Path,
    ) -> bool:
        short_lang = "en" if lang.lower().startswith("en") else "es"

        def _write_mp3() -> None:
            tts = self._gtts_cls(text=text, lang=short_lang, slow=False)
            tts.save(str(mp3_path))

        try:
            await asyncio.to_thread(_write_mp3)
        except Exception as exc:
            logger.warning("Google gTTS synthesis failed: %s", exc)
            mp3_path.unlink(missing_ok=True)
            return False

        if self._ffmpeg_bin:
            await self._run_ffmpeg(
                ["-i", str(mp3_path), "-c:a", "libopus", "-b:a", "48k", "-vbr", "on", "-application", "voip", str(ogg_path)]
            )
        return mp3_path.exists()

    async def synthesize(self, text: str, *, lang: str = "es") -> AudioAsset | None:
        """Generate cached OGG/Opus and MP3 audio files for the given narration script."""
        engine_pref = self._settings.tts_engine
        if engine_pref == "disabled":
            return None

        cleaned = clean_speech_text(text)
        if not cleaned:
            return None

        normalized_lang = "en" if lang.lower().startswith("en") else "es"
        cache_dir = self._settings.audio_cache_dir
        cache_dir.mkdir(parents=True, exist_ok=True)

        audio_id = self._cache_key(cleaned, normalized_lang)
        ogg_path = cache_dir / f"{audio_id}.ogg"
        mp3_path = cache_dir / f"{audio_id}.mp3"

        if mp3_path.exists() and (ogg_path.exists() or not self._ffmpeg_bin):
            duration = await self._probe_duration(mp3_path, cleaned)
            return AudioAsset(
                audio_id=audio_id,
                engine="cache",
                ogg_path=str(ogg_path) if ogg_path.exists() else None,
                mp3_path=str(mp3_path),
                duration_sec=duration,
            )

        used_engine: str | None = None
        if engine_pref in ("auto", "gemini"):
            if await self._synthesize_gemini(cleaned, normalized_lang, ogg_path, mp3_path):
                used_engine = "gemini-tts"

        if used_engine is None and engine_pref in ("auto", "gtts"):
            if await self._synthesize_gtts(cleaned, normalized_lang, ogg_path, mp3_path):
                used_engine = "gtts"

        if used_engine is None:
            return None

        duration = await self._probe_duration(mp3_path if mp3_path.exists() else ogg_path, cleaned)
        return AudioAsset(
            audio_id=audio_id,
            engine=used_engine,
            ogg_path=str(ogg_path) if ogg_path.exists() else None,
            mp3_path=str(mp3_path) if mp3_path.exists() else None,
            duration_sec=duration,
        )

    def resolve_audio_file(self, audio_id: str, fmt: str = "mp3") -> Path | None:
        """Safely resolve a validated `audio_id` to an existing `.mp3` or `.ogg` file."""
        if not re.fullmatch(r"[a-f0-9]{16,64}", audio_id):
            return None
        ext = "ogg" if fmt == "ogg" else "mp3"
        candidate = self._settings.audio_cache_dir / f"{audio_id}.{ext}"
        if candidate.is_file():
            return candidate
        return None
