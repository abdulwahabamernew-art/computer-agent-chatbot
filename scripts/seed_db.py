from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.db.database import SessionLocal, init_db
from app.db.seed_data import seed_database


def main():
    init_db()
    with SessionLocal() as db:
        p, pol = seed_database(db)
        print(f"✅ Database ready. Added {p} new products and {pol} new policies.")


if __name__ == "__main__":
    main()
