"""Lifecycle helpers to run python-telegram-bot inside FastAPI's asyncio event loop."""

from __future__ import annotations

import logging

from telegram.ext import Application

from sightseeing.bot.handlers import configure_bot_commands, register_handlers
from sightseeing.config import Settings
from sightseeing.services.engine import TourismEngine

logger = logging.getLogger(__name__)


def build_telegram_application(
    settings: Settings,
    engine: TourismEngine,
) -> Application | None:
    """Create and configure a `python-telegram-bot` Application, or None if unconfigured."""
    if not settings.is_telegram_configured:
        logger.info("TELEGRAM_BOT_TOKEN is unset; running web API & map companion only.")
        return None

    builder = Application.builder().token(settings.telegram_bot_token)
    if settings.telegram_mode == "webhook":
        builder = builder.updater(None)

    application = builder.build()
    register_handlers(application, engine)
    return application


async def start_telegram_bot(application: Application, settings: Settings) -> None:
    """Initialize and start Telegram polling or webhook inside the active event loop."""
    await application.initialize()
    await configure_bot_commands(application)

    if settings.telegram_mode == "webhook":
        webhook_url = f"{settings.public_base_url}/telegram/webhook"
        await application.bot.set_webhook(
            url=webhook_url,
            secret_token=settings.telegram_webhook_secret or None,
            allowed_updates=["message", "edited_message", "callback_query"],
        )
        await application.start()
        logger.info("Telegram bot started in webhook mode at %s", webhook_url)
    else:
        await application.start()
        if application.updater is None:
            raise RuntimeError("Telegram Application updater is unavailable in polling mode.")
        await application.updater.start_polling(
            allowed_updates=["message", "edited_message", "callback_query"],
            drop_pending_updates=True,
        )
        logger.info("Telegram bot started in polling mode.")


async def stop_telegram_bot(application: Application) -> None:
    """Gracefully stop Telegram polling/webhook and shut down resources."""
    try:
        if application.updater is not None and application.updater.running:
            await application.updater.stop()
    except Exception as exc:
        logger.warning("Error stopping Telegram updater: %s", exc)

    try:
        if application.running:
            await application.stop()
    except Exception as exc:
        logger.warning("Error stopping Telegram application: %s", exc)

    try:
        await application.shutdown()
    except Exception as exc:
        logger.warning("Error shutting down Telegram application: %s", exc)
