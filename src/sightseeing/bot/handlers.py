"""Telegram command, static/live-location, edited_message, and callback handlers."""

from __future__ import annotations

import html
import logging
from pathlib import Path
from typing import Literal

from telegram import (
    Bot,
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
    WebAppInfo,
)
from telegram.constants import ChatAction, ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from sightseeing.models import (
    AudioAsset,
    Coordinates,
    DiscoveryResponse,
    HistoricalPOI,
    SpotHighlight,
)
from sightseeing.services.engine import TourismEngine

logger = logging.getLogger(__name__)


def _build_main_keyboard(lang: str) -> ReplyKeyboardMarkup:
    label = "📍 Enviar ubicación actual" if lang == "es" else "📍 Send Current Location"
    return ReplyKeyboardMarkup(
        [[KeyboardButton(text=label, request_location=True)]],
        resize_keyboard=True,
        one_time_keyboard=False,
    )


def _build_poi_keyboard(
    pois: list[HistoricalPOI],
    session_id: str | None,
    engine: TourismEngine,
    lang: str,
    *,
    include_listen_btn: bool = False,
) -> InlineKeyboardMarkup | None:
    rows: list[list[InlineKeyboardButton]] = []
    if include_listen_btn and session_id:
        listen_label = "🎧 Escuchar audio" if lang == "es" else "🎧 Listen Audio"
        rows.append([InlineKeyboardButton(text=listen_label, callback_data="a|latest")])

    for poi in pois[:4]:
        # Keep callback_data <= 64 bytes per Telegram Bot API limit.
        cb_data = f"p|{poi.poi_key}"
        if len(cb_data.encode("utf-8")) <= 64:
            rows.append(
                [
                    InlineKeyboardButton(
                        text=f"🏛️ {poi.name[:34]} ({round(poi.distance_m)}m)",
                        callback_data=cb_data,
                    )
                ]
            )

    if session_id and engine.settings.has_public_https:
        map_url = f"{engine.settings.public_base_url}/?session={session_id}"
        btn_label = "🗺️ Abrir mapa en vivo" if lang == "es" else "🗺️ Open Live Map"
        rows.append([InlineKeyboardButton(text=btn_label, web_app=WebAppInfo(url=map_url))])

    return InlineKeyboardMarkup(rows) if rows else None


def _format_spot_cards_html(cards: list[SpotHighlight], lang: str) -> str:
    blocks: list[str] = []
    for card in cards:
        dist = f" ({round(card.distance_m)} m" if card.distance_m is not None else ""
        if dist and card.direction:
            dist += f" · {html.escape(card.direction)}"
        if dist:
            dist += ")"

        rows = [f"🏛️ <b>{html.escape(card.name)}</b>{dist}"]
        loc_parts: list[str] = []
        if card.address:
            loc_parts.append(html.escape(card.address))
        if card.latitude is not None and card.longitude is not None:
            coord_str = f"{card.latitude:.6f}, {card.longitude:.6f}"
            gmaps_url = (
                f"https://www.google.com/maps/search/?api=1&query={card.latitude:.6f},{card.longitude:.6f}"
            )
            map_link_label = "Abrir en Google Maps" if lang == "es" else "Open in Google Maps"
            loc_parts.append(
                f'<a href="{html.escape(gmaps_url, quote=True)}">{map_link_label}</a> (<code>{coord_str}</code>)'
            )
        if loc_parts:
            loc_label = "Ubicación" if lang == "es" else "Location"
            rows.append(f"📍 <b>{loc_label}:</b> {' · '.join(loc_parts)}")
        if lang == "es":
            if card.architecture:
                rows.append(f"📐 <b>Arquitectura:</b> {html.escape(card.architecture)}")
            if card.history:
                rows.append(f"📜 <b>Historia:</b> {html.escape(card.history)}")
            if card.curiosity:
                rows.append(f"🔍 <b>Qué notar:</b> {html.escape(card.curiosity)}")
            if card.visitor_info:
                rows.append(f"🎟️ <b>Visitas y datos:</b> {html.escape(card.visitor_info)}")
        else:
            if card.architecture:
                rows.append(f"📐 <b>Architecture:</b> {html.escape(card.architecture)}")
            if card.history:
                rows.append(f"📜 <b>History:</b> {html.escape(card.history)}")
            if card.curiosity:
                rows.append(f"🔍 <b>What to notice:</b> {html.escape(card.curiosity)}")
            if card.visitor_info:
                rows.append(f"🎟️ <b>Visits &amp; tips:</b> {html.escape(card.visitor_info)}")
        blocks.append("\n".join(rows))
    return "\n\n".join(blocks)


def _format_discovery_html(
    discovery: DiscoveryResponse,
    engine: TourismEngine,
    lang: str,
    *,
    live_badge: bool = False,
    live_walking_hint: bool = False,
) -> str:
    headline = html.escape(discovery.narration.headline)
    prefix = (
        "🛰️ <b>Live Guide</b>"
        if (live_badge and lang == "en")
        else ("🛰️ <b>Guía en Vivo</b>" if live_badge else "🧭 <b>Sightseeing</b>")
    )
    body = (
        _format_spot_cards_html(discovery.narration.spot_cards, lang)
        if discovery.narration.spot_cards
        else html.escape(discovery.narration.chat_summary)
    )
    lines = [f"{prefix} — <b>{headline}</b>", "", body]

    sources = [p for p in discovery.pois[:3] if p.source_url]
    if sources:
        lines.append("")
        source_header = "📚 <b>Fuentes verificadas:</b>" if lang == "es" else "📚 <b>Verified sources:</b>"
        lines.append(source_header)
        for poi in sources:
            safe_url = html.escape(poi.source_url or "", quote=True)
            safe_name = html.escape(poi.name)
            lines.append(f'• <a href="{safe_url}">{safe_name}</a> ({round(poi.distance_m)} m)')

    if live_walking_hint:
        hint = (
            "🚶 <i>Modo caminata activo: mientras caminás te mando texto + audio automáticamente.</i>"
            if lang == "es"
            else "🚶 <i>Walking mode active: text + voice notes will arrive automatically as you walk.</i>"
        )
        lines.extend(["", hint])

    if discovery.session_id and not engine.settings.has_public_https:
        map_url = f"{engine.settings.public_base_url}/?session={discovery.session_id}"
        map_hint = "🗺️ Mapa en vivo:" if lang == "es" else "🗺️ Live map:"
        lines.append(f"\n{map_hint} <code>{html.escape(map_url)}</code>")

    text = "\n".join(lines)
    return text[:4090]


async def _send_voice_note(
    bot: Bot,
    chat_id: int,
    audio: AudioAsset | None,
    caption: str,
) -> None:
    if audio is None or not audio.ogg_path:
        return
    ogg_file = Path(audio.ogg_path)
    if not ogg_file.is_file():
        return

    try:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE)
        duration = int(round(audio.duration_sec)) if audio.duration_sec else None
        with ogg_file.open("rb") as fh:
            await bot.send_voice(
                chat_id=chat_id,
                voice=fh,
                duration=duration,
                caption=caption[:1020] if caption else None,
            )
    except Exception as exc:
        logger.warning("Failed to send Telegram voice note: %s", exc)


async def _deliver_discovery(
    bot: Bot,
    chat_id: int,
    discovery: DiscoveryResponse,
    engine: TourismEngine,
    lang: str,
    *,
    live_badge: bool = False,
    send_audio: bool = False,
    live_walking_hint: bool = False,
) -> None:
    text = _format_discovery_html(
        discovery,
        engine,
        lang,
        live_badge=live_badge,
        live_walking_hint=live_walking_hint,
    )
    include_listen = bool(not send_audio and discovery.narration.audio_script)
    keyboard = _build_poi_keyboard(
        discovery.pois,
        discovery.session_id,
        engine,
        lang,
        include_listen_btn=include_listen,
    )
    await bot.send_message(
        chat_id=chat_id,
        text=text,
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=keyboard,
    )
    if send_audio and discovery.narration.audio_script:
        await bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE)
        audio = discovery.audio or await engine.synthesize_discovery_audio(discovery, lang=lang)
        if audio:
            await _send_voice_note(bot, chat_id, audio, f"🎧 {discovery.narration.headline}")


def _get_engine(context: ContextTypes.DEFAULT_TYPE) -> TourismEngine:
    return context.application.bot_data["engine"]


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/start`: greet user, initialize preferences, and explain live location."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(
        chat_id,
        min_move_m=engine.settings.min_move_distance_m,
        cooldown_sec=engine.settings.narration_cooldown_sec,
    )

    if prefs.language == "es":
        text = (
            "🏛️ <b>¡Bienvenido a Sightseeing!</b>\n\n"
            "Soy tu guía histórico personal en tiempo real. Cómo usarme:\n"
            "1️⃣ <b>Modo Caminata en Vivo (Recomendado):</b> Tocá el clip 📎 → <b>Ubicación</b> → "
            "<b>Compartir mi ubicación en tiempo real</b> (15 min / 1 h / 8 h). Mientras caminás, te voy "
            "contando la historia y enviando notas de voz sin repetir lugares.\n"
            "2️⃣ <b>Ubicación puntual:</b> Usá el botón de abajo o enviá un pin del mapa.\n"
            "3️⃣ <b>Explorar cualquier ciudad:</b> Probá <code>/explore Plaza de Mayo, Buenos Aires</code>\n\n"
            "Comandos útiles: /nearby, /audio, /lang, /radius, /map, /status, /reset, /help"
        )
    else:
        text = (
            "🏛️ <b>Welcome to Sightseeing!</b>\n\n"
            "I am your real-time historical walking guide. How to get started:\n"
            "1️⃣ <b>Live Walking Mode (Recommended):</b> Tap 📎 → <b>Location</b> → "
            "<b>Share My Live Location</b> (15 min / 1 hr / 8 hrs). As you walk, I narrate new "
            "landmarks and send hands-free voice notes without spamming.\n"
            "2️⃣ <b>Single pin:</b> Tap the button below or send any map pin.\n"
            "3️⃣ <b>Explore any city:</b> Try <code>/explore Colosseum, Rome</code>\n\n"
            "Commands: /nearby, /audio, /lang, /radius, /map, /status, /reset, /help"
        )

    await update.message.reply_text(
        text,
        parse_mode=ParseMode.HTML,
        reply_markup=_build_main_keyboard(prefs.language),
    )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/help`: list all commands and settings."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    prefs = await engine.db.get_or_create_preferences(chat_id=update.effective_chat.id)
    if prefs.language == "es":
        text = (
            "📖 <b>Comandos de Sightseeing</b>\n\n"
            "• <code>/explore &lt;lugar&gt;</code> — Explora cualquier ciudad o monumento\n"
            "• <code>/nearby</code> — Reanaliza tu última ubicación conocida\n"
            "• <code>/audio [walking|always|off]</code> — Audio automático solo al caminar, siempre o apagado\n"
            "• <code>/lang [es|en]</code> — Cambia idioma (español / inglés)\n"
            "• <code>/radius &lt;30-3000&gt;</code> — Radio de búsqueda en metros (default 100 m ≈ 1 cuadra)\n"
            "• <code>/map</code> — Enlace al mapa interactivo en tiempo real\n"
            "• <code>/status</code> — Estado de la sesión actual\n"
            "• <code>/reset</code> — Reinicia los monumentos ya narrados"
        )
    else:
        text = (
            "📖 <b>Sightseeing Commands</b>\n\n"
            "• <code>/explore &lt;place&gt;</code> — Explore any city or landmark\n"
            "• <code>/nearby</code> — Re-check landmarks near your last position\n"
            "• <code>/audio [walking|always|off]</code> — Auto voice notes while walking, always, or off\n"
            "• <code>/lang [es|en]</code> — Switch language (es / en)\n"
            "• <code>/radius &lt;30-3000&gt;</code> — Block search radius in meters (default 100 m ≈ 1 block)\n"
            "• <code>/map</code> — Open live interactive map companion\n"
            "• <code>/status</code> — Current walking session statistics\n"
            "• <code>/reset</code> — Clear seen landmarks for this session"
        )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_lang(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/lang [es|en]`."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)

    arg = context.args[0].lower().strip() if context.args else ""
    if arg in ("es", "en"):
        new_lang: Literal["es", "en"] = "en" if arg == "en" else "es"
    else:
        new_lang = "en" if prefs.language == "es" else "es"

    updated = await engine.db.update_preferences(chat_id, language=new_lang)
    msg = (
        "🇦🇷 Idioma cambiado a <b>Español</b>."
        if updated.language == "es"
        else "🇬🇧 Language switched to <b>English</b>."
    )
    await update.message.reply_text(
        msg,
        parse_mode=ParseMode.HTML,
        reply_markup=_build_main_keyboard(updated.language),
    )


async def cmd_audio(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/audio [walking|always|off]`."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)

    arg = context.args[0].lower().strip() if context.args else ""
    if arg in ("walking", "walk", "caminar"):
        new_mode: Literal["walking", "always", "off"] = "walking"
    elif arg in ("always", "siempre", "on", "true", "1", "si", "sí"):
        new_mode = "always"
    elif arg in ("off", "false", "0", "no"):
        new_mode = "off"
    else:
        new_mode = "off" if prefs.audio_mode != "off" else "walking"

    updated = await engine.db.update_preferences(chat_id, audio_mode=new_mode)
    if updated.language == "es":
        labels = {
            "walking": "🚶 Audio configurado en modo <b>caminata</b> (se genera automáticamente al caminar; usá el botón 🎧 cuando estás quieto).",
            "always": "🔊 Audio configurado en modo <b>siempre</b> (texto + audio en cada ubicación).",
            "off": "🔇 Notas de voz <b>desactivadas</b>.",
        }
    else:
        labels = {
            "walking": "🚶 Audio mode set to <b>walking</b> (auto-generated while walking; tap 🎧 when standing still).",
            "always": "🔊 Audio mode set to <b>always</b> (text + audio on every pin).",
            "off": "🔇 Voice notes <b>disabled</b>.",
        }
    await update.message.reply_text(labels[updated.audio_mode], parse_mode=ParseMode.HTML)


async def cmd_radius(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/radius <meters>`."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)

    if not context.args:
        msg = (
            f"📏 Radio actual: <b>{prefs.radius_m} m</b> (~1 cuadra = 100 m). Uso: <code>/radius 100</code> (30–3000 m)."
            if prefs.language == "es"
            else f"📏 Current radius: <b>{prefs.radius_m} m</b> (~1 block = 100 m). Usage: <code>/radius 100</code> (30–3000 m)."
        )
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        return

    try:
        value = int(context.args[0])
    except ValueError:
        value = -1

    if not 30 <= value <= 3000:
        msg = (
            "⚠️ Ingresá un valor entre <b>30</b> y <b>3000</b> metros."
            if prefs.language == "es"
            else "⚠️ Enter a radius between <b>30</b> and <b>3000</b> meters."
        )
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML)
        return

    updated = await engine.db.update_preferences(chat_id, radius_m=value)
    msg = (
        f"📏 Radio actualizado a <b>{updated.radius_m} m</b>."
        if updated.language == "es"
        else f"📏 Radius updated to <b>{updated.radius_m} m</b>."
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_explore(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/explore <place name>`: forward-geocode and narrate any city/landmark."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)

    query = " ".join(context.args).strip()
    if not query:
        hint = (
            "Uso: <code>/explore Plaza de Mayo, Buenos Aires</code>"
            if prefs.language == "es"
            else "Usage: <code>/explore Colosseum, Rome</code>"
        )
        await update.message.reply_text(hint, parse_mode=ParseMode.HTML)
        return

    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    session = await engine.db.create_or_get_telegram_session(
        chat_id, telegram_message_id=update.message.message_id
    )
    discovery = await engine.explore_place(
        query,
        lang=prefs.language,
        radius_m=prefs.radius_m,
        generate_audio=False,
        session_id=session["session_id"],
    )
    if discovery is None:
        not_found = (
            f"🔍 No pude ubicar <b>{html.escape(query)}</b>. Probá ser más específico."
            if prefs.language == "es"
            else f"🔍 Could not locate <b>{html.escape(query)}</b>. Try adding a city name."
        )
        await update.message.reply_text(not_found, parse_mode=ParseMode.HTML)
        return

    await _deliver_discovery(
        context.bot,
        chat_id,
        discovery,
        engine,
        prefs.language,
        send_audio=(prefs.audio_mode == "always" and bool(discovery.pois)),
    )


async def cmd_nearby(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/nearby`: rediscover POIs around the user's last recorded location."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)
    session = await engine.db.get_active_session_for_chat(chat_id)

    if session is None or session["last_lat"] is None or session["last_lon"] is None:
        msg = (
            "📍 Todavía no recibí ninguna ubicación tuya. Enviame un pin o compartí tu ubicación en tiempo real."
            if prefs.language == "es"
            else "📍 I haven't received a location yet. Send a location pin or share Live Location."
        )
        await update.message.reply_text(msg)
        return

    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    coords = Coordinates(
        latitude=session["last_lat"],
        longitude=session["last_lon"],
        accuracy_m=session["last_accuracy_m"],
        heading=session["last_heading"],
    )
    discovery = await engine.discover(
        coords,
        lang=prefs.language,
        radius_m=prefs.radius_m,
        generate_audio=False,
        session_id=session["session_id"],
    )
    await _deliver_discovery(
        context.bot,
        chat_id,
        discovery,
        engine,
        prefs.language,
        send_audio=(prefs.audio_mode == "always" and bool(discovery.pois)),
    )


async def cmd_map(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/map`: return a live interactive Leaflet companion URL or Mini App button."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)
    session = await engine.db.create_or_get_telegram_session(chat_id)
    map_url = f"{engine.settings.public_base_url}/?session={session['session_id']}"

    if engine.settings.has_public_https:
        btn_label = "🗺️ Abrir mapa interactivo" if prefs.language == "es" else "🗺️ Open Interactive Map"
        prompt = (
            "Tocá el botón para ver tu recorrido y monumentos en vivo:"
            if prefs.language == "es"
            else "Tap below to open your live walking trail and landmarks:"
        )
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton(text=btn_label, web_app=WebAppInfo(url=map_url))]]
        )
        await update.message.reply_text(prompt, reply_markup=markup)
        return

    msg = (
        f"🗺️ <b>Mapa en vivo:</b>\n<code>{html.escape(map_url)}</code>\n"
        "<i>(Configurá PUBLIC_BASE_URL con HTTPS para abrirlo como Mini App dentro de Telegram.)</i>"
        if prefs.language == "es"
        else f"🗺️ <b>Live Map:</b>\n<code>{html.escape(map_url)}</code>\n"
        "<i>(Set an HTTPS PUBLIC_BASE_URL to launch it as an in-chat Telegram Mini App.)</i>"
    )
    await update.message.reply_text(msg, parse_mode=ParseMode.HTML)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/status`: show current preferences and active session counters."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)
    session = await engine.db.get_active_session_for_chat(chat_id)

    points_count = 0
    pois_count = 0
    session_label = "—"
    if session is not None:
        snapshot = await engine.db.get_session_snapshot(session["session_id"])
        if snapshot:
            points_count = len(snapshot.track_points)
            pois_count = len(snapshot.seen_pois)
            session_label = snapshot.session_id

    if prefs.language == "es":
        text = (
            "📊 <b>Estado de Sightseeing</b>\n"
            f"• Idioma: <b>{prefs.language.upper()}</b>\n"
            f"• Radio (cuadra): <b>{prefs.radius_m} m</b>\n"
            f"• Audio guía: <b>{prefs.audio_mode}</b> ({engine.settings.tts_engine})\n"
            f"• Sesión activa: <code>{html.escape(session_label)}</code>\n"
            f"• Puntos GPS registrados: <b>{points_count}</b>\n"
            f"• Monumentos descubiertos: <b>{pois_count}</b>"
        )
    else:
        text = (
            "📊 <b>Sightseeing Status</b>\n"
            f"• Language: <b>{prefs.language.upper()}</b>\n"
            f"• Block radius: <b>{prefs.radius_m} m</b>\n"
            f"• Audio guide: <b>{prefs.audio_mode}</b> ({engine.settings.tts_engine})\n"
            f"• Active session: <code>{html.escape(session_label)}</code>\n"
            f"• Tracked GPS points: <b>{points_count}</b>\n"
            f"• Landmarks discovered: <b>{pois_count}</b>"
        )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def cmd_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `/reset`: clear seen POIs so a route can be narrated again."""
    if not update.effective_chat or not update.message:
        return
    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)
    session = await engine.db.get_active_session_for_chat(chat_id)

    cleared = 0
    if session is not None:
        cleared = await engine.db.reset_session_pois(session["session_id"])
        engine.event_bus.publish(session["session_id"], "session_reset", {"cleared": cleared})

    msg = (
        f"🔄 Historial de caminata reiniciado ({cleared} lugares liberados)."
        if prefs.language == "es"
        else f"🔄 Walking history reset ({cleared} landmarks cleared)."
    )
    await update.message.reply_text(msg)


async def on_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `message.location`: static pin OR start of a Telegram Live Location stream."""
    message = update.message
    if not message or not message.location or not update.effective_chat:
        return

    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    loc = message.location
    is_live = loc.live_period is not None

    coords = Coordinates(
        latitude=loc.latitude,
        longitude=loc.longitude,
        accuracy_m=loc.horizontal_accuracy,
        heading=float(loc.heading) if loc.heading is not None else None,
    )

    prefs = await engine.db.get_or_create_preferences(chat_id)
    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)

    outcome = await engine.handle_telegram_location(
        chat_id=chat_id,
        telegram_message_id=message.message_id,
        coords=coords,
        is_live_session=is_live,
        is_initial=True,
        generate_audio=False,
    )
    if outcome.should_notify and outcome.discovery:
        should_send_audio = prefs.audio_mode == "always" and bool(outcome.discovery.pois)
        await _deliver_discovery(
            context.bot,
            chat_id,
            outcome.discovery,
            engine,
            prefs.language,
            live_badge=is_live,
            send_audio=should_send_audio,
            live_walking_hint=(is_live and prefs.audio_mode == "walking"),
        )


async def on_edited_location(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle `edited_message.location`: continuous real-time GPS movement updates."""
    edited = update.edited_message
    if not edited or not edited.location or not update.effective_chat:
        return

    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    loc = edited.location
    coords = Coordinates(
        latitude=loc.latitude,
        longitude=loc.longitude,
        accuracy_m=loc.horizontal_accuracy,
        heading=float(loc.heading) if loc.heading is not None else None,
    )

    prefs = await engine.db.get_or_create_preferences(chat_id)
    outcome = await engine.handle_telegram_location(
        chat_id=chat_id,
        telegram_message_id=edited.message_id,
        coords=coords,
        is_live_session=True,
        is_initial=False,
        generate_audio=False,
    )
    if outcome.should_notify and outcome.discovery:
        should_send_audio = (
            prefs.audio_mode in ("walking", "always") and bool(outcome.discovery.pois)
        )
        await _deliver_discovery(
            context.bot,
            chat_id,
            outcome.discovery,
            engine,
            prefs.language,
            live_badge=True,
            send_audio=should_send_audio,
        )


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button taps for on-demand audio or specific landmark stories."""
    query = update.callback_query
    if not query or not query.data or not update.effective_chat:
        return
    await query.answer()

    engine = _get_engine(context)
    chat_id = update.effective_chat.id
    prefs = await engine.db.get_or_create_preferences(chat_id)
    session = await engine.db.get_active_session_for_chat(chat_id)
    if session is None:
        return

    if query.data == "a|latest":
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE)
        latest = await engine.synthesize_session_latest_audio(
            session["session_id"],
            lang=prefs.language,
        )
        if latest is not None:
            headline, audio = latest
            await _send_voice_note(context.bot, chat_id, audio, f"🎧 {headline}")
        return

    if not query.data.startswith("p|"):
        return
    poi_key = query.data[2:]

    await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
    result = await engine.narrate_poi_from_session(
        session["session_id"],
        poi_key,
        lang=prefs.language,
        generate_audio=False,
    )
    if result is None:
        return

    poi, narration, _ = result
    body = (
        _format_spot_cards_html(narration.spot_cards, prefs.language)
        if narration.spot_cards
        else f"🏛️ <b>{html.escape(poi.name)}</b>\n\n{html.escape(narration.chat_summary)}"
    )
    lines = [body]
    if poi.source_url:
        label = "Leer más" if prefs.language == "es" else "Read more"
        lines.append(f'\n🔗 <a href="{html.escape(poi.source_url, quote=True)}">{label}</a>')

    await context.bot.send_message(
        chat_id=chat_id,
        text="\n".join(lines)[:4090],
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
    )
    if prefs.audio_mode != "off" and narration.audio_script:
        await context.bot.send_chat_action(chat_id=chat_id, action=ChatAction.RECORD_VOICE)
        audio = await engine.tts.synthesize(narration.audio_script, lang=prefs.language)
        if audio:
            await _send_voice_note(context.bot, chat_id, audio, f"🎧 {poi.name}")


def register_handlers(application: Application, engine: TourismEngine) -> None:
    """Attach all command, location, edited-location, and callback handlers."""
    application.bot_data["engine"] = engine

    application.add_handler(CommandHandler("start", cmd_start))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CommandHandler("lang", cmd_lang))
    application.add_handler(CommandHandler("audio", cmd_audio))
    application.add_handler(CommandHandler("radius", cmd_radius))
    application.add_handler(CommandHandler("explore", cmd_explore))
    application.add_handler(CommandHandler("nearby", cmd_nearby))
    application.add_handler(CommandHandler("map", cmd_map))
    application.add_handler(CommandHandler("status", cmd_status))
    application.add_handler(CommandHandler("reset", cmd_reset))

    # Critical filter separation: static/live start arrives on `message`, live updates on `edited_message`.
    application.add_handler(
        MessageHandler(filters.UpdateType.MESSAGE & filters.LOCATION, on_location)
    )
    application.add_handler(
        MessageHandler(filters.UpdateType.EDITED_MESSAGE & filters.LOCATION, on_edited_location)
    )
    application.add_handler(CallbackQueryHandler(on_callback))


async def configure_bot_commands(application: Application) -> None:
    """Publish Telegram slash-command menu safely (non-fatal if offline)."""
    commands = [
        BotCommand("start", "Start Sightseeing & live walking instructions"),
        BotCommand("explore", "Explore any city or landmark by name"),
        BotCommand("nearby", "Re-check landmarks around your last location"),
        BotCommand("map", "Open live interactive walking map"),
        BotCommand("audio", "Audio mode: walking (auto while moving), always, or off"),
        BotCommand("lang", "Switch narration language (es/en)"),
        BotCommand("radius", "Set block search radius in meters (default 100 m)"),
        BotCommand("status", "Show active session & discovery stats"),
        BotCommand("reset", "Reset seen landmarks for this session"),
        BotCommand("help", "Show command help"),
    ]
    try:
        await application.bot.set_my_commands(commands)
    except Exception as exc:
        logger.warning("Could not register Telegram command menu: %s", exc)
