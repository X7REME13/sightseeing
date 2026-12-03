"""Tests for Telegram bot command, location, edited_message, and callback handlers."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from sightseeing.bot.handlers import (
    cmd_audio,
    cmd_lang,
    cmd_radius,
    cmd_start,
    cmd_status,
    on_callback,
    on_edited_location,
    on_location,
)
from sightseeing.config import Settings
from sightseeing.database import Database
from sightseeing.models import AudioAsset, Coordinates, HistoricalPOI, PlaceContext
from sightseeing.services.engine import TourismEngine
from sightseeing.services.narrator import GeminiNarrator


class FakeAggregator:
    def __init__(self, pois: list[HistoricalPOI]) -> None:
        self._pois = pois

    async def discover(self, coords: Coordinates, *, lang: str = "es", radius_m: int = 400):
        return PlaceContext(display_name="Plaza de Mayo, Buenos Aires", city="Buenos Aires"), self._pois


class FakeTTS:
    def __init__(self, ogg_file: Path) -> None:
        self._ogg_file = ogg_file

    async def synthesize(self, text: str, *, lang: str = "es") -> AudioAsset:
        return AudioAsset(
            audio_id="deadbeef" * 3,
            engine="fake-tts",
            ogg_path=str(self._ogg_file),
            mp3_path=None,
            duration_sec=5.0,
        )


def _make_context(engine: TourismEngine, bot: SimpleNamespace, args: list[str] | None = None):
    return SimpleNamespace(
        args=args or [],
        bot=bot,
        application=SimpleNamespace(bot_data={"engine": engine}),
    )


@pytest.mark.asyncio
async def test_telegram_commands_and_live_location_flow(
    tmp_settings: Settings,
    db: Database,
    tmp_path: Path,
) -> None:
    ogg_file = tmp_path / "voice.ogg"
    ogg_file.write_bytes(b"OggS\x00\x02dummyopus")

    poi1 = HistoricalPOI(
        poi_key="wp:es:101",
        name="Casa Rosada",
        latitude=-34.6080,
        longitude=-58.3703,
        distance_m=45.0,
        bearing_deg=90.0,
        cardinal_direction="E",
        walking_minutes=0.5,
        category="palace",
        address="Balcarce 50, Buenos Aires",
        summary="Historic presidential palace in Buenos Aires.",
        source_url="https://es.wikipedia.org/wiki/Casa_Rosada",
    )
    poi2 = HistoricalPOI(
        poi_key="wp:es:202",
        name="Catedral Metropolitana",
        latitude=-34.6075,
        longitude=-58.3733,
        distance_m=80.0,
        bearing_deg=310.0,
        cardinal_direction="NO",
        walking_minutes=1.0,
        category="cathedral",
        summary="Main Catholic church in Buenos Aires.",
    )

    engine = TourismEngine(
        settings=tmp_settings,
        db=db,
        aggregator=FakeAggregator([poi1]),  # type: ignore[arg-type]
        narrator=GeminiNarrator(tmp_settings),
        tts=FakeTTS(ogg_file),             # type: ignore[arg-type]
    )

    bot = SimpleNamespace(
        send_chat_action=AsyncMock(),
        send_message=AsyncMock(),
        send_voice=AsyncMock(),
    )

    chat_id = 424242
    # 1. /start, /lang, /radius, /audio
    reply_mock = AsyncMock()
    start_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=SimpleNamespace(reply_text=reply_mock),
    )
    await cmd_start(start_upd, _make_context(engine, bot))  # type: ignore[arg-type]
    assert reply_mock.await_count == 1

    await cmd_lang(start_upd, _make_context(engine, bot, ["en"]))  # type: ignore[arg-type]
    await cmd_radius(start_upd, _make_context(engine, bot, ["600"]))  # type: ignore[arg-type]
    await cmd_audio(start_upd, _make_context(engine, bot, ["on"]))  # type: ignore[arg-type]

    prefs = await db.get_or_create_preferences(chat_id)
    assert prefs.language == "en"
    assert prefs.radius_m == 600
    assert prefs.audio_enabled is True

    # 2. Initial Live Location message -> delivers message + OGG voice note
    live_start_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=SimpleNamespace(
            message_id=77,
            location=SimpleNamespace(
                latitude=-34.6083,
                longitude=-58.3712,
                horizontal_accuracy=12.0,
                heading=90.0,
                live_period=3600,
            ),
        ),
    )
    await on_location(live_start_upd, _make_context(engine, bot))  # type: ignore[arg-type]
    assert bot.send_message.await_count == 1
    assert bot.send_voice.await_count == 1
    sent_text = bot.send_message.await_args.kwargs["text"]
    assert "Casa Rosada" in sent_text
    assert "Balcarce 50, Buenos Aires" in sent_text
    assert "https://www.google.com/maps/search/?api=1&amp;query=-34.608000,-58.370300" in sent_text
    assert "-34.608000, -58.370300" in sent_text
    assert "to the E" not in sent_text

    # 3. Subsequent `edited_message` after walking into range of poi2
    engine.aggregator = FakeAggregator([poi1, poi2])  # type: ignore[assignment]
    # Bypass cooldown for deterministic unit test
    await db.conn.execute("UPDATE user_preferences SET cooldown_sec = 0 WHERE chat_id = ?", (chat_id,))
    await db.conn.commit()

    edited_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        edited_message=SimpleNamespace(
            message_id=77,
            location=SimpleNamespace(
                latitude=-34.6077,
                longitude=-58.3730,
                horizontal_accuracy=10.0,
                heading=310.0,
            ),
        ),
    )
    await on_edited_location(edited_upd, _make_context(engine, bot))  # type: ignore[arg-type]
    assert bot.send_message.await_count == 2
    assert bot.send_voice.await_count == 2
    assert "Catedral Metropolitana" in bot.send_message.await_args.kwargs["text"]

    # 4. Inline callback tap for poi1
    cb_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        callback_query=SimpleNamespace(data="p|wp:es:101", answer=AsyncMock()),
    )
    await on_callback(cb_upd, _make_context(engine, bot))  # type: ignore[arg-type]
    assert bot.send_message.await_count == 3
    assert bot.send_voice.await_count == 3

    # 5. /status command
    await cmd_status(start_upd, _make_context(engine, bot))  # type: ignore[arg-type]
    assert "Catedral" not in reply_mock.await_args.args[0]
    assert "2" in reply_mock.await_args.args[0]


@pytest.mark.asyncio
async def test_telegram_walking_audio_mode_and_on_demand_button(
    tmp_settings: Settings,
    db: Database,
    tmp_path: Path,
) -> None:
    ogg_file = tmp_path / "walk_voice.ogg"
    ogg_file.write_bytes(b"OggS\x00\x02dummyopus")

    poi1 = HistoricalPOI(
        poi_key="osm:way/1",
        name="Peatonal Sarmiento",
        latitude=-32.8901,
        longitude=-68.8424,
        distance_m=18.0,
        bearing_deg=270.0,
        cardinal_direction="O",
        walking_minutes=0.2,
        category="plaza / park",
        summary="Paseo peatonal histórico frente a la iglesia.",
    )
    poi2 = HistoricalPOI(
        poi_key="osm:node/2",
        name="Parroquia Santiago Apóstol",
        latitude=-32.8903,
        longitude=-68.8419,
        distance_m=32.0,
        bearing_deg=110.0,
        cardinal_direction="E",
        walking_minutes=0.4,
        category="church / temple",
        summary="Templo histórico sobre la Peatonal Sarmiento.",
    )

    engine = TourismEngine(
        settings=tmp_settings,
        db=db,
        aggregator=FakeAggregator([poi1]),  # type: ignore[arg-type]
        narrator=GeminiNarrator(tmp_settings),
        tts=FakeTTS(ogg_file),             # type: ignore[arg-type]
    )
    bot = SimpleNamespace(
        send_chat_action=AsyncMock(),
        send_message=AsyncMock(),
        send_voice=AsyncMock(),
    )

    chat_id = 998877
    reply_mock = AsyncMock()
    cmd_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=SimpleNamespace(reply_text=reply_mock),
    )
    await cmd_radius(cmd_upd, _make_context(engine, bot, ["60"]))  # type: ignore[arg-type]
    await cmd_audio(cmd_upd, _make_context(engine, bot, ["walking"]))  # type: ignore[arg-type]

    prefs = await db.get_or_create_preferences(chat_id)
    assert prefs.radius_m == 60
    assert prefs.audio_mode == "walking"

    # 1. Static / initial location sends text immediately WITHOUT auto voice, and adds 🎧 button
    init_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        message=SimpleNamespace(
            message_id=10,
            location=SimpleNamespace(
                latitude=-32.890124,
                longitude=-68.842349,
                horizontal_accuracy=10.0,
                heading=90.0,
                live_period=3600,
            ),
        ),
    )
    await on_location(init_upd, _make_context(engine, bot))  # type: ignore[arg-type]
    assert bot.send_message.await_count == 1
    assert bot.send_voice.await_count == 0
    markup = bot.send_message.await_args.kwargs["reply_markup"]
    cb_values = [btn.callback_data for row in markup.inline_keyboard for btn in row]
    assert "a|latest" in cb_values

    # 2. Tapping 🎧 Listen Audio callback generates voice note on demand
    listen_cb = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        callback_query=SimpleNamespace(data="a|latest", answer=AsyncMock()),
    )
    await on_callback(listen_cb, _make_context(engine, bot))  # type: ignore[arg-type]
    assert bot.send_voice.await_count == 1

    # 3. Walking movement (edited_message.location) auto-sends BOTH text AND OGG voice note
    engine.aggregator = FakeAggregator([poi1, poi2])  # type: ignore[assignment]
    await db.conn.execute("UPDATE user_preferences SET cooldown_sec = 0 WHERE chat_id = ?", (chat_id,))
    await db.conn.commit()

    walk_upd = SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        edited_message=SimpleNamespace(
            message_id=10,
            location=SimpleNamespace(
                latitude=-32.890300,
                longitude=-68.841900,
                horizontal_accuracy=10.0,
                heading=110.0,
            ),
        ),
    )
    await on_edited_location(walk_upd, _make_context(engine, bot))  # type: ignore[arg-type]
    assert bot.send_message.await_count == 2
    assert bot.send_voice.await_count == 2
    assert "Parroquia Santiago Apóstol" in bot.send_message.await_args.kwargs["text"]
