"""Run the bot locally using Telegram long polling (for quick testing on your PC)."""
import logging

from app.bot.handlers import build_application
from app.db.database import SessionLocal, init_db
from app.db.seed_data import seed_database

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
# Prevent httpx from logging full Telegram Bot API URLs (which contain the bot token).
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpx2").setLevel(logging.WARNING)


def main() -> None:
    init_db()
    with SessionLocal() as db:
        p, pol = seed_database(db)
        logging.info("Database ready (added %s products, %s policies).", p, pol)

    app = build_application()
    logging.info("Starting local Telegram polling...")
    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()
