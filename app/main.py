from collections import OrderedDict
import logging
import os
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.staticfiles import StaticFiles
from telegram import Update

from app.admin_panel import router as admin_router
from app.storefront import router as store_router
from app.bot.handlers import build_application
from app.config import settings
from app.db.database import SessionLocal, init_db
from app.db.seed_data import seed_database

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
# Prevent httpx from logging full Telegram Bot API URLs (which contain the bot token).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

tg_app = None
_seen_update_ids: OrderedDict[int, None] = OrderedDict()
_MAX_SEEN_UPDATES = 2000


@asynccontextmanager
async def lifespan(app: FastAPI):
    global tg_app
    init_db()
    with SessionLocal() as db:
        added_p, added_pol = seed_database(db)
        if added_p or added_pol:
            logger.info("Seeded DB with %s products and %s policies.", added_p, added_pol)

    if settings.telegram_bot_token:
        tg_app = build_application()
        await tg_app.initialize()
        webhook_base_url = os.getenv("WEBHOOK_URL", "").rstrip("/")
        if webhook_base_url:
            webhook_url = f"{webhook_base_url}/webhook"
            await tg_app.bot.set_webhook(
                url=webhook_url,
                secret_token=settings.webhook_secret or None,
                drop_pending_updates=False,
            )
            logger.info("Telegram webhook registered at %s", webhook_url)
        else:
            await tg_app.start()
            if tg_app.updater is not None:
                await tg_app.updater.start_polling()
            logger.info("Telegram bot started with polling.")
    else:
        logger.warning("TELEGRAM_BOT_TOKEN not set; running in API/health-only mode.")

    yield

    if tg_app is not None:
        if tg_app.updater is not None and tg_app.updater.running:
            await tg_app.updater.stop()
        if tg_app.running:
            await tg_app.stop()
        await tg_app.shutdown()


app = FastAPI(title=settings.store_name, lifespan=lifespan)
app.mount("/static", StaticFiles(directory="app/static"), name="static")
app.include_router(admin_router)
app.include_router(store_router)


@app.get("/")
async def root():
    return {"status": "ok", "service": settings.store_name}


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/webhook")
async def telegram_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    x_telegram_bot_api_secret_token: str | None = Header(default=None),
):
    if settings.webhook_secret and x_telegram_bot_api_secret_token != settings.webhook_secret:
        raise HTTPException(status_code=403, detail="Invalid webhook secret")

    if tg_app is None:
        raise HTTPException(status_code=503, detail="Telegram bot is not configured")

    payload = await request.json()
    update_id = payload.get("update_id")
    if isinstance(update_id, int):
        if update_id in _seen_update_ids:
            logger.info("Ignoring duplicate Telegram update_id=%s", update_id)
            return {"ok": True, "duplicate": True}
        _seen_update_ids[update_id] = None
        if len(_seen_update_ids) > _MAX_SEEN_UPDATES:
            _seen_update_ids.popitem(last=False)

    update = Update.de_json(payload, tg_app.bot)
    # Process asynchronously so Telegram gets 200 OK immediately (avoids retries on Render cold starts)
    background_tasks.add_task(tg_app.process_update, update)
    return {"ok": True}
