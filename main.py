import asyncio
import logging
import sys
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.types import BotCommand, BotCommandScopeDefault, BotCommandScopeAllPrivateChats, BotCommandScopeAllGroupChats

from config import BOT_TOKEN
from database import init_db
from bot.handlers import router as bot_router
from bot.admin import router as admin_router
from bot.settings import router as settings_router
from workers.collector import run_collector
from workers.sender import run_sender

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=[
        logging.StreamHandler(sys.stdout)
    ]
)
logger = logging.getLogger("BooruDownloader")

async def supervised_worker(name: str, coro_fn, *args):
    """
    Supervisor wrapper that automatically restarts a background worker
    if it crashes due to an unhandled exception.
    """
    while True:
        try:
            logger.info(f"Worker '{name}' starting...")
            await coro_fn(*args)
            logger.info(f"Worker '{name}' stopped cleanly")
            break
        except asyncio.CancelledError:
            logger.info(f"Worker '{name}' cancelled")
            break
        except Exception as e:
            logger.exception(f"Worker '{name}' crashed: {e}. Restarting in 5s...")
            await asyncio.sleep(5)

async def main():
    if not BOT_TOKEN or BOT_TOKEN == "your_bot_token_here":
        logger.error("BOT_TOKEN is not set in .env")
        return

    # Initialize SQLite database
    logger.info("Initializing database...")
    await init_db()

    # Initialize Bot and Dispatcher with a generous upload timeout (300s) for large videos up to 50 MB
    session = AiohttpSession(timeout=300.0)
    bot = Bot(
        token=BOT_TOKEN,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML)
    )
    dp = Dispatcher()
    dp.include_router(settings_router)
    dp.include_router(admin_router)
    dp.include_router(bot_router)

    # Start workers with supervisor
    collector_task = asyncio.create_task(supervised_worker("Collector", run_collector))
    sender_task = asyncio.create_task(supervised_worker("Sender", run_sender, bot))

    # Commands registration
    try:
        # Default fallback commands
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Start menu"),
                BotCommand(command="help", description="Help"),
            ],
            scope=BotCommandScopeDefault()
        )

        # Private chats scope 
        await bot.set_my_commands(
            [
                BotCommand(command="start", description="Start menu"),
                BotCommand(command="help", description="Help"),
                BotCommand(command="admin", description="Admin panel"),
                BotCommand(command="settings", description="Bot configuration (.env)"),
                BotCommand(command="bl_list", description="Blacklist"),
                BotCommand(command="bl_log", description="Blacklist log & links"),
            ],
            scope=BotCommandScopeAllPrivateChats()
        )

        # Group and Supergroup chats scope
        await bot.set_my_commands(
            [
                BotCommand(command="follow", description="Follow tags in topic"),
                BotCommand(command="unfollow", description="Unfollow tags in topic"),
                BotCommand(command="status", description="Topic status"),
                BotCommand(command="pause", description="Pause checking"),
                BotCommand(command="resume", description="Resume checking"),
                BotCommand(command="help", description="Help"),
                BotCommand(command="admin", description="Admin panel"),
                BotCommand(command="bl_list", description="Blacklist"),
            ],
            scope=BotCommandScopeAllGroupChats()
        )
    except Exception as e:
        logger.warning(f"Could not register bot commands: {e}")

    logger.info("Polling started")
    try:
        await bot.delete_webhook(drop_pending_updates=True)
        await dp.start_polling(bot)
    finally:
        logger.info("Shutting down workers...")
        collector_task.cancel()
        sender_task.cancel()
        await asyncio.gather(collector_task, sender_task, return_exceptions=True)
        await bot.session.close()
        logger.info("Bot stopped")

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("Process terminated by user")
