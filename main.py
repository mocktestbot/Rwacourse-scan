import asyncio
import uvicorn
from config import PORT, BOT_TOKEN
from db import init_db_defaults, import_legacy_mongo_data, log_error
import web_app
import scanner
from bot_app import (
    bot,
    notify_admins,
    send_auto_txt_to_archive,
    update_telegram_live_progress,
    send_nightly_backup_zip,
)
from server_engine import close_shared_session


async def _startup_background_tasks(bot_started: bool):
    await asyncio.sleep(2)
    try:
        imp = await import_legacy_mongo_data("rwa_main")
        if imp.get("imported_part1") or imp.get("imported_part2"):
            scanner.console_log(f"📥 Unified Old DBs: P1={imp['imported_part1']}, P2={imp['imported_part2']}")
    except Exception as e:
        scanner.console_log(f"Legacy import warning: {e}")

    await scanner.background_maintenance_loop(notify_admins if bot_started else None)


async def run_all():
    try:
        await init_db_defaults()
        scanner.console_log("Database initialized (v5 Ultra Pro Max).")
    except Exception as e:
        scanner.console_log(f"DB init warning: {e}")

    web_app.BOT_NOTIFY_FN = notify_admins
    bot_started = False
    if BOT_TOKEN and "your_bot_token" not in BOT_TOKEN:
        try:
            await bot.start()
            bot_started = True
            scanner.BOT_AUTO_TXT_CB = send_auto_txt_to_archive
            scanner.BOT_PROGRESS_CB = update_telegram_live_progress
            scanner.BOT_BACKUP_CB = send_nightly_backup_zip
            scanner.console_log("Telegram Bot connected (Auto-TXT, Live Progress, Inline Search ACTIVE).")
        except Exception as e:
            await log_error("BOT", f"Bot startup warning: {e}")
            scanner.console_log(f"Bot startup warning: {e}")

    asyncio.create_task(_startup_background_tasks(bot_started))

    config = uvicorn.Config(web_app.app, host="0.0.0.0", port=PORT, log_level="info")
    server = uvicorn.Server(config)
    try:
        await server.serve()
    finally:
        await close_shared_session()
        if bot_started:
            await bot.stop()


if __name__ == "__main__":
    asyncio.run(run_all())
