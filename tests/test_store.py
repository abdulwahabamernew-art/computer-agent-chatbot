"""Automated regression tests for store_tools, admin helpers, pricing, and Telegram limits.

Runs on an isolated temporary SQLite database (never touches Neon PostgreSQL).
Run with either:
    python -m unittest discover -s tests -v
or:
    pytest -v
"""

import os
import tempfile
import unittest

# Configure isolated SQLite DB BEFORE importing app.db.database
_TEST_DB_PATH = tempfile.mktemp(suffix=".db")
os.environ["DATABASE_URL"] = f"sqlite:///{_TEST_DB_PATH}"
os.environ["TELEGRAM_BOT_TOKEN"] = ""

from app.config import settings
from app.db.database import Base, SessionLocal, engine, init_db
from app.db.models import Product
from app.services import store_tools


def setUpModule():
    init_db()


def tearDownModule():
    engine.dispose()
    if os.path.exists(_TEST_DB_PATH):
        os.remove(_TEST_DB_PATH)


class StoreBotTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.drop_all(bind=engine)
        Base.metadata.create_all(bind=engine)
        self.db = SessionLocal()
        self.p1 = Product(
            sku="LAP-TEST-1",
            name="Test Laptop Pro",
            brand="Lenovo",
            category="Laptops",
            price_usd=500.0,
            stock_qty=4,
            is_active=True,
        )
        self.p2 = Product(
            sku="ACC-MOU-M185",
            name="Logitech M185 Mouse",
            brand="Logitech",
            category="Accessories",
            price_usd=14.0,
            stock_qty=10,
            is_active=True,
        )
        self.db.add_all([self.p1, self.p2])
        self.db.commit()
        self.cust = store_tools.get_or_create_customer(self.db, "1001", "Ahmad", "ahmad")
        self.other = store_tools.get_or_create_customer(self.db, "2002", "Salem", "salem")

    def tearDown(self):
        self.db.close()

    def test_cart_order_stock_and_cancel_restore(self):
        add = store_tools.add_to_cart(self.db, self.cust, "LAP-TEST-1", qty=2)
        self.assertTrue(add["ok"])

        order = store_tools.create_order_from_cart(
            self.db, self.cust, "Ahmad Ali", "770123456", "Sanaa"
        )
        self.assertTrue(order["ok"])
        self.assertEqual(order["total_usd"], 1000.0)
        # Remaining stock is 2 (<= 3) -> low stock alert must trigger
        self.assertEqual(len(order["low_stock_alerts"]), 1)
        self.assertEqual(order["low_stock_alerts"][0]["stock_qty"], 2)

        self.db.refresh(self.p1)
        self.assertEqual(self.p1.stock_qty, 2)

        # Cancel restores stock
        cancel = store_tools.update_order_status(self.db, order["order_code"], "cancelled")
        self.assertTrue(cancel["ok"])
        self.db.refresh(self.p1)
        self.assertEqual(self.p1.stock_qty, 4)

    def test_low_stock_alert_hits_zero(self):
        store_tools.add_to_cart(self.db, self.cust, "LAP-TEST-1", qty=4)
        order = store_tools.create_order_from_cart(
            self.db, self.cust, "Ahmad", "770123456", "Sanaa"
        )
        self.assertTrue(order["ok"])
        self.assertEqual(order["low_stock_alerts"][0]["stock_qty"], 0)

    def test_tracking_timeline_and_ownership(self):
        store_tools.add_to_cart(self.db, self.cust, "ACC-MOU-M185", qty=1)
        order = store_tools.create_order_from_cart(
            self.db, self.cust, "Ahmad", "770123456", "Sanaa"
        )
        code = order["order_code"]
        store_tools.update_order_status(self.db, code, "confirmed")
        store_tools.update_order_status(self.db, code, "shipped")
        store_tools.update_order_status(self.db, code, "delivered")

        tracking = store_tools.get_order_tracking(self.db, code, customer=self.cust)
        self.assertTrue(tracking["ok"])
        statuses = [e["status"] for e in tracking["timeline"]]
        self.assertEqual(statuses, ["new", "confirmed", "shipped", "delivered"])

        # Another customer cannot track someone else's order
        denied = store_tools.get_order_tracking(self.db, code, customer=self.other)
        self.assertFalse(denied["ok"])

    def test_csat_feedback_validation(self):
        store_tools.add_to_cart(self.db, self.cust, "ACC-MOU-M185", qty=1)
        order = store_tools.create_order_from_cart(
            self.db, self.cust, "Ahmad", "770123456", "Sanaa"
        )
        code = order["order_code"]

        # Reject before delivery
        early = store_tools.submit_order_feedback(self.db, self.cust, code, 5)
        self.assertFalse(early["ok"])

        store_tools.update_order_status(self.db, code, "delivered")
        # Reject wrong customer
        wrong = store_tools.submit_order_feedback(self.db, self.other, code, 5)
        self.assertFalse(wrong["ok"])
        # Reject out-of-range rating
        bad = store_tools.submit_order_feedback(self.db, self.cust, code, 6)
        self.assertFalse(bad["ok"])
        # Accept valid rating
        ok = store_tools.submit_order_feedback(self.db, self.cust, code, 5)
        self.assertTrue(ok["ok"])

    def test_admin_helpers_products_missed_and_escalations(self):
        created = store_tools.create_product_admin(
            self.db, "cam-new-1", "Dahua Cam", "Dahua", "Cameras", 45.0, 2, 12, "Test"
        )
        self.assertTrue(created["ok"])
        self.assertEqual(created["product"]["sku"], "CAM-NEW-1")

        dup = store_tools.create_product_admin(
            self.db, "CAM-NEW-1", "Dup", "Dahua", "Cameras", 45.0, 2
        )
        self.assertFalse(dup["ok"])

        self.assertEqual(len(store_tools.list_all_products(self.db, q="dahua")), 1)
        self.assertEqual(len(store_tools.list_all_products(self.db, category="Cameras", low_only=True)), 1)
        self.assertEqual(len(store_tools.list_all_products(self.db, category="Networking")), 0)

        toggled = store_tools.update_product_price_stock(self.db, "CAM-NEW-1", is_active=False)
        self.assertTrue(toggled["ok"])
        self.assertFalse(toggled["product"]["is_active"])

        store_tools.log_missed_demand(self.db, "1001", "RTX 5090", "", "not_found")
        self.assertEqual(len(store_tools.list_missed_demand(self.db)), 1)

        esc = store_tools.create_escalation(self.db, self.cust, "Delay", "Order late")
        self.assertTrue(self.cust.handoff_active)
        self.assertEqual(len(store_tools.list_escalations(self.db, status="open")), 1)

        resolved = store_tools.resolve_escalation(self.db, esc["escalation_id"])
        self.assertTrue(resolved["ok"])
        self.db.refresh(self.cust)
        self.assertFalse(self.cust.handoff_active)

        stats = store_tools.get_dashboard_stats(self.db)
        self.assertEqual(stats["missed_demand_count"], 1)
        self.assertEqual(stats["open_escalations"], 0)

    def test_dual_currency_and_callback_data_limits(self):
        from app.bot.handlers import _fmt_price, _suggest_keyboard

        prev_rate = settings.usd_to_yer_rate
        try:
            settings.usd_to_yer_rate = 0
            self.assertEqual(_fmt_price(100.0), "$100.0")
            settings.usd_to_yer_rate = 530
            self.assertIn("53,000", _fmt_price(100.0))
        finally:
            settings.usd_to_yer_rate = prev_rate

        store_tools.add_to_cart(self.db, self.cust, "LAP-TEST-1", qty=1)
        kb = _suggest_keyboard(
            self.cust,
            [store_tools.serialize_product(self.p1), store_tools.serialize_product(self.p2)],
            {"order_code": "ORD-123456"},
        )
        for row in kb.inline_keyboard:
            for btn in row:
                data = btn.callback_data or ""
                self.assertLessEqual(
                    len(data.encode("utf-8")),
                    64,
                    f"callback_data exceeds 64 bytes: {data}",
                )


if __name__ == "__main__":
    unittest.main()
