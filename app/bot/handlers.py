import asyncio
from collections import deque
import json
import logging
import time
from uuid import uuid4
from io import BytesIO
from telegram import (
    BotCommand,
    InputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    ReplyKeyboardRemove,
    Update,
)
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)
from openpyxl import Workbook
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import func, or_

from app.ai.agent import agent, clear_conversation_history
from app.config import settings
from app.db.database import SessionLocal
from app.db.models import Customer, MissedDemand, Order, Product
from app.services import store_tools
from app.services.inventory_sync import (
    MAX_FILE_BYTES,
    TEMPLATE_COLUMNS,
    InventoryImportError,
    import_products_with_batch,
    parse_inventory_file,
    preview_inventory_details,
    undo_import_batch,
)

logger = logging.getLogger(__name__)


# ---------- Phase 1: persistent bottom tabs (Reply Keyboard) ----------
# These button labels arrive as normal text messages. They must match EXACTLY
# (after strip) in handle_text_message, where they are handled BEFORE the AI
# agent so navigation is instant and free. Keep labels short (Telegram wraps
# long labels awkwardly) and never reuse a label for two different actions.

TAB_LAPTOPS = "💻 لابتوبات"
TAB_NETWORK = "🌐 شبكات وإنترنت"
TAB_CAMERAS = "📹 كاميرات مراقبة"
TAB_COMPONENTS = "🧩 تجميعات وقطع"
TAB_ACCESSORIES = "🎧 إكسسوارات وكابلات"
TAB_CART = "🛒 سلتي"
TAB_ORDERS = "📦 طلباتي"
TAB_BEST = "🏆 الأكثر مبيعاً"
TAB_BUNDLES = "🎁 الباقات والعروض"
TAB_OFFERS = "🔥 عروض اليوم"
TAB_HELP = "❓ مساعدة وأسئلة شائعة"
TAB_HUMAN = "👨‍💼 تحدث مع موظف"
TAB_WEB = "🌐 متجر الويب"
TAB_WIZARD = "🧭 ساعدني أختار جهاز"
TAB_HIDE = "🔽 إخفاء التبويبات"
TAB_BACK = "🔙 رجوع للقائمة"

# Tab label -> catalog search mapping (category/subcategory keywords, same
# mechanism as the inline category buttons: category ilike on either field).
TAB_CATEGORIES = {
    TAB_LAPTOPS: "Laptops",
    TAB_NETWORK: "Networking",
    TAB_CAMERAS: "Cameras",
    TAB_COMPONENTS: "Components",
    TAB_ACCESSORIES: "Accessories",
}


def _tabs_keyboard() -> ReplyKeyboardMarkup:
    """Persistent bottom tabs shown under the chat input at all times."""
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(TAB_LAPTOPS), KeyboardButton(TAB_NETWORK)],
            [KeyboardButton(TAB_CAMERAS), KeyboardButton(TAB_COMPONENTS)],
            [KeyboardButton(TAB_ACCESSORIES), KeyboardButton(TAB_CART)],
            [KeyboardButton(TAB_ORDERS), KeyboardButton(TAB_BEST)],
            [KeyboardButton(TAB_BUNDLES), KeyboardButton(TAB_OFFERS)],
            [KeyboardButton(TAB_HELP), KeyboardButton(TAB_HUMAN)],
            [KeyboardButton(TAB_WEB), KeyboardButton(TAB_WIZARD)],
            [KeyboardButton(TAB_BACK), KeyboardButton(TAB_HIDE)],
        ],
        resize_keyboard=True,
        is_persistent=False,
    )


# Telegram native command menu (the "/" button / menu button). Descriptions
# are shown to customers before they type anything.
BOT_COMMANDS = [
    BotCommand("start", "🏠 القائمة الرئيسية والأقسام"),
    BotCommand("best", "🏆 الأكثر مبيعاً"),
    BotCommand("bundles", "🎁 الباقات الجاهزة"),
    BotCommand("offers", "🔥 عروض اليوم"),
    BotCommand("cart", "🛒 عرض سلة التسوق"),
    BotCommand("orders", "📦 طلباتي وتتبعها"),
    BotCommand("web", "🌐 فتح متجر الويب بحسابي"),
    BotCommand("wizard", "🧭 ساعدني أختار جهاز"),
    BotCommand("faq", "❓ الأسئلة الشائعة والسياسات"),
    BotCommand("help", "ℹ️ المساعدة"),
    BotCommand("clear", "🧹 محادثة جديدة"),
    BotCommand("resume", "🤖 إعادة تفعيل المساعد الذكي"),
    BotCommand("tabs", "⌨️ إظهار التبويبات السفلية"),
]


async def _register_bot_commands(application: Application) -> None:
    """Publish the official command menu. Failure is non-fatal (e.g. offline)."""
    try:
        await application.bot.set_my_commands(BOT_COMMANDS)
        logger.info("Registered %s Telegram bot commands.", len(BOT_COMMANDS))
    except Exception as exc:
        logger.warning("Failed to register bot commands (non-fatal): %s", exc)


# ---------- Phase 2: contextual suggestions + back-to-menu button ----------
# After every bot reply we attach smart suggestion buttons (inline) built
# from the products shown, the cart state, and the conversation context.
# Tapping one sends a follow-up prompt (as if the customer typed it), so the
# funnel continues with one tap: cheapest / strongest / alternative /
# complementary piece / checkout. Every message also gets a
# "back to main menu" inline button (action:menu) that re-opens the tabs.

MENU_BUTTON = InlineKeyboardButton("🏠 القائمة الرئيسية", callback_data="action:menu")
SUGGEST_PREFIX = "💡 اقتراح: "


def _menu_keyboard() -> InlineKeyboardMarkup:
    """Single back-to-main-menu inline button."""
    return InlineKeyboardMarkup([[MENU_BUTTON]])


def _append_menu_row(kb: InlineKeyboardMarkup | None) -> InlineKeyboardMarkup:
    """Return a keyboard that always ends with the main-menu button."""
    rows = [list(row) for row in (kb.inline_keyboard if kb else [])]
    rows.append([MENU_BUTTON])
    return InlineKeyboardMarkup(rows)


def _suggest_keyboard(
    customer,
    suggested_skus: list[dict],
    created_order: dict | None = None,
) -> InlineKeyboardMarkup:
    """Build post-reply suggestions: product actions + smart follow-ups + menu.

    Rules (all data-driven, no invented products/prices):
    - Product suggestions keep their add-to-cart buttons (first product).
    - With >=2 products: cheapest and strongest (max price) follow-ups.
    - With 1 product: cheaper alternative + complementary piece (from the
      category's cross-sell map, verified in stock).
    - Non-empty cart: checkout suggestion. Created order: track suggestion.
    - Always ends with the main-menu button.
    """
    rows: list[list[InlineKeyboardButton]] = []

    def _suggest_row(label: str, code: str) -> None:
        # Telegram callback_data is limited to 64 BYTES, so the button only
        # carries a short code (kind[:sku]); the full Arabic prompt that is
        # sent to the agent is rebuilt in handle_callback.
        rows.append([
            InlineKeyboardButton(
                f"{SUGGEST_PREFIX}{label}",
                callback_data=f"sug:{code}",
            )
        ])

    products = [p for p in (suggested_skus or []) if p.get("sku")]
    if products:
        first = products[0]
        rows.append([
            InlineKeyboardButton(
                f"➕ أضف للسلة: {first['name'][:24]} (${first['price_usd']})",
                callback_data=f"add:{first['sku']}",
            )
        ])
        if len(products) >= 2:
            cheapest = min(products, key=lambda p: p["price_usd"])
            strongest = max(products, key=lambda p: p["price_usd"])
            _suggest_row(
                f"الأرخص: {cheapest['name'][:24]} (${cheapest['price_usd']})",
                f"cheap:{cheapest['sku']}",
            )
            if strongest["sku"] != cheapest["sku"]:
                _suggest_row(
                    f"الأقوى: {strongest['name'][:24]} (${strongest['price_usd']})",
                    f"strong:{strongest['sku']}",
                )
            _suggest_row("قارن بينها", "compare")
        else:
            p0 = products[0]
            _suggest_row(
                "بديل أرخص",
                f"cheaper:{p0['sku']}",
            )
            comp = _complementary_suggestion(customer, p0)
            if comp:
                rows.append([
                    InlineKeyboardButton(
                        f"{SUGGEST_PREFIX}أضف قطعة مكمّلة: {comp['name'][:24]} (${comp['price_usd']})",
                        callback_data=f"add:{comp['sku']}",
                    )
                ])

    if created_order:
        code = created_order.get("order_code", "")
        rows.append([
            InlineKeyboardButton("📦 تتبع طلبي الآن", callback_data=f"track:{code}"),
            InlineKeyboardButton("🛒 متابعة التسوق", callback_data="action:best"),
        ])
    else:
        with SessionLocal() as db:
            cart = store_tools.view_cart(db, customer)
        if cart.get("items"):
            rows.append([
                InlineKeyboardButton(
                    f"🛒 إتمام الطلب (${cart['total_usd']})",
                    callback_data="action:checkout_hint",
                ),
                InlineKeyboardButton("🛒 عرض السلة", callback_data="action:cart"),
            ])

    rows.append([
        InlineKeyboardButton("🏆 الأكثر مبيعاً", callback_data="action:best"),
        InlineKeyboardButton("🎁 الباقات", callback_data="action:bundles"),
    ])
    rows.append([MENU_BUTTON])
    return InlineKeyboardMarkup(rows)


# Cross-sell map by product category keyword -> complementary product keywords.
_CROSS_SELL = [
    (("laptop", "thinkpad", "vivobook", "latitude", "elitebook", "probook", "aspire", "ideapad", "legion", "tuf", "cyborg", "loq"), ["ACC-LOG-M185", "ACC-BAG-156", "ACC-UPS-650VA"]),
    (("router", "mr400", "mr100", "mr600", "mr6400", "wr840n", "ax12", "ax73", "kt", "giga"), ["ACC-UPS-650VA", "NET-CAB-CAT6-Q", "NET-ACC-PATCH5M"]),
    (("camera", "dahua", "hikvision", "unv", "cctv"), ["NET-TPL-SG108PE", "NET-CAB-CAT6-Q", "CAM-DAH-XVR8CH"]),
    (("monitor", "شاشة"), ["ACC-LOG-M185", "ACC-ANK-HUB7"]),
    (("gpu", "rtx"), ["PSU-COR-650", "SSD-SAM-970-1TB"]),
]


def _complementary_suggestion(customer, product: dict) -> dict | None:
    """First in-stock complementary product for a single suggested product."""
    text = f"{product.get('name', '')} {product.get('sku', '')}".lower()
    wanted: list[str] = []
    for keywords, skus in _CROSS_SELL:
        if any(k in text for k in keywords):
            wanted = skus
            break
    if not wanted:
        return None
    with SessionLocal() as db:
        cart_skus = {i["sku"] for i in store_tools.view_cart(db, customer)["items"]}
        for sku in wanted:
            if sku == product.get("sku") or sku in cart_skus:
                continue
            p = store_tools.get_product_by_sku(db, sku)
            if p and p.get("in_stock"):
                return p
    return None


def _fmt_price(amount_usd: float) -> str:
    """Format USD price, optionally appending approximate YER when USD_TO_YER_RATE > 0."""
    rate = settings.usd_to_yer_rate
    if rate and rate > 0:
        yer = int(round(amount_usd * rate))
        return f"${amount_usd} (≈ {yer:,} ر.ي)"
    return f"${amount_usd}"


def _format_cart_text(cart: dict) -> str:
    if not cart["items"]:
        return "🛒 سلتك فارغة حاليًا.\nيمكنك تصفح المنتجات أو سؤال البوت عمّا تحتاجه."
    lines = ["🛒 محتويات سلتك الحالية:"]
    for item in cart["items"]:
        lines.append(
            f"• {item['name']} (`{item['sku']}`)\n"
            f"  الكمية: {item['qty']} × ${item['unit_price_usd']} = {_fmt_price(item['subtotal_usd'])}"
        )
    lines.append(f"\n💰 **الإجمالي:** {_fmt_price(cart['total_usd'])}")
    lines.append("\nلإتمام الطلب، أرسل لي رسالة تتضمن: **الاسم الكامل، رقم الهاتف، والمدينة**.")
    return "\n".join(lines)


def _format_orders_text(orders: list[dict]) -> str:
    if not orders:
        return "📦 لا توجد طلبات بعد.\nتصفح المنتجات أو اسألني عمّا تحتاجه، وسأساعدك في إنشاء طلبك الأول."
    lines = ["📦 **طلباتي الأخيرة:**", ""]
    for o in orders:
        lines.append(f"• **{o['order_code']}** — {o['status_ar']}")
        lines.append(f"  💰 الإجمالي: {_fmt_price(o['total_usd'])} | 🏙 المدينة: {o['city']} | 🧩 القطع: {o['item_count']}")
    lines.append("\nلتتبع طلب محدد، أرسل رقمه مثل: ORD-XXXXXX")
    return "\n".join(lines)


def _format_tracking_text(t: dict) -> str:
    lines = [f"🚚 **تتبع الطلب {t['order_code']}**", f"الحالة الحالية: **{t['status_ar']}**", ""]
    lines.append("🕓 **سجل التتبع:**")
    for e in t["timeline"]:
        when = (e["at"] or "")[:16].replace("T", " ")
        lines.append(f"• {e['status_ar']}" + (f" — {when}" if when else "") + (f" ({e['note']})" if e["note"] and e["note"] != e["status_ar"] else ""))
    lines.append("")
    lines.append("🧩 **محتويات الطلب:**")
    for it in t["items"]:
        lines.append(f"• {it['name']} ({it['sku']}) × {it['qty']} = ${round(it['qty'] * it['unit_price_usd'], 2)}")
    lines.append(f"\n💰 **الإجمالي:** {_fmt_price(t['total_usd'])}")
    return "\n".join(lines)

def _availability_label(stock_qty: int | None) -> str:
    """Customer-safe availability label (never exposes exact inventory counts)."""
    if stock_qty is None:
        return ""
    if stock_qty <= 0:
        return "غير متوفر حالياً"
    if stock_qty <= 3:
        return "كمية محدودة"
    return "متوفر"


def _format_product_line(p: dict, rank: int | None = None) -> str:
    medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank or 0, "•")
    stock = _availability_label(p.get("stock_qty"))
    return f"{medal} **{p['name']}** (`{p['sku']}`)\n   💲 {_fmt_price(p['price_usd'])}" + (f" | {stock}" if stock else "")


def _format_best_sellers(products: list[dict]) -> str:
    lines = ["🏆 **الأكثر مبيعاً في متجرنا:**", ""]
    for i, p in enumerate(products, 1):
        lines.append(_format_product_line(p, i))
    lines.append("\nاضغط «أضف للسلة» أسفل أي منتج، أو اسألني عن تفاصيله.")
    return "\n".join(lines)


def _format_bundles(bundles: list[dict]) -> str:
    lines = ["🎁 **باقات جاهزة بتوفير الوقت والجهد:**", ""]
    for b in bundles:
        lines.append(f"🧩 **{b['name']}** — {_fmt_price(b['total_usd'])}")
        lines.append(f"   {b['note']}")
        for it in b["items"]:
            lines.append(f"   • {it['name']} (${it['price_usd']})")
        if not b["complete"]:
            lines.append("   ⚠️ بعض القطع غير متوفرة حالياً — اسألني عن البديل.")
        lines.append("")
    lines.append("لإضافة باقة كاملة للسلة، أرسل لي: «أضف باقة <اسمها>»")
    return "\n".join(lines)


def _format_offers(data: dict) -> str:
    lines = ["🔥 **عروض وتنبيهات المخزون:**", ""]
    if data.get("low_stock"):
        lines.append("⏳ **قطع قاربت على النفاد — احجز قطعتك الآن:**")
        for p in data["low_stock"]:
            lines.append(f"• **{p['name']}** (`{p['sku']}`) — ${p['price_usd']} | كمية محدودة")
        lines.append("")
    if data.get("best_sellers"):
        lines.append("⭐ **الأكثر طلباً هذا الموسم:**")
        for p in data["best_sellers"]:
            lines.append(f"• {p['name']} — ${p['price_usd']}")
    return "\n".join(lines)


# ---------- P0: customer order notifications, invoice, CSAT, admin summary ----------

ORDER_STATUS_EMOJI = {
    "new": "🆕",
    "confirmed": "✅",
    "shipped": "🚚",
    "delivered": "📬",
    "cancelled": "❌",
}

ORDER_STATUS_CUSTOMER_TEXT = {
    "new": "استلمنا طلبك بنجاح، وسنبدأ بتجهيزه بعد مراجعته.",
    "confirmed": "تم تأكيد طلبك وهو الآن قيد التجهيز.",
    "shipped": "تم شحن طلبك وهو في الطريق إليك الآن.",
    "delivered": "تم توصيل طلبك بنجاح. شكراً لثقتك بمتجر عالم الحاسوب!",
    "cancelled": "تم إلغاء طلبك. إذا كان هذا خطأ، تواصل معنا وسنساعدك.",
}


def _format_order_invoice(order: dict) -> str:
    """Professional order receipt sent to the customer right after checkout."""
    lines = [
        f"🧾 **تم إنشاء طلبك بنجاح!**",
        "",
        f"🔢 رقم الطلب: **{order['order_code']}**",
        f"👤 الاسم: {order['customer_name']}",
        f"📞 الهاتف: {order['phone']}",
        f"🏙 المدينة: {order['city']}",
        "",
        "🧩 **محتويات الطلب:**",
    ]
    for it in order["items"]:
        lines.append(
            f"• {it['name']} ({it['sku']}) × {it['qty']} = ${round(it['qty'] * it['unit_price_usd'], 2)}"
        )
    lines.append(f"\n💰 **الإجمالي:** {_fmt_price(order['total_usd'])}")
    lines.append("📌 **الحالة:** جديد - بانتظار التأكيد")
    lines.append("\nسنعلمك فور تأكيد الطلب وشحنه. لتتبع طلبك لاحقاً أرسل:")
    lines.append(f"`/orders {order['order_code']}`")
    return "\n".join(lines)


def _feedback_keyboard(order_code: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("⭐", callback_data=f"rate:{order_code}:1"),
            InlineKeyboardButton("⭐⭐", callback_data=f"rate:{order_code}:2"),
            InlineKeyboardButton("⭐⭐⭐", callback_data=f"rate:{order_code}:3"),
            InlineKeyboardButton("⭐⭐⭐⭐", callback_data=f"rate:{order_code}:4"),
            InlineKeyboardButton("⭐⭐⭐⭐⭐", callback_data=f"rate:{order_code}:5"),
        ]
    ])


def _format_customer_summary_for_admin(summary: dict) -> str:
    lines = [
        f"👤 **ملخص العميل**",
        f"الاسم: {summary['full_name'] or '-'} (@{summary['username']})",
        f"الهاتف: {summary['phone'] or '-'} | المدينة: {summary['city'] or '-'}",
        f"📦 طلبات سابقة (آخر {summary['orders_count']}): مجموع ${summary['total_spent_usd']}",
    ]
    for o in summary["orders"]:
        lines.append(f"• {o['order_code']} — {o['status_ar']} (${o['total_usd']})")
    if summary["recent_messages"]:
        lines.append("\n💬 آخر رسائل المحادثة:")
        for m in summary["recent_messages"]:
            who = "العميل" if m["role"] == "user" else "البوت"
            lines.append(f"[{who}] {m['text'][:150]}")
    return "\n".join(lines)


async def send_customer_status_message(bot, order_code: str, new_status: str) -> None:
    """Send the customer a Telegram message when their order status changes (P0-1).

    Shared by the Telegram admin buttons and the web admin panel.
    """
    with SessionLocal() as db:
        order = db.query(Order).filter(Order.order_code == order_code).first()
        if not order:
            return
        cust = db.query(Customer).filter(Customer.id == order.customer_id).first()
        if not cust:
            return
        chat_id = cust.telegram_user_id
        total = order.total_usd
    emoji = ORDER_STATUS_EMOJI.get(new_status, "📦")
    status_ar = store_tools.ORDER_STATUS_AR.get(new_status, new_status)
    text = (
        f"{emoji} **تحديث طلبك {order_code}**\n\n"
        f"الحالة: **{status_ar}**\n"
        f"{ORDER_STATUS_CUSTOMER_TEXT.get(new_status, '')}\n\n"
        f"💰 الإجمالي: ${total}\n"
        f"لتتبع طلبك أرسل: `/orders {order_code}`"
    )
    try:
        markup = _feedback_keyboard(order_code) if new_status == "delivered" else None
        await bot.send_message(chat_id=chat_id, text=text, parse_mode="Markdown", reply_markup=markup)
    except Exception as exc:
        logger.warning("Failed to notify customer %s about order %s: %s", chat_id, order_code, exc)


async def _notify_customer_order_status(context: ContextTypes.DEFAULT_TYPE, order_code: str, new_status: str) -> None:
    await send_customer_status_message(context.bot, order_code, new_status)

def _category_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💻 لابتوبات", callback_data="cat:Laptops"),
            InlineKeyboardButton("🧩 قطع تجميع", callback_data="cat:Components"),
        ],
        [
            InlineKeyboardButton("🌐 شبكات", callback_data="cat:Networking"),
            InlineKeyboardButton("🖥 شاشات", callback_data="cat:Monitors"),
        ],
        [
            InlineKeyboardButton("🎧 إكسسوارات", callback_data="cat:Accessories"),
            InlineKeyboardButton("🛒 عرض السلة", callback_data="action:cart"),
        ],
        [
            InlineKeyboardButton("📹 كاميرات مراقبة", callback_data="cat:Cameras"),
            InlineKeyboardButton("🔌 كابلات وسويتشات", callback_data="cat:Cable"),
        ],
        [
InlineKeyboardButton("🏆 الأكثر مبيعاً", callback_data="action:best"),
            InlineKeyboardButton("🎁 الباقات والعروض", callback_data="action:bundles"),
        ],
        [
            InlineKeyboardButton("🔥 عروض اليوم", callback_data="action:offers"),
            InlineKeyboardButton("📦 طلباتي", callback_data="action:orders"),
        ],
        [
            InlineKeyboardButton("🧭 ساعدني أختار جهاز", callback_data="wiz:start"),
            InlineKeyboardButton("❓ أسئلة شائعة", callback_data="faq:menu"),
        ],
        [
            InlineKeyboardButton("🌐 متجر الويب", callback_data="action:web"),
            InlineKeyboardButton("👨‍💼 تواصل مع موظف", callback_data="action:human"),
        ],
    ])


def _product_actions_keyboard(products: list[dict]) -> InlineKeyboardMarkup | None:
    if not products:
        return None
    rows = []
    for p in products[:3]:
        short_name = p["name"][:24]
        rows.append([
            InlineKeyboardButton(
                f"➕ أضف للسلة: {short_name} (${p['price_usd']})",
                callback_data=f"add:{p['sku']}",
            )
        ])
    rows.append([
        InlineKeyboardButton("🛒 عرض السلة", callback_data="action:cart"),
        InlineKeyboardButton("👨‍💼 موظف بشري", callback_data="action:human"),
    ])
    return InlineKeyboardMarkup(rows)


async def _notify_admin(context: ContextTypes.DEFAULT_TYPE, text: str, reply_markup=None) -> None:
    if not settings.admin_chat_id:
        return
    try:
        await context.bot.send_message(
            chat_id=settings.admin_chat_id,
            text=text,
            reply_markup=reply_markup,
        )
    except Exception as exc:
        logger.warning("Failed to send admin notification: %s", exc)


def _faq_keyboard() -> InlineKeyboardMarkup:
    return _append_menu_row(InlineKeyboardMarkup([
        [
            InlineKeyboardButton("🛡 الضمان", callback_data="faq:warranty"),
            InlineKeyboardButton("🚚 التوصيل", callback_data="faq:shipping"),
        ],
        [
            InlineKeyboardButton("💳 الدفع", callback_data="faq:payment"),
            InlineKeyboardButton("🔁 الاستبدال", callback_data="faq:returns"),
        ],
        [
            InlineKeyboardButton("🏢 طلبات الشركات", callback_data="faq:b2b"),
        ],
    ]))


async def cmd_faq(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "❓ **الأسئلة الشائعة والسياسات**\n\nاختر الموضوع لعرض السياسة الرسمية فوراً:",
        parse_mode="Markdown",
        reply_markup=_faq_keyboard(),
    )


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    reminder_lines: list[str] = []
    quick_buttons: list[list[InlineKeyboardButton]] = []
    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")
        cart = store_tools.view_cart(db, customer)
        orders_res = store_tools.list_customer_orders(db, customer, limit=3)

        if cart.get("items"):
            reminder_lines.append(
                f"🛒 لديك **{len(cart['items'])}** منتج في سلتك بإجمالي **{_fmt_price(cart['total_usd'])}**."
            )
            quick_buttons.append([InlineKeyboardButton("🛒 إكمال سلتي", callback_data="action:cart")])

        open_orders = [
            o for o in orders_res.get("orders", [])
            if o.get("status") in ("new", "confirmed", "shipped")
        ]
        if open_orders:
            latest = open_orders[0]
            reminder_lines.append(
                f"📦 آخر طلب مفتوح: **`{latest['order_code']}`** — {latest['status_ar']}"
            )
            quick_buttons.append([
                InlineKeyboardButton(f"📍 تتبع {latest['order_code']}", callback_data=f"track:{latest['order_code']}")
            ])

    welcome = (
        f"أهلًا بك في **{settings.store_name}**! 💻🌐\n\n"
        "يمكنني مساعدتك في:\n"
        "• البحث عن لابتوبات، قطع تجميع، شبكات، شاشات وإكسسوارات.\n"
        "• ترشيح جهاز أو باقة حسب **استخدامك وميزانيتك** (أو عبر `/wizard`).\n"
        "• **فحص التوافق** بين القطع (CPU / Motherboard / RAM / PSU / PoE).\n"
        "• إضافة المنتجات للسلة وتأكيد طلبك مباشرة.\n\n"
        "🏆 الأكثر مبيعاً هذا الموسم: راوترات TP-Link وكاميرات Dahua ولابتوبات الدراسة.\n"
        "🎁 جرّب الباقات الجاهزة: إنترنت منزلي، كاميرات محلات، تجميعة ألعاب، باقة الطالب.\n\n"
        "👇 استخدم **التبويبات السفلية الثابتة** أسفل الشاشة للتنقل بين الأقسام بنقرة واحدة،\n"
        "أو اكتب سؤالك مباشرة — أفهم اللهجات العربية والمصطلحات التقنية.\n"
        "مثال: «أريد لابتوب للبرمجة بميزانية 800$» أو «أضف باقة الإنترنت المنزلي»"
    )
    if reminder_lines:
        welcome = "👋 **أهلاً بعودتك!**\n" + "\n".join(reminder_lines) + "\n\n" + welcome

    await update.message.reply_text(welcome, reply_markup=_tabs_keyboard(), parse_mode="Markdown")
    if quick_buttons:
        quick_buttons.append([
            InlineKeyboardButton("🧭 ساعدني أختار جهاز", callback_data="wiz:start"),
            InlineKeyboardButton("❓ أسئلة شائعة", callback_data="faq:menu"),
        ])
        await update.message.reply_text(
            "⚡ **وصول سريع:**",
            parse_mode="Markdown",
            reply_markup=_append_menu_row(InlineKeyboardMarkup(quick_buttons)),
        )


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "❓ **كيف تستخدم المتجر؟**\n\n"
        "👇 **التبويبات السفلية** (أسفل الشاشة) تنقلك بنقرة واحدة:\n"
        "💻 لابتوبات | 🌐 شبكات وإنترنت | 📹 كاميرات مراقبة\n"
        "🧩 تجميعات وقطع | 🎧 إكسسوارات وكابلات | 🛒 سلتي | 📦 طلباتي\n\n"
        "**الأوامر** (اضغط زر / أسفل المحادثة):\n"
        "/start - القائمة الرئيسية\n"
        "/best - الأكثر مبيعاً\n"
        "/bundles - الباقات الجاهزة\n"
        "/offers - عروض اليوم\n"
        "/cart - عرض السلة\n"
        "/orders - طلباتي وتتبعها (أو /orders ORD-XXXXXX)\n"
        "/clear - محادثة جديدة\n"
        "/resume - إعادة تفعيل المساعد الذكي\n\n"
        "**أسئلة شائعة:**\n"
        "• الضمان: تُحدَّد شروط الفحص والضمان حسب نوع وحالة المنتج عند الطلب.\n"
        "• التوصيل: داخل المدينة خلال 24 ساعة، وبين المدن 2-4 أيام عمل.\n"
        "• الدفع: عند الاستلام داخل المدينة، أو تحويل مسبق لبقية المدن.\n"
        "• الاستبدال: خلال 7 أيام بحالة المنتج الأصلية.\n\n"
        "💬 أو اكتب سؤالك بحرية، مثال: *أريد راوتر Wi-Fi 6 مع سويتش PoE لكاميرات المراقبة*."
    )
    await update.message.reply_text(text, reply_markup=_tabs_keyboard(), parse_mode="Markdown")


async def cmd_cart(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")
        cart = store_tools.view_cart(db, customer)

    buttons = []
    for item in cart["items"]:
        buttons.append([
            InlineKeyboardButton(f"❌ إزالة {item['name'][:20]}", callback_data=f"rm:{item['sku']}")
        ])
    if cart["items"]:
        buttons.append([InlineKeyboardButton("🗑 تفريغ السلة", callback_data="action:clear_cart")])

    await update.message.reply_text(
        _format_cart_text(cart),
        reply_markup=_append_menu_row(InlineKeyboardMarkup(buttons)) if buttons else _tabs_keyboard(),
        parse_mode="Markdown",
    )


async def cmd_orders(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    arg = (context.args[0] if context.args else "").strip()
    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")
        if arg:
            t = store_tools.get_order_tracking(db, arg, customer=customer)
            text = _format_tracking_text(t) if t.get("ok") else f"⚠️ {t.get('error', 'لم يتم العثور على الطلب.')}"
        else:
            res = store_tools.list_customer_orders(db, customer)
            text = _format_orders_text(res["orders"])
    await update.message.reply_text(text, reply_markup=_menu_keyboard(), parse_mode="Markdown")

async def cmd_best(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    with SessionLocal() as db:
        res = store_tools.get_best_sellers(db)
    await update.message.reply_text(_format_best_sellers(res["products"]), reply_markup=_append_menu_row(_product_actions_keyboard(res["products"])), parse_mode="Markdown")


async def cmd_bundles(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    with SessionLocal() as db:
        res = store_tools.get_bundles(db)
    await update.message.reply_text(_format_bundles(res["bundles"]), reply_markup=_menu_keyboard(), parse_mode="Markdown")


async def cmd_offers(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    with SessionLocal() as db:
        res = store_tools.get_offers(db)
    kb_products = (res.get("low_stock") or [])[:3]
    await update.message.reply_text(_format_offers(res), reply_markup=_append_menu_row(_product_actions_keyboard(kb_products)), parse_mode="Markdown")

async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")
        clear_conversation_history(db, customer)
        customer.handoff_active = False
        db.commit()
    await update.message.reply_text("✅ تم مسح سجل المحادثة. يمكنك بدء سؤال جديد الآن!", reply_markup=_menu_keyboard())


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")
        customer.handoff_active = False
        db.commit()
    await update.message.reply_text("✅ تم إعادة تفعيل المساعد الذكي. كيف أساعدك؟", reply_markup=_menu_keyboard())


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user = query.from_user

    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")

        if data == "action:menu":
            # Phase 2: back-to-main-menu button present on (almost) every reply.
            await query.message.reply_text(
                "🏠 **القائمة الرئيسية**\nاختر قسماً من الأزرار التالية أو من التبويبات السفلية 👇",
                reply_markup=_append_menu_row(_category_keyboard()),
                parse_mode="Markdown",
            )
            return

        if data.startswith("track:"):
            # Phase 2: "track my order now" button right after checkout.
            order_code = data.split(":", 1)[1]
            t = store_tools.get_order_tracking(db, order_code, customer=customer)
            if t.get("ok"):
                await query.message.reply_text(_format_tracking_text(t), reply_markup=_menu_keyboard(), parse_mode="Markdown")
            else:
                await query.message.reply_text(f"⚠️ {t.get('error', 'لم يتم العثور على الطلب.')}", reply_markup=_menu_keyboard())
            return

        if data == "action:show_tabs":
            await query.message.reply_text(
                "⌨️ تم إظهار التبويبات السفلية. يمكنك إخفاؤها في أي وقت بالضغط على «🔽 إخفاء التبويبات».",
                reply_markup=_tabs_keyboard(),
            )
            return

        if data == "action:checkout_hint":
            # Phase 2 + returning-customer quick checkout: offer one-tap order when phone & city exist.
            btns = []
            extra = ""
            if customer.phone and customer.city and customer.full_name:
                extra = (
                    f"\n\n⚡ لديك بيانات محفوظة:\n"
                    f"👤 {customer.full_name} | 📞 {customer.phone} | 🏙 {customer.city}\n"
                    "يمكنك تأكيد الطلب مباشرة بالزر أدناه:"
                )
                btns.append([InlineKeyboardButton("⚡ تأكيد ببياناتي السابقة", callback_data="action:quick_checkout")])
            btns.append([InlineKeyboardButton("🛒 عرض السلة", callback_data="action:cart")])
            await query.message.reply_text(
                "🛒 لإتمام الطلب أرسل لي رسالة واحدة تتضمن:\n"
                "**الاسم الكامل، رقم الهاتف، والمدينة**\n"
                "مثال: أحمد محمد، 770123456، صنعاء" + extra,
                reply_markup=_append_menu_row(InlineKeyboardMarkup(btns)),
                parse_mode="Markdown",
            )
            return

        if data == "action:quick_checkout":
            if not (customer.full_name and customer.phone and customer.city):
                await query.message.reply_text(
                    "يرجى إرسال الاسم الكامل، رقم الهاتف، والمدينة لإتمام الطلب.",
                    reply_markup=_menu_keyboard(),
                )
                return
            res = store_tools.create_order_from_cart(
                db, customer, customer.full_name, customer.phone, customer.city
            )
            if not res.get("ok"):
                await query.message.reply_text(f"⚠️ {res.get('error', 'تعذر إنشاء الطلب.')}", reply_markup=_menu_keyboard())
                return
            await query.message.reply_text(_format_order_invoice(res), reply_markup=_menu_keyboard(), parse_mode="Markdown")
            items_txt = "\n".join(f"  • {it['name']} ({it['sku']}) × {it['qty']}" for it in res["items"])
            admin_kb = InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("✅ تأكيد", callback_data=f"ord:{res['order_code']}:confirmed"),
                    InlineKeyboardButton("🚚 تم الشحن", callback_data=f"ord:{res['order_code']}:shipped"),
                    InlineKeyboardButton("📬 تم التوصيل", callback_data=f"ord:{res['order_code']}:delivered"),
                    InlineKeyboardButton("❌ إلغاء", callback_data=f"ord:{res['order_code']}:cancelled"),
                ]
            ])
            await _notify_admin(
                context,
                f"🛒 طلب جديد (سريع): {res['order_code']}\n"
                f"العميل: {res['customer_name']}\n"
                f"الهاتف: {res['phone']}\n"
                f"المدينة: {res['city']}\n"
                f"الإجمالي: ${res['total_usd']}\n"
                f"المنتجات:\n{items_txt}",
                reply_markup=admin_kb,
            )
            low_alerts = res.get("low_stock_alerts") or []
            if low_alerts:
                alert_lines = [
                    (
                        f"  🔴 نفد تماماً: {a['name']} ({a['sku']})"
                        if a["stock_qty"] <= 0
                        else f"  🟠 منخفض ({a['stock_qty']} متبقي): {a['name']} ({a['sku']})"
                    )
                    for a in low_alerts
                ]
                await _notify_admin(
                    context,
                    "⚠️ تنبيه مخزون بعد الطلب " + res["order_code"] + ":\n" + "\n".join(alert_lines),
                )
            return

        if data == "action:web":
            await cmd_web(update, context)
            return

        if data == "faq:menu":
            await query.message.reply_text(
                "❓ **الأسئلة الشائعة والسياسات**\n\nاختر الموضوع لعرض السياسة الرسمية فوراً:",
                parse_mode="Markdown",
                reply_markup=_faq_keyboard(),
            )
            return

        if data.startswith("faq:"):
            topic = data.split(":", 1)[1]
            policies = store_tools.get_policy(db, topic)
            if not policies:
                await query.message.reply_text(
                    "لا توجد تفاصيل مسجّلة لهذا الموضوع حالياً.",
                    reply_markup=_faq_keyboard(),
                )
                return
            p = policies[0]
            kb = _append_menu_row(InlineKeyboardMarkup([
                [
                    InlineKeyboardButton("🔙 كل الأسئلة الشائعة", callback_data="faq:menu"),
                    InlineKeyboardButton("👨‍💼 موظف بشري", callback_data="action:human"),
                ]
            ]))
            await query.message.reply_text(
                f"📌 **{p['title']}**\n\n{p['content']}",
                parse_mode="Markdown",
                reply_markup=kb,
            )
            return

        if data == "wiz:start":
            await query.message.reply_text(
                "🧭 **معالج اختيار الجهاز**\n\nما هو استخدامك الأساسي؟",
                parse_mode="Markdown",
                reply_markup=_wizard_use_keyboard(),
            )
            return

        if data.startswith("wiz:use:"):
            use_key = data.split(":", 2)[2]
            cfg = WIZARD_USES.get(use_key)
            if not cfg:
                await query.message.reply_text("خيار غير متاح، حاول مرة أخرى.", reply_markup=_menu_keyboard())
                return
            await query.message.reply_text(
                f"🧭 **الاستخدام:** {cfg['label']}\n\nاختر ميزانيتك التقريبية:",
                parse_mode="Markdown",
                reply_markup=_wizard_budget_keyboard(use_key),
            )
            return

        if data.startswith("wiz:go:"):
            parts = data.split(":")
            use_key = parts[2] if len(parts) >= 4 else ""
            try:
                max_price = float(parts[3]) if len(parts) >= 4 else 0.0
            except ValueError:
                max_price = 0.0
            cfg = WIZARD_USES.get(use_key)
            if not cfg:
                await query.message.reply_text("خيار غير متاح، حاول مرة أخرى.", reply_markup=_menu_keyboard())
                return
            products = store_tools.search_products(
                db,
                category=cfg["category"],
                max_price=max_price if max_price > 0 else None,
                in_stock_only=True,
                limit=3,
            )
            budget_note = f"حتى ${_fmt_num(max_price)}" if max_price > 0 else "بدون حد"
            header = f"🧭 **ترشيحات {cfg['label']}** (الميزانية: {budget_note})\n\n"
            if not products:
                products = store_tools.search_products(
                    db,
                    category=cfg["category"],
                    in_stock_only=True,
                    limit=3,
                )
                header += "⚠️ لم أجد خيارات متوفرة ضمن هذا الحد، فهذه أقرب الخيارات المتاحة حالياً:\n\n"
            if not products:
                await query.message.reply_text(
                    "لا توجد منتجات متوفرة في هذا القسم حالياً.",
                    reply_markup=_append_menu_row(InlineKeyboardMarkup([
                        [InlineKeyboardButton("🔁 إعادة الاختيار", callback_data="wiz:start")]
                    ])),
                )
                return
            lines = [header.rstrip()]
            for p in products:
                lines.append(
                    f"• **{p['name']}** (`{p['sku']}`)\n"
                    f"  💰 {_fmt_price(p['price_usd'])} | {_availability_label(p.get('stock_qty'))}"
                )
            kb_rows = [
                [InlineKeyboardButton(f"➕ أضف للسلة: {p['name'][:22]} (${p['price_usd']})", callback_data=f"add:{p['sku']}")]
                for p in products
            ]
            kb_rows.append([
                InlineKeyboardButton("🔁 إعادة الاختيار", callback_data="wiz:start"),
                InlineKeyboardButton("🛒 عرض السلة", callback_data="action:cart"),
            ])
            await query.message.reply_text(
                "\n".join(lines),
                parse_mode="Markdown",
                reply_markup=_append_menu_row(InlineKeyboardMarkup(kb_rows)),
            )
            return

        if data.startswith("sug:"):
            # Phase 2: contextual suggestion tap -> runs the agent with a
            # follow-up prompt built here (buttons carry only short codes
            # because Telegram limits callback_data to 64 bytes).
            code = data.split(":", 1)[1]
            kind, _, sku = code.partition(":")
            product = store_tools.get_product_by_sku(db, sku) if sku else None
            name_part = f"{product['name']} ({product['sku']})" if product else sku
            if kind == "cheap":
                prompt = f"أريد أرخص خيار من المنتجات التي اقترحتها عليّ: {name_part}"
            elif kind == "strong":
                prompt = f"أريد أقوى خيار من المنتجات التي اقترحتها عليّ: {name_part}"
            elif kind == "cheaper":
                prompt = f"اعرض لي بديلاً أرخص من {name_part}، ثم رشّح لي الأفضل لميزانيتي"
            else:  # compare
                prompt = "قارن بين المنتجات التي اقترحتها عليّ في الرد السابق ووضّح الفروقات بينها"
            if customer.handoff_active:
                await query.message.reply_text(
                    "محادثتك محوّلة حاليًا لموظف بشري وسيتم الرد عليك قريبًا.\n"
                    "أرسل /resume للعودة للمساعد الذكي.",
                    reply_markup=_menu_keyboard(),
                )
                return
            allowed, wait_sec = _check_ai_rate_limit(user.id)
            if not allowed:
                await query.message.reply_text(_rate_limit_message(wait_sec), reply_markup=_menu_keyboard())
                return
            try:
                reply = await _run_agent_with_typing(
                    context.bot,
                    query.message.chat.id,
                    db,
                    customer,
                    user_text=prompt,
                )
            except Exception as exc:
                logger.exception("Suggestion agent error for user %s: %s", user.id, exc)
                await query.message.reply_text(
                    "عذرًا، واجهت مشكلة تقنية لحظية. حاول مرة أخرى أو تصفح التبويبات السفلية 👇",
                    reply_markup=_menu_keyboard(),
                )
                return
            await _send_agent_reply(update, context, customer, reply, target_message=query.message)
            return

        if data.startswith("cat:"):
            category = data.split(":", 1)[1]
            products = store_tools.search_products(db, category=category, in_stock_only=True, limit=6)
            if not products:
                await query.message.reply_text("لا توجد منتجات متوفرة في هذا القسم حاليًا.", reply_markup=_menu_keyboard())
                return
            lines = [f"📦 أبرز المنتجات المتوفرة في قسم **{category}**:"]
            for p in products:
                lines.append(f"• **{p['name']}** (`{p['sku']}`)\n  ${p['price_usd']} | {_availability_label(p.get('stock_qty'))}")
            await query.message.reply_text(
                "\n".join(lines),
                reply_markup=_append_menu_row(_product_actions_keyboard(products)),
                parse_mode="Markdown",
            )

        elif data.startswith("add:"):
            sku = data.split(":", 1)[1]
            res = store_tools.add_to_cart(db, customer, sku, 1)
            if res.get("ok"):
                await query.message.reply_text(
                    f"✅ تمت إضافة `{sku}` إلى السلة.\n"
                    f"الإجمالي الحالي: **${res['cart']['total_usd']}** ({res['cart']['item_count']} قطعة)",
                    reply_markup=_append_menu_row(InlineKeyboardMarkup([
                        [
                            InlineKeyboardButton("🛒 عرض السلة", callback_data="action:cart"),
                            InlineKeyboardButton("🛒 إتمام الطلب", callback_data="action:checkout_hint"),
                        ]
                    ])),
                    parse_mode="Markdown",
                )
            else:
                await query.message.reply_text(f"⚠️ {res.get('error')}", reply_markup=_menu_keyboard())

        elif data.startswith("rm:"):
            sku = data.split(":", 1)[1]
            res = store_tools.remove_from_cart(db, customer, sku)
            await query.message.reply_text(_format_cart_text(res["cart"]), reply_markup=_menu_keyboard(), parse_mode="Markdown")

        elif data == "action:cart":
            cart = store_tools.view_cart(db, customer)
            await query.message.reply_text(_format_cart_text(cart), reply_markup=_menu_keyboard(), parse_mode="Markdown")

        elif data == "action:clear_cart":
            store_tools.clear_cart(db, customer)
            await query.message.reply_text("🗑 تم تفريغ السلة بنجاح.", reply_markup=_menu_keyboard())

        elif data == "action:best":
            res = store_tools.get_best_sellers(db)
            await query.message.reply_text(_format_best_sellers(res["products"]), reply_markup=_append_menu_row(_product_actions_keyboard(res["products"])), parse_mode="Markdown")

        elif data == "action:bundles":
            res = store_tools.get_bundles(db)
            await query.message.reply_text(_format_bundles(res["bundles"]), reply_markup=_append_menu_row(_category_keyboard()), parse_mode="Markdown")

        elif data == "action:offers":
            res = store_tools.get_offers(db)
            kb_products = (res.get("low_stock") or [])[:3]
            await query.message.reply_text(_format_offers(res), reply_markup=_append_menu_row(_product_actions_keyboard(kb_products)), parse_mode="Markdown")

        elif data == "action:orders":
            res = store_tools.list_customer_orders(db, customer)
            await query.message.reply_text(_format_orders_text(res["orders"]), reply_markup=_menu_keyboard(), parse_mode="Markdown")

        elif data == "action:human":
            esc = store_tools.create_escalation(db, customer, "طلب العميل التحدث مع موظف عبر الزر")
            summary = store_tools.get_customer_summary(db, customer)
            await query.message.reply_text(
                "👨‍💼 تم تحويل محادثتك إلى فريق المبيعات والدعم الفني. سيتواصل معك موظف في أقرب وقت.\n"
                "(لإعادة تفعيل المساعد الذكي لاحقًا، أرسل /resume)",
                reply_markup=_menu_keyboard(),
            )
            await _notify_admin(
                context,
                f"🚨 طلب تواصل بشري #{esc['escalation_id']}\n"
                f"العميل: {customer.full_name} (@{customer.username})\n"
                f"ID: {customer.telegram_user_id}",
                reply_markup=None,
            )
            await _notify_admin(context, _format_customer_summary_for_admin(summary))

        elif data.startswith("mng:"):
            await _handle_manage_callback(update, context, db, data)
            return

        elif data.startswith("adm:"):
            # Quick admin product controls: adm:st:SKU:DELTA or adm:tg:SKU
            if not _is_inventory_admin(update):
                await query.answer("هذا الإجراء متاح للمدير فقط.", show_alert=True)
                return
            parts = data.split(":")
            action = parts[1] if len(parts) >= 3 else ""
            sku = parts[2].strip().upper() if len(parts) >= 3 else ""
            prod = db.query(Product).filter(Product.sku == sku).first()
            if not prod:
                await query.answer("المنتج غير موجود.", show_alert=True)
                return
            if action == "st" and len(parts) == 4:
                try:
                    delta = int(parts[3])
                except ValueError:
                    await query.answer("قيمة غير صالحة.", show_alert=True)
                    return
                old_qty = prod.stock_qty
                prod.stock_qty = max(0, prod.stock_qty + delta)
                db.commit()
                db.refresh(prod)
                card_text, card_kb = _format_admin_product_card(prod)
                await query.edit_message_text(
                    card_text + f"\n\n✅ المخزون: {old_qty} ← {prod.stock_qty}",
                    parse_mode="Markdown",
                    reply_markup=card_kb,
                )
                return
            if action == "tg":
                prod.is_active = not prod.is_active
                db.commit()
                db.refresh(prod)
                state_lbl = "ظاهر (نشط)" if prod.is_active else "مخفي (معطّل)"
                card_text, card_kb = _format_admin_product_card(prod)
                await query.edit_message_text(
                    card_text + f"\n\n✅ الحالة الآن: {state_lbl}",
                    parse_mode="Markdown",
                    reply_markup=card_kb,
                )
                return

        elif data.startswith("ord:"):
            # Admin order status button: ord:ORDER_CODE:STATUS
            if not _is_order_admin(update):
                await query.answer("هذا الإجراء متاح للمدير فقط.", show_alert=True)
                return
            parts = data.split(":")
            if len(parts) == 3:
                _, order_code, new_status = parts
                res = store_tools.update_order_status(db, order_code, new_status)
                if res.get("ok"):
                    if not res.get("unchanged"):
                        await _notify_customer_order_status(context, order_code, new_status)
                    await query.message.reply_text(f"✅ تم تحديث حالة الطلب `{order_code}` إلى: **{new_status}**", parse_mode="Markdown")
                else:
                    await query.message.reply_text(f"⚠️ {res.get('error')}")

        elif data.startswith("rate:"):
            # Post-delivery CSAT: rate:ORDER_CODE:STARS
            parts = data.split(":")
            if len(parts) == 3:
                _, order_code, stars = parts
                res = store_tools.submit_order_feedback(db, customer, order_code, int(stars))
                if res.get("ok"):
                    thanks = "شكراً جزيلاً لتقييمك! 🌟 رأيك يهمنا وسنعمل على خدمتك دائماً بشكل أفضل."
                    if int(stars) <= 2:
                        thanks += "\nنأسف لأن التجربة لم تكن مثالية. سيتواصل معك فريقنا لمعرفة ملاحظاتك وتحسين الخدمة."
                    await query.message.reply_text(f"✅ {thanks}", reply_markup=_menu_keyboard(), parse_mode="Markdown")
                    await _notify_admin(
                        context,
                        f"⭐ تقييم جديد للطلب {order_code}: {stars}/5\n"
                        f"العميل: {customer.full_name} (@{customer.username})",
                    )
                else:
                    await query.message.reply_text(f"⚠️ {res.get('error')}", reply_markup=_menu_keyboard())


async def _send_agent_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    customer,
    reply,
    target_message=None,
) -> None:
    # target_message lets callback suggestions (sug:) reuse the same delivery.
    target = target_message or update.message
    kb = _suggest_keyboard(customer, reply.suggested_skus, reply.created_order)
    await target.reply_text(reply.text, reply_markup=kb)

    if reply.created_order:
        o = reply.created_order
        # P0-3: professional invoice/receipt for the customer right after checkout
        await target.reply_text(_format_order_invoice(o), reply_markup=_menu_keyboard(), parse_mode="Markdown")
        items_txt = "\n".join(
            f"  • {it['name']} ({it['sku']}) × {it['qty']}" for it in o["items"]
        )
        admin_kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ تأكيد", callback_data=f"ord:{o['order_code']}:confirmed"),
                InlineKeyboardButton("🚚 تم الشحن", callback_data=f"ord:{o['order_code']}:shipped"),
                InlineKeyboardButton("📬 تم التوصيل", callback_data=f"ord:{o['order_code']}:delivered"),
                InlineKeyboardButton("❌ إلغاء", callback_data=f"ord:{o['order_code']}:cancelled"),
            ]
        ])
        await _notify_admin(
            context,
            f"🛒 طلب جديد: {o['order_code']}\n"
            f"العميل: {o['customer_name']}\n"
            f"الهاتف: {o['phone']}\n"
            f"المدينة: {o['city']}\n"
            f"الإجمالي: ${o['total_usd']}\n"
            f"المنتجات:\n{items_txt}",
            reply_markup=admin_kb,
        )
        low_alerts = o.get("low_stock_alerts") or []
        if low_alerts:
            alert_lines = [
                (
                    f"  🔴 نفد تماماً: {a['name']} ({a['sku']})"
                    if a["stock_qty"] <= 0
                    else f"  🟠 منخفض ({a['stock_qty']} متبقي): {a['name']} ({a['sku']})"
                )
                for a in low_alerts
            ]
            await _notify_admin(
                context,
                "⚠️ تنبيه مخزون بعد الطلب " + o["order_code"] + ":\n" + "\n".join(alert_lines),
            )

    if reply.escalated:
        e = reply.escalated
        with SessionLocal() as db:
            summary = store_tools.get_customer_summary(db, customer)
        await _notify_admin(
            context,
            f"🚨 تحويل لموظف بشري #{e['escalation_id']}\n"
            f"العميل: {customer.full_name} (@{customer.username})\n"
            f"ID: {customer.telegram_user_id}\n"
            f"السبب: {e['reason']}\n"
            f"الملخص: {e['summary']}",
        )
        # P0-4: full customer context so the human starts where the bot stopped
        await _notify_admin(context, _format_customer_summary_for_admin(summary))


async def _handle_tab_tap(update: Update, context: ContextTypes.DEFAULT_TYPE, customer, tab: str) -> bool:
    """Handle a persistent bottom-tab tap instantly (no AI call).

    Returns True when the tap was consumed. Tabs keep working even while a
    human handoff is active for read-only browsing (cart/orders/best/etc.);
    only the AI chat itself is paused during handoff.
    """
    if tab == TAB_WEB:
        await cmd_web(update, context)
        return True

    if tab == TAB_WIZARD:
        await cmd_wizard(update, context)
        return True

    if tab == TAB_BACK:
        await update.message.reply_text(
            "🏠 القائمة الرئيسية — اختر القسم أو الخدمة التي تريدها:",
            reply_markup=_category_keyboard(),
        )
        return True

    if tab == TAB_HIDE:
        await update.message.reply_text(
            "تم إخفاء التبويبات السفلية.\nلإظهارها مجدداً اضغط الزر أدناه أو أرسل /tabs.",
            reply_markup=ReplyKeyboardRemove(),
        )
        await update.message.reply_text(
            "خيار سريع:",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🔼 إظهار التبويبات", callback_data="action:show_tabs")]
            ]),
        )
        return True

    if tab in TAB_CATEGORIES:
        category = TAB_CATEGORIES[tab]
        with SessionLocal() as db:
            products = store_tools.search_products(db, category=category, in_stock_only=True, limit=6)
        if not products:
            await update.message.reply_text(
                "لا توجد منتجات متوفرة في هذا القسم حاليًا. جرّب قسماً آخر من التبويبات السفلية 👇",
                reply_markup=_tabs_keyboard(),
            )
            return True
        lines = [f"📦 أبرز المنتجات المتوفرة في قسم **{tab}**:"]
        for p in products:
            lines.append(f"• **{p['name']}** (`{p['sku']}`)\n  ${p['price_usd']} | {_availability_label(p.get('stock_qty'))}")
        lines.append("\nاضغط «أضف للسلة» أسفل أي منتج، أو اسألني عن تفاصيله.")
        await update.message.reply_text(
            "\n".join(lines),
            reply_markup=_append_menu_row(_product_actions_keyboard(products)),
            parse_mode="Markdown",
        )
        return True

    if tab == TAB_CART:
        await cmd_cart(update, context)
        return True
    if tab == TAB_ORDERS:
        await cmd_orders(update, context)
        return True
    if tab == TAB_BEST:
        await cmd_best(update, context)
        return True
    if tab == TAB_BUNDLES:
        await cmd_bundles(update, context)
        return True
    if tab == TAB_OFFERS:
        await cmd_offers(update, context)
        return True
    if tab == TAB_HELP:
        await cmd_help(update, context)
        return True
    if tab == TAB_HUMAN:
        with SessionLocal() as db:
            esc = store_tools.create_escalation(db, customer, "طلب العميل التحدث مع موظف عبر التبويبات السفلية")
            summary = store_tools.get_customer_summary(db, customer)
        await update.message.reply_text(
            "👨‍💼 تم تحويل محادثتك إلى فريق المبيعات والدعم الفني. سيتواصل معك موظف في أقرب وقت.\n"
            "(لإعادة تفعيل المساعد الذكي لاحقًا، أرسل /resume)",
            reply_markup=_tabs_keyboard(),
        )
        await _notify_admin(
            context,
            f"🚨 طلب تواصل بشري #{esc['escalation_id']}\n"
            f"العميل: {customer.full_name} (@{customer.username})\n"
            f"ID: {customer.telegram_user_id}",
        )
        await _notify_admin(context, _format_customer_summary_for_admin(summary))
        return True
    return False


_ai_request_timestamps: dict[int, deque[float]] = {}
_RATE_WINDOW_MIN = 60.0
_RATE_WINDOW_DAY = 86400.0


def _check_ai_rate_limit(user_id: int) -> tuple[bool, int]:
    """Sliding-window AI rate limit per user (admin is exempt).

    Returns (allowed, retry_after_seconds).
    """
    if settings.admin_telegram_id and user_id == settings.admin_telegram_id:
        return True, 0

    per_min = settings.ai_rate_limit_per_min
    per_day = settings.ai_rate_limit_per_day
    if per_min <= 0 and per_day <= 0:
        return True, 0

    now = time.monotonic()
    cutoff_day = now - _RATE_WINDOW_DAY
    bucket = _ai_request_timestamps.get(user_id)
    if bucket is None:
        bucket = deque()
        _ai_request_timestamps[user_id] = bucket
    else:
        while bucket and bucket[0] <= cutoff_day:
            bucket.popleft()

    if per_min > 0:
        cutoff_min = now - _RATE_WINDOW_MIN
        recent_min = [ts for ts in bucket if ts > cutoff_min]
        if len(recent_min) >= per_min:
            wait = max(1, int(recent_min[0] + _RATE_WINDOW_MIN - now) + 1)
            return False, wait

    if per_day > 0 and len(bucket) >= per_day:
        wait = max(1, int(bucket[0] + _RATE_WINDOW_DAY - now) + 1)
        return False, wait

    bucket.append(now)
    # Periodic lightweight cleanup for very large dicts
    if len(_ai_request_timestamps) > 5000:
        stale = [uid for uid, dq in _ai_request_timestamps.items() if not dq or dq[-1] <= cutoff_day]
        for uid in stale:
            _ai_request_timestamps.pop(uid, None)
    return True, 0


def _rate_limit_message(wait_seconds: int) -> str:
    if wait_seconds >= 3600:
        hours = (wait_seconds + 3599) // 3600
        return (
            f"⏳ وصلت للحد اليومي لرسائل المساعد الذكي، يرجى المحاولة بعد حوالي {hours} ساعة.\n"
            "يمكنك الاستمرار في تصفح الأقسام أو استخدام المعالج /wizard بحرية الآن."
        )
    return (
        f"⏳ أرسلت عدة رسائل بسرعة، يرجى الانتظار {wait_seconds} ثانية ثم المحاولة مرة أخرى.\n"
        "يمكنك تصفح الأقسام أو استخدام المعالج /wizard بحرية في هذه الأثناء."
    )


async def _run_agent_with_typing(
    bot,
    chat_id: int,
    db,
    customer: Customer,
    *,
    user_text: str = "",
    audio_bytes: bytes | None = None,
    audio_mime_type: str = "audio/ogg",
):
    """Keep Telegram's 'typing...' indicator alive and run the sync agent off the event loop."""

    async def _send_typing_once() -> None:
        try:
            await bot.send_chat_action(chat_id=chat_id, action=ChatAction.TYPING)
        except Exception as exc:
            logger.warning("Failed to send typing action for chat %s: %s", chat_id, exc)

    async def _typing_loop() -> None:
        while True:
            await asyncio.sleep(4.0)
            await _send_typing_once()

    await _send_typing_once()
    typing_task = asyncio.create_task(_typing_loop())
    try:
        return await asyncio.to_thread(
            agent.handle_message,
            db,
            customer,
            user_text=user_text,
            audio_bytes=audio_bytes,
            audio_mime_type=audio_mime_type,
        )
    finally:
        typing_task.cancel()
        try:
            await typing_task
        except asyncio.CancelledError:
            pass


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    user = update.effective_user
    text = update.message.text.strip()

    with SessionLocal() as db:
        # Interactive admin price/stock edit mode (from /manage)
        if _is_inventory_admin(update) and context.user_data.get("admin_edit"):
            if await _handle_admin_edit_input(update, context, db, text):
                return

        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")

        # Phase 1: bottom-tab taps are navigation, handled instantly before
        # the AI agent (and even during human handoff for read-only tabs).
        if await _handle_tab_tap(update, context, customer, text):
            return

        if customer.handoff_active:
            await update.message.reply_text(
                "محادثتك محوّلة حاليًا لموظف بشري وسيتم الرد عليك قريبًا.\n"
                "يمكنك تصفح الأقسام من التبويبات السفلية، أو أرسل /resume للعودة للمساعد الذكي.",
                reply_markup=_tabs_keyboard(),
            )
            return

        allowed, wait_sec = _check_ai_rate_limit(user.id)
        if not allowed:
            await update.message.reply_text(_rate_limit_message(wait_sec), reply_markup=_tabs_keyboard())
            return

        try:
            reply = await _run_agent_with_typing(
                context.bot,
                update.effective_chat.id,
                db,
                customer,
                user_text=text,
            )
        except Exception as exc:
            logger.exception("Agent error for user %s: %s", user.id, exc)
            await update.message.reply_text(
                "عذرًا، واجهت مشكلة تقنية لحظية أثناء معالجة طلبك. حاول مرة أخرى، أو تصفح الأقسام من التبويبات السفلية 👇",
                reply_markup=_tabs_keyboard(),
            )
            return

        await _send_agent_reply(update, context, customer, reply)


async def handle_voice_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.voice:
        return
    user = update.effective_user
    voice = update.message.voice

    if voice.duration and voice.duration > 90:
        await update.message.reply_text("🎤 المقطع الصوتي طويل شوي. أرسل لي رسالة صوتية أقصر (حتى 90 ثانية) أو اكتب طلبك نصًا.")
        return

    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")

        if customer.handoff_active:
            await update.message.reply_text(
                "محادثتك محوّلة حاليًا لموظف بشري وسيتم الرد عليك قريبًا.\n"
                "إذا رغبت في العودة للمساعد الذكي الآن، أرسل /resume."
            )
            return

        allowed, wait_sec = _check_ai_rate_limit(user.id)
        if not allowed:
            await update.message.reply_text(_rate_limit_message(wait_sec), reply_markup=_menu_keyboard())
            return

        try:
            tg_file = await context.bot.get_file(voice.file_id)
            audio_bytes = bytes(await tg_file.download_as_bytearray())
            mime_type = voice.mime_type or "audio/ogg"
            reply = await _run_agent_with_typing(
                context.bot,
                update.effective_chat.id,
                db,
                customer,
                audio_bytes=audio_bytes,
                audio_mime_type=mime_type,
            )
        except Exception as exc:
            logger.exception("Voice agent error for user %s: %s", user.id, exc)
            await update.message.reply_text("عذرًا، ما قدرت أفهم الرسالة الصوتية الآن بسبب مشكلة لحظية. جرّب إرسالها مرة ثانية أو اكتب طلبك.", reply_markup=_menu_keyboard())
            return

        await _send_agent_reply(update, context, customer, reply)


def _is_inventory_admin(update: Update) -> bool:
    user = update.effective_user
    chat = update.effective_chat
    return bool(
        settings.admin_telegram_id
        and user is not None
        and user.id == settings.admin_telegram_id
        and chat is not None
        and chat.type == "private"
    )


def _is_order_admin(update: Update) -> bool:
    if _is_inventory_admin(update):
        return True
    chat = update.effective_chat
    if settings.admin_chat_id and chat is not None and str(chat.id) == str(settings.admin_chat_id):
        return True
    return False


def _format_admin_product_card(p: Product) -> tuple[str, InlineKeyboardMarkup]:
    status_badge = "🟢 نشط" if p.is_active else "⚪ معطّل"
    stock_badge = "🔴 نافد (0)" if p.stock_qty <= 0 else (f"🟠 {p.stock_qty}" if p.stock_qty <= 3 else f"🟢 {p.stock_qty}")
    text = (
        f"🔧 **{p.name}**\n"
        f"• الكود: `{p.sku}` | الماركة: {p.brand}\n"
        f"• القسم: {p.category} | الحالة: {status_badge}\n"
        f"• السعر: **{_fmt_price(p.price_usd)}** | المخزون: **{stock_badge}**"
    )
    toggle_label = "👁 إخفاء" if p.is_active else "👁 إظهار"
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➖ 1", callback_data=f"adm:st:{p.sku}:-1"),
            InlineKeyboardButton("➕ 1", callback_data=f"adm:st:{p.sku}:+1"),
            InlineKeyboardButton("➕ 5", callback_data=f"adm:st:{p.sku}:+5"),
            InlineKeyboardButton(toggle_label, callback_data=f"adm:tg:{p.sku}"),
        ]
    ])
    return text, kb


_MANAGE_PAGE_SIZE = 8
_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩٫", "0123456789.")
_CAT_ICONS = {
    "Laptops": "💻",
    "Components": "🧩",
    "Monitors": "🖥",
    "Networking": "🌐",
    "Cameras": "📹",
    "Cable": "🔌",
    "Accessories": "🎧",
}


def _normalize_number_text(raw: str) -> str:
    return raw.translate(_ARABIC_DIGITS).replace("$", "").replace(",", "").strip()


def _manage_categories_view(db) -> tuple[str, InlineKeyboardMarkup]:
    rows = (
        db.query(Product.category, func.count(Product.id))
        .group_by(Product.category)
        .order_by(Product.category.asc())
        .all()
    )
    low_count = db.query(Product).filter(Product.stock_qty <= 3).count()
    hidden_count = db.query(Product).filter(Product.is_active.is_(False)).count()
    total = sum(cnt for _, cnt in rows)

    kb_rows: list[list[InlineKeyboardButton]] = []
    pair: list[InlineKeyboardButton] = []
    for cat, cnt in rows:
        icon = _CAT_ICONS.get(cat, "📦")
        pair.append(InlineKeyboardButton(f"{icon} {cat} ({cnt})", callback_data=f"mng:cat:{cat}:0"))
        if len(pair) == 2:
            kb_rows.append(pair)
            pair = []
    if pair:
        kb_rows.append(pair)

    special: list[InlineKeyboardButton] = [
        InlineKeyboardButton(f"🔴 نافد ومنخفض ({low_count})", callback_data="mng:cat:__low__:0"),
    ]
    if hidden_count:
        special.append(InlineKeyboardButton(f"⚪ معطّل ({hidden_count})", callback_data="mng:cat:__off__:0"))
    kb_rows.append(special)
    text = (
        f"🗂 **إدارة المنتجات ({total} منتج)**\n\n"
        "اختر قسماً لتصفّح المنتجات والنقر على أي قطعة لتعديل سعرها أو كميتها:"
    )
    return text, InlineKeyboardMarkup(kb_rows)


def _manage_products_page_view(db, category: str, page: int) -> tuple[str, InlineKeyboardMarkup]:
    page = max(0, page)
    q = db.query(Product)
    if category == "__low__":
        q = q.filter(Product.stock_qty <= 3).order_by(Product.stock_qty.asc(), Product.sku.asc())
        title = "🔴 نافد ومنخفض المخزون (≤3)"
    elif category == "__off__":
        q = q.filter(Product.is_active.is_(False)).order_by(Product.sku.asc())
        title = "⚪ المنتجات المعطّلة (المخفية)"
    else:
        q = q.filter(Product.category == category).order_by(Product.is_active.desc(), Product.stock_qty.asc(), Product.name.asc())
        title = f"{_CAT_ICONS.get(category, '📦')} قسم {category}"

    total = q.count()
    total_pages = max(1, (total + _MANAGE_PAGE_SIZE - 1) // _MANAGE_PAGE_SIZE)
    page = min(page, total_pages - 1)
    items = q.offset(page * _MANAGE_PAGE_SIZE).limit(_MANAGE_PAGE_SIZE).all()

    kb_rows: list[list[InlineKeyboardButton]] = []
    for p in items:
        dot = "⚪" if not p.is_active else ("🔴" if p.stock_qty <= 0 else ("🟠" if p.stock_qty <= 3 else "🟢"))
        label = f"{dot} {p.name[:24]} | ${p.price_usd:g} [{p.stock_qty}]"
        kb_rows.append([InlineKeyboardButton(label, callback_data=f"mng:item:{p.sku}")])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("◀️ السابق", callback_data=f"mng:cat:{category}:{page - 1}"))
    nav.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data=f"mng:cat:{category}:{page}"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("التالي ▶️", callback_data=f"mng:cat:{category}:{page + 1}"))
    if nav:
        kb_rows.append(nav)
    kb_rows.append([InlineKeyboardButton("🔙 كل الأقسام", callback_data="mng:home")])

    if not items:
        text = f"{title}\n\nلا توجد منتجات في هذه القائمة حالياً."
    else:
        text = (
            f"**{title}** — ({total} منتج)\n"
            "🟢 متوفر | 🟠 منخفض | 🔴 نافد | ⚪ مخفي\n"
            "اضغط على أي قطعة لتعديل سعرها أو كميتها:"
        )
    return text, InlineKeyboardMarkup(kb_rows)


def _manage_item_card(p: Product, back_cat: str | None = None, back_page: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    status_badge = "🟢 نشط (ظاهر للعملاء)" if p.is_active else "⚪ معطّل (مخفي)"
    stock_badge = "🔴 نافد (0)" if p.stock_qty <= 0 else (f"🟠 {p.stock_qty} (منخفض)" if p.stock_qty <= 3 else f"🟢 {p.stock_qty}")
    cat_key = back_cat or p.category
    text = (
        f"🔧 **{p.name}**\n"
        f"• الكود: `{p.sku}` | الماركة: {p.brand}\n"
        f"• القسم: {p.category}\n"
        f"• الحالة: {status_badge}\n"
        f"• السعر: **{_fmt_price(p.price_usd)}**\n"
        f"• المخزون: **{stock_badge}**"
    )
    toggle_label = "👁 إخفاء" if p.is_active else "👁 إظهار"
    kb = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("➖ 5", callback_data=f"mng:st:{p.sku}:-5"),
            InlineKeyboardButton("➖ 1", callback_data=f"mng:st:{p.sku}:-1"),
            InlineKeyboardButton("➕ 1", callback_data=f"mng:st:{p.sku}:+1"),
            InlineKeyboardButton("➕ 5", callback_data=f"mng:st:{p.sku}:+5"),
        ],
        [
            InlineKeyboardButton("💰 تعديل السعر", callback_data=f"mng:ep:{p.sku}"),
            InlineKeyboardButton("📦 تعيين الكمية", callback_data=f"mng:es:{p.sku}"),
        ],
        [
            InlineKeyboardButton(toggle_label, callback_data=f"mng:tg:{p.sku}"),
            InlineKeyboardButton("🔙 رجوع للقسم", callback_data=f"mng:cat:{cat_key}:{back_page}"),
        ],
    ])
    return text, kb


async def cmd_manage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    context.user_data.pop("admin_edit", None)
    with SessionLocal() as db:
        text, kb = _manage_categories_view(db)
    await update.effective_message.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def _handle_manage_callback(update: Update, context: ContextTypes.DEFAULT_TYPE, db, data: str) -> None:
    query = update.callback_query
    if not _is_inventory_admin(update):
        await query.answer("هذا الإجراء متاح للمدير فقط.", show_alert=True)
        return

    parts = data.split(":")
    action = parts[1] if len(parts) >= 2 else ""

    if action == "home":
        context.user_data.pop("admin_edit", None)
        text, kb = _manage_categories_view(db)
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
        return

    if action == "cancel":
        pending = context.user_data.pop("admin_edit", None)
        if pending:
            prod = db.query(Product).filter(Product.sku == pending.get("sku")).first()
            if prod:
                card_text, card_kb = _manage_item_card(prod, pending.get("back_cat"), pending.get("back_page", 0))
                await query.edit_message_text(card_text + "\n\nتم إلغاء التعديل.", parse_mode="Markdown", reply_markup=card_kb)
                return
        text, kb = _manage_categories_view(db)
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
        return

    if action == "cat" and len(parts) == 4:
        context.user_data.pop("admin_edit", None)
        cat = parts[2]
        try:
            page = int(parts[3])
        except ValueError:
            page = 0
        context.user_data["manage_nav"] = {"cat": cat, "page": page}
        text, kb = _manage_products_page_view(db, cat, page)
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
        return

    if len(parts) < 3:
        return
    sku = parts[2].strip().upper()
    prod = db.query(Product).filter(Product.sku == sku).first()
    if not prod:
        await query.answer("المنتج غير موجود.", show_alert=True)
        return

    nav = context.user_data.get("manage_nav") or {}
    back_cat = nav.get("cat")
    back_page = nav.get("page", 0)

    if action == "item":
        context.user_data.pop("admin_edit", None)
        text, kb = _manage_item_card(prod, back_cat, back_page)
        await query.edit_message_text(text, parse_mode="Markdown", reply_markup=kb)
        return

    if action == "st" and len(parts) == 4:
        try:
            delta = int(parts[3])
        except ValueError:
            return
        old_qty = prod.stock_qty
        prod.stock_qty = max(0, prod.stock_qty + delta)
        db.commit()
        db.refresh(prod)
        text, kb = _manage_item_card(prod, back_cat, back_page)
        await query.edit_message_text(
            text + f"\n\n✅ المخزون: {old_qty} ← **{prod.stock_qty}**",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return

    if action == "tg":
        prod.is_active = not prod.is_active
        db.commit()
        db.refresh(prod)
        state_lbl = "ظاهر (نشط)" if prod.is_active else "مخفي (معطّل)"
        text, kb = _manage_item_card(prod, back_cat, back_page)
        await query.edit_message_text(
            text + f"\n\n✅ الحالة الآن: **{state_lbl}**",
            parse_mode="Markdown",
            reply_markup=kb,
        )
        return

    if action in ("ep", "es"):
        mode = "price" if action == "ep" else "stock"
        context.user_data["admin_edit"] = {
            "mode": mode,
            "sku": prod.sku,
            "back_cat": back_cat,
            "back_page": back_page,
        }
        cancel_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("إلغاء التعديل", callback_data="mng:cancel")]
        ])
        if mode == "price":
            prompt = (
                f"💰 **تعديل سعر:** {prod.name} (`{prod.sku}`)\n"
                f"السعر الحالي: **${prod.price_usd:g}**\n\n"
                "أرسل السعر الجديد بالدولار كرقم فقط (مثال: `265` أو `49.5`):"
            )
        else:
            prompt = (
                f"📦 **تعيين كمية:** {prod.name} (`{prod.sku}`)\n"
                f"الكمية الحالية: **{prod.stock_qty}**\n\n"
                "أرسل الكمية الجديدة كرقم صحيح (مثال: `12` أو `0`):"
            )
        await query.edit_message_text(prompt, parse_mode="Markdown", reply_markup=cancel_kb)
        return


async def _handle_admin_edit_input(update: Update, context: ContextTypes.DEFAULT_TYPE, db, text: str) -> bool:
    pending = context.user_data.get("admin_edit")
    if not pending:
        return False
    if text.strip().lower() in ("إلغاء", "الغاء", "cancel", "/cancel"):
        context.user_data.pop("admin_edit", None)
        await update.message.reply_text("تم إلغاء التعديل.")
        return True

    sku = pending["sku"]
    mode = pending["mode"]
    prod = db.query(Product).filter(Product.sku == sku).first()
    if not prod:
        context.user_data.pop("admin_edit", None)
        await update.message.reply_text("⚠️ المنتج لم يعد موجوداً.")
        return True

    cleaned = _normalize_number_text(text)
    if mode == "price":
        try:
            new_price = round(float(cleaned), 2)
        except ValueError:
            await update.message.reply_text("⚠️ أدخل سعراً رقمياً صحيحاً (مثال: `265`) أو اكتب «إلغاء».", parse_mode="Markdown")
            return True
        if new_price <= 0:
            await update.message.reply_text("⚠️ يجب أن يكون السعر أكبر من صفر.")
            return True
        old_price = float(prod.price_usd)
        prod.price_usd = new_price
        db.commit()
        db.refresh(prod)
        context.user_data.pop("admin_edit", None)
        pct = abs(new_price - old_price) / old_price * 100 if old_price > 0 else 0
        warn = f"\n⚠️ تنبيه: تغير السعر بنسبة **{pct:.0f}%**!" if pct >= 40 else ""
        card_text, card_kb = _manage_item_card(prod, pending.get("back_cat"), pending.get("back_page", 0))
        await update.message.reply_text(
            card_text + f"\n\n✅ تم تحديث السعر: ${old_price:g} ← **{_fmt_price(new_price)}**{warn}",
            parse_mode="Markdown",
            reply_markup=card_kb,
        )
        return True

    try:
        new_qty = int(cleaned)
    except ValueError:
        await update.message.reply_text("⚠️ أدخل رقماً صحيحاً للكمية (مثال: `12` أو `0`) أو اكتب «إلغاء».", parse_mode="Markdown")
        return True
    if new_qty < 0:
        await update.message.reply_text("⚠️ لا يمكن تعيين كمية سالبة.")
        return True
    old_qty = int(prod.stock_qty)
    prod.stock_qty = new_qty
    db.commit()
    db.refresh(prod)
    context.user_data.pop("admin_edit", None)
    card_text, card_kb = _manage_item_card(prod, pending.get("back_cat"), pending.get("back_page", 0))
    await update.message.reply_text(
        card_text + f"\n\n✅ تم تحديث المخزون: {old_qty} ← **{new_qty}**",
        parse_mode="Markdown",
        reply_markup=card_kb,
    )
    return True


async def cmd_find(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    query_txt = " ".join(context.args).strip() if context.args else ""
    if not query_txt:
        await update.effective_message.reply_text(
            "🔎 استخدم الأمر مع كلمة بحث، مثال:\n`/find T480` أو `/find TP-Link`",
            parse_mode="Markdown",
        )
        return
    pattern = f"%{query_txt}%"
    with SessionLocal() as db:
        matches = (
            db.query(Product)
            .filter(
                or_(
                    Product.sku.ilike(pattern),
                    Product.name.ilike(pattern),
                    Product.brand.ilike(pattern),
                    Product.category.ilike(pattern),
                )
            )
            .order_by(Product.is_active.desc(), Product.stock_qty.asc(), Product.sku.asc())
            .limit(5)
            .all()
        )
    if not matches:
        await update.effective_message.reply_text(f"لم يتم العثور على منتجات تطابق «{query_txt}».")
        return
    for p in matches:
        card_text, card_kb = _format_admin_product_card(p)
        await update.effective_message.reply_text(card_text, parse_mode="Markdown", reply_markup=card_kb)


async def cmd_price(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    args = context.args or []
    if len(args) != 2:
        await update.effective_message.reply_text(
            "💰 الاستخدام الصحيح:\n`/price SKU NEW_PRICE`\nمثال: `/price LAP-LEN-T480 265`",
            parse_mode="Markdown",
        )
        return
    sku = args[0].strip().upper()
    try:
        new_price = round(float(args[1].replace("$", "").strip()), 2)
    except ValueError:
        await update.effective_message.reply_text("⚠️ السعر غير صالح. أدخل رقماً مثل `265` أو `49.5`.", parse_mode="Markdown")
        return
    if new_price <= 0:
        await update.effective_message.reply_text("⚠️ يجب أن يكون السعر أكبر من صفر.")
        return
    with SessionLocal() as db:
        prod = db.query(Product).filter(Product.sku == sku).first()
        if not prod:
            await update.effective_message.reply_text(f"⚠️ لم أجد منتجاً بالكود `{sku}`.", parse_mode="Markdown")
            return
        old_price = float(prod.price_usd)
        prod.price_usd = new_price
        db.commit()
        name = prod.name
    pct = abs(new_price - old_price) / old_price * 100 if old_price > 0 else 0
    warn = f"\n⚠️ تنبيه: تغير السعر بنسبة **{pct:.0f}%** — تأكد من الرقم!" if pct >= 40 else ""
    await update.effective_message.reply_text(
        f"✅ تم تحديث سعر **{name}** (`{sku}`):\n"
        f"${old_price:g} ← **{_fmt_price(new_price)}**{warn}",
        parse_mode="Markdown",
    )


async def cmd_stock(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    args = context.args or []
    if len(args) != 2:
        await update.effective_message.reply_text(
            "📦 الاستخدام الصحيح:\n`/stock SKU QTY` أو نسبي مثل `/stock SKU +5` أو `/stock SKU -1`\n"
            "مثال: `/stock LAP-LEN-T480 8`",
            parse_mode="Markdown",
        )
        return
    sku = args[0].strip().upper()
    raw_qty = args[1].strip()
    is_relative = raw_qty.startswith(("+", "-"))
    try:
        qty_val = int(raw_qty)
    except ValueError:
        await update.effective_message.reply_text("⚠️ الكمية غير صالحة. أدخل رقماً صحيحاً مثل `10` أو `+5` أو `-1`.", parse_mode="Markdown")
        return
    if not is_relative and qty_val < 0:
        await update.effective_message.reply_text("⚠️ لا يمكن تعيين كمية سالبة.")
        return
    with SessionLocal() as db:
        prod = db.query(Product).filter(Product.sku == sku).first()
        if not prod:
            await update.effective_message.reply_text(f"⚠️ لم أجد منتجاً بالكود `{sku}`.", parse_mode="Markdown")
            return
        old_qty = int(prod.stock_qty)
        new_qty = max(0, old_qty + qty_val) if is_relative else qty_val
        prod.stock_qty = new_qty
        db.commit()
        name = prod.name
    await update.effective_message.reply_text(
        f"✅ تم تحديث مخزون **{name}** (`{sku}`):\n"
        f"{old_qty} ← **{new_qty}**",
        parse_mode="Markdown",
    )


async def cmd_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    with SessionLocal() as db:
        orders = (
            db.query(Order)
            .filter(Order.status.in_(["new", "confirmed", "shipped"]))
            .order_by(Order.created_at.desc())
            .limit(10)
            .all()
        )
    if not orders:
        await update.effective_message.reply_text("✅ لا توجد طلبات مفتوحة حالياً.")
        return
    status_map = {"new": "🆕 جديد", "confirmed": "✅ مؤكد", "shipped": "🚚 مشحون"}
    await update.effective_message.reply_text(f"📋 **الطلبات المفتوحة ({len(orders)}):**", parse_mode="Markdown")
    for o in orders:
        kb = InlineKeyboardMarkup([
            [
                InlineKeyboardButton("✅ تأكيد", callback_data=f"ord:{o.order_code}:confirmed"),
                InlineKeyboardButton("🚚 شحن", callback_data=f"ord:{o.order_code}:shipped"),
                InlineKeyboardButton("📬 توصيل", callback_data=f"ord:{o.order_code}:delivered"),
                InlineKeyboardButton("❌ إلغاء", callback_data=f"ord:{o.order_code}:cancelled"),
            ]
        ])
        text = (
            f"📦 **`{o.order_code}`** — {status_map.get(o.status, o.status)}\n"
            f"• العميل: {o.customer_name} | 📞 {o.phone}\n"
            f"• المدينة: {o.city} | الإجمالي: **{_fmt_price(o.total_usd)}**"
        )
        await update.effective_message.reply_text(text, parse_mode="Markdown", reply_markup=kb)


async def cmd_missed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    with SessionLocal() as db:
        total_missed = db.query(MissedDemand).count()
        rows = (
            db.query(
                func.lower(func.trim(MissedDemand.requested_query)).label("q"),
                func.count(MissedDemand.id).label("cnt"),
                func.max(MissedDemand.reason).label("reason"),
            )
            .group_by(func.lower(func.trim(MissedDemand.requested_query)))
            .order_by(func.count(MissedDemand.id).desc())
            .limit(10)
            .all()
        )
    if not rows:
        await update.effective_message.reply_text("✅ لا توجد طلبات ضائعة مسجّلة حالياً.")
        return
    reason_map = {"out_of_stock": "نافد", "not_found": "غير موجود"}
    lines = [f"📉 **أكثر الطلبات الضائعة طلباً** (الإجمالي المسجّل: {total_missed}):\n"]
    for idx, row in enumerate(rows, start=1):
        rlabel = reason_map.get(row.reason or "", row.reason or "")
        lines.append(f"{idx}. **{row.q}** — {row.cnt}× ({rlabel})")
    lines.append("\n💡 استخدم `/export out` لتنزيل المنتجات النافدة والمنخفضة لإعادة الطلب.")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


def _build_inventory_template() -> BytesIO:
    workbook = Workbook()
    products = workbook.active
    products.title = "products"
    products.append(list(TEMPLATE_COLUMNS))
    products.freeze_panes = "A2"
    products.auto_filter.ref = products.dimensions

    # Dropdown data validation to prevent typos in category and is_active
    cat_dv = DataValidation(
        type="list",
        formula1='"Laptops,Components,Monitors,Networking,Cameras,Cable,Accessories"',
        allow_blank=True,
    )
    products.add_data_validation(cat_dv)
    cat_dv.add("D2:D2000")

    active_dv = DataValidation(type="list", formula1='"true,false"', allow_blank=True)
    products.add_data_validation(active_dv)
    active_dv.add("L2:L2000")

    instructions = workbook.create_sheet("instructions")
    instructions.append(["ملاحظات تعبئة الملف"])
    instructions.append(["للمنتجات الجديدة — الأعمدة المطلوبة: sku, name, brand, category, price_usd, stock_qty"])
    instructions.append(["للمنتجات الموجودة مسبقاً — التحديث الجزئي مدعوم! يكفي عمود sku مع الأعمدة المراد تعديلها فقط (مثل price_usd أو stock_qty)."])
    instructions.append(["السعر بالدولار فقط، والكمية رقم صحيح غير سالب."])
    instructions.append(["الأعمدة الاختيارية الفارغة لا تمسح القيم الحالية للمنتج."])
    instructions.append(["عمودا category و is_active يحتويان على قائمة منسدلة لتجنّب الأخطاء الإملائية."])
    instructions.append(["استخدم SKU ثابتًا وفريدًا لكل منتج؛ لا تغيّره بين الملفات."])
    instructions.append(["اترك specs_json فارغًا أو أدخل كائن JSON صالحًا مثل {\"ram\": \"16GB\"}."])

    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


def _build_inventory_export(products_list: list[Product]) -> BytesIO:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "products"
    sheet.append(list(TEMPLATE_COLUMNS))
    for p in products_list:
        specs_str = json.dumps(p.specs_json, ensure_ascii=False) if p.specs_json else ""
        sheet.append([
            p.sku,
            p.name,
            p.brand,
            p.category,
            float(p.price_usd),
            int(p.stock_qty),
            p.subcategory or "",
            int(p.warranty_months),
            p.description or "",
            specs_str,
            p.image_url or "",
            "true" if p.is_active else "false",
        ])
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions
    output = BytesIO()
    workbook.save(output)
    output.seek(0)
    return output


WIZARD_USES = {
    "study": {"label": "💻 دراسة ومكتب", "category": "Laptops", "budgets": [350, 600, 0]},
    "gaming": {"label": "🎮 ألعاب وتصميم", "category": "Components", "budgets": [400, 800, 0]},
    "net": {"label": "🌐 شبكة وإنترنت", "category": "Networking", "budgets": [60, 150, 0]},
    "cam": {"label": "📹 كاميرات مراقبة", "category": "Cameras", "budgets": [80, 200, 0]},
}


def _fmt_num(val: float) -> str:
    return str(int(val)) if float(val).is_integer() else f"{val:.2f}"


def _wizard_use_keyboard() -> InlineKeyboardMarkup:
    return _append_menu_row(InlineKeyboardMarkup([
        [
            InlineKeyboardButton("💻 دراسة ومكتب", callback_data="wiz:use:study"),
            InlineKeyboardButton("🎮 ألعاب وتصميم", callback_data="wiz:use:gaming"),
        ],
        [
            InlineKeyboardButton("🌐 شبكة وإنترنت", callback_data="wiz:use:net"),
            InlineKeyboardButton("📹 كاميرات مراقبة", callback_data="wiz:use:cam"),
        ],
    ]))


def _wizard_budget_keyboard(use_key: str) -> InlineKeyboardMarkup:
    cfg = WIZARD_USES[use_key]
    buttons = [
        InlineKeyboardButton(
            f"حتى ${b}" if b > 0 else "أي ميزانية",
            callback_data=f"wiz:go:{use_key}:{b}",
        )
        for b in cfg["budgets"]
    ]
    return _append_menu_row(InlineKeyboardMarkup([
        buttons,
        [InlineKeyboardButton("🔙 تغيير الاستخدام", callback_data="wiz:start")],
    ]))


async def cmd_wizard(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_message.reply_text(
        "🧭 **معالج اختيار الجهاز**\n\nما هو استخدامك الأساسي؟",
        parse_mode="Markdown",
        reply_markup=_wizard_use_keyboard(),
    )


async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    with SessionLocal() as db:
        st = store_tools.get_dashboard_stats(db)
        low_items = (
            db.query(Product)
            .filter(Product.is_active.is_(True), Product.stock_qty <= 3)
            .order_by(Product.stock_qty.asc(), Product.sku.asc())
            .limit(8)
            .all()
        )
    rating_txt = f"{st['avg_rating']} ⭐ ({st['feedback_count']} تقييم)" if st["avg_rating"] is not None else "لا تقييمات بعد"
    lines = [
        "📊 **ملخص متجر عالم الحاسوب (للمدير)**\n",
        f"• الطلبات: **{st['total_orders']}** (مفتوحة: **{st['open_orders']}**)",
        f"• الإيرادات (غير الملغاة): **{_fmt_price(st['revenue_usd'])}**",
        f"• العملاء: **{st['customers_count']}**",
        f"• المنتجات النشطة: **{st['products_count']}**",
        f"• مخزون نافد: **{st['out_of_stock_count']}** | منخفض (≤3): **{st['low_stock_count']}**",
        f"• التصعيدات المفتوحة: **{st['open_escalations']}**",
        f"• الطلبات الضائعة المسجلة: **{st['missed_demand_count']}**",
        f"• متوسط التقييم: **{rating_txt}**",
    ]
    if low_items:
        lines.append("\n⚠️ **أبرز المنتجات النافدة/المنخفضة:**")
        for p in low_items:
            tag = "🔴 نافد" if p.stock_qty <= 0 else f"🟠 متبقي {p.stock_qty}"
            lines.append(f"  {tag} — {p.name} (`{p.sku}`)")
    lines.append("\n💡 استخدم `/export` لتنزيل كل المنتجات كملف Excel.")
    await update.effective_message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cmd_export(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    mode = (context.args[0].strip().lower() if context.args else "")
    only_low = mode in ("out", "low", "نافد", "منخفض")
    with SessionLocal() as db:
        q = db.query(Product)
        if only_low:
            q = q.filter(Product.is_active.is_(True), Product.stock_qty <= 3)
        products_list = q.order_by(Product.stock_qty.asc() if only_low else Product.category.asc(), Product.sku.asc()).all()
        total_customers = db.query(Customer).count()
        total_orders = db.query(Order).count()

    if only_low:
        if not products_list:
            await update.effective_message.reply_text("✅ ممتاز! لا توجد منتجات نشطة نافدة أو منخفضة المخزون (≤3).")
            return
        export_file = _build_inventory_export(products_list)
        out_cnt = sum(1 for p in products_list if p.stock_qty <= 0)
        low_cnt = len(products_list) - out_cnt
        caption = (
            "⚠️ قائمة المنتجات النافدة والمنخفضة لإعادة الطلب من المورّد:\n"
            f"• الإجمالي: {len(products_list)} منتج (نافد: {out_cnt} | منخفض ≤3: {low_cnt})\n\n"
            "يمكنك تحديث الكميات وإعادة إرسال الملف للمحادثة مباشرة."
        )
        await update.effective_message.reply_document(
            document=InputFile(export_file, filename="products_low_stock.xlsx"),
            caption=caption,
        )
        return

    total = len(products_list)
    active = sum(1 for p in products_list if p.is_active)
    inactive = total - active
    out_of_stock = sum(1 for p in products_list if p.is_active and p.stock_qty <= 0)
    low_stock = sum(1 for p in products_list if p.is_active and 0 < p.stock_qty <= 3)

    export_file = _build_inventory_export(products_list)
    caption = (
        "📦 نسخة كاملة من قاعدة بيانات المنتجات الحالية:\n"
        f"• إجمالي المنتجات: {total} (نشط: {active} | معطّل: {inactive})\n"
        f"• مخزون نافد: {out_of_stock} | منخفض (≤3): {low_stock}\n"
        f"• العملاء: {total_customers} | الطلبات: {total_orders}\n\n"
        "يمكنك تعديل الملف وإعادة إرساله إلى هذه المحادثة لتحديث الأسعار والكميات مباشرة.\n"
        "💡 لتنزيل النافد والمنخفض فقط: /export out"
    )
    await update.effective_message.reply_document(
        document=InputFile(export_file, filename="products_export.xlsx"),
        caption=caption,
    )


async def cmd_template(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    template = _build_inventory_template()
    await update.effective_message.reply_document(
        document=InputFile(template, filename="products_template.xlsx"),
        caption="قالب استيراد المنتجات. املأ ورقة products ثم أرسل الملف إلى هذه المحادثة للمراجعة.",
    )


async def handle_inventory_document(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.effective_message
    if message is None or message.document is None:
        return
    if not _is_inventory_admin(update):
        await message.reply_text("رفع ملفات المنتجات متاح لحساب المدير فقط وفي محادثة خاصة.")
        return

    document = message.document
    filename = document.file_name or ""
    if not filename.lower().endswith((".xlsx", ".csv")):
        await message.reply_text("أرسل ملفًا بصيغة .xlsx أو .csv فقط. استخدم /template لتنزيل القالب.")
        return
    if document.file_size and document.file_size > MAX_FILE_BYTES:
        await message.reply_text("حجم الملف أكبر من الحد المسموح (5 MB).")
        return

    try:
        telegram_file = await context.bot.get_file(document.file_id)
        content = bytes(await telegram_file.download_as_bytearray())
        rows = parse_inventory_file(filename, content)
        details = preview_inventory_details(rows)
    except InventoryImportError as exc:
        await message.reply_text(str(exc))
        return
    except Exception:
        logger.exception("Failed to read administrator inventory file.")
        await message.reply_text("تعذرت قراءة الملف أو الاتصال بقاعدة البيانات. لم يتم تغيير أي منتج؛ حاول مرة أخرى.")
        return

    added = details["added"]
    updated = details["updated"]
    unchanged = details["unchanged"]
    if added == 0 and updated == 0:
        await message.reply_text(
            f"📄 الملف: {filename[:100]}\n"
            f"عدد الصفوف: {len(rows)}\n"
            "✅ جميع القيم مطابقة لقاعدة البيانات الحالية — لا توجد أي تغييرات لتطبيقها."
        )
        return

    request_id = uuid4().hex
    context.user_data["pending_inventory_import"] = {
        "request_id": request_id,
        "rows": rows,
        "created_at": time.time(),
        "filename": filename[:100],
    }
    keyboard = InlineKeyboardMarkup([
        [
            InlineKeyboardButton("✅ تأكيد التحديث", callback_data=f"inventory_import:{request_id}:confirm"),
            InlineKeyboardButton("إلغاء", callback_data=f"inventory_import:{request_id}:cancel"),
        ]
    ])
    lines = [
        f"📄 معاينة الملف: {filename[:100]}",
        f"الصفوف: {len(rows)} | جديد: {added} | سيتم تحديثه: {updated} | بدون تغيير: {unchanged}",
    ]
    if details["warnings"]:
        lines.append("\n🚨 تحذيرات مهمة:")
        lines.extend(details["warnings"])
        if details["total_warnings"] > len(details["warnings"]):
            lines.append(f"… و{details['total_warnings'] - len(details['warnings'])} تحذيرات أخرى")
    if details["new_samples"]:
        lines.append("\n🆕 أمثلة المنتجات الجديدة:")
        lines.extend(details["new_samples"])
    if details["diffs"]:
        lines.append("\n✏️ الفروقات الفعلية:")
        lines.extend(details["diffs"])
        if updated > len(details["diffs"]):
            lines.append(f"… و{updated - len(details['diffs'])} تعديلات أخرى")
    lines.append("\nلم تُحفظ أي تغييرات بعد. راجع الفروقات ثم أكّد الاستيراد.")
    await message.reply_text("\n".join(lines)[:4000], reply_markup=keyboard)


async def handle_inventory_import_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if not _is_inventory_admin(update):
        await query.answer("هذا الإجراء متاح للمدير فقط.", show_alert=True)
        return

    await query.answer()
    pending = context.user_data.get("pending_inventory_import")
    parts = (query.data or "").split(":")
    request_id = parts[1] if len(parts) == 3 else ""
    action = parts[2] if len(parts) == 3 else ""
    if not pending or pending.get("request_id") != request_id:
        await query.edit_message_text("هذه المعاينة قديمة أو غير موجودة. أرسل الملف من جديد.")
        return

    if action == "cancel":
        context.user_data.pop("pending_inventory_import", None)
        await query.edit_message_text("تم إلغاء الاستيراد؛ لم يتم تغيير قاعدة البيانات.")
        return

    if action != "confirm" or time.time() - pending.get("created_at", 0) > 900:
        context.user_data.pop("pending_inventory_import", None)
        await query.edit_message_text("انتهت صلاحية معاينة الملف. أرسل الملف من جديد.")
        return

    try:
        res = import_products_with_batch(pending["rows"], filename=pending.get("filename", ""))
        added, updated, batch_id = res["added"], res["updated"], res["batch_id"]
    except InventoryImportError as exc:
        context.user_data.pop("pending_inventory_import", None)
        await query.edit_message_text(str(exc))
        return
    except Exception:
        context.user_data.pop("pending_inventory_import", None)
        logger.exception("Administrator inventory import failed.")
        await query.edit_message_text("فشل الاستيراد ولم تُعتمد الدفعة. راجع سجلات الخدمة أو أعد المحاولة.")
        return

    context.user_data.pop("pending_inventory_import", None)
    undo_kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("↩️ تراجع عن هذه الدفعة", callback_data=f"inventory_undo:{batch_id}")]
    ])
    await query.edit_message_text(
        f"✅ اكتمل تحديث قاعدة البيانات بنجاح (دفعة #{batch_id}).\n"
        f"منتجات جديدة: {added}\n"
        f"منتجات محدّثة: {updated}\n"
        f"الإجمالي: {added + updated}\n\n"
        "💡 يمكنك التراجع فوراً بالزر أدناه أو لاحقاً عبر الأمر /undo.",
        reply_markup=undo_kb,
    )


def _format_undo_result(res: dict) -> str:
    if not res.get("ok"):
        return f"⚠️ {res.get('error')}"
    extra = f"\n• منتجات أُخفيت (مرتبطة بطلبات): {res['deactivated']}" if res.get("deactivated") else ""
    return (
        f"↩️ تم التراجع عن الدفعة #{res['batch_id']} ({res.get('filename') or 'ملف'}):\n"
        f"• منتجات أُعيدت لقيمتها السابقة: {res['restored']}\n"
        f"• منتجات جديدة حُذفت: {res['removed']}{extra}"
    )


async def cmd_undo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_inventory_admin(update):
        await update.effective_message.reply_text("هذا الأمر متاح لحساب المدير فقط في محادثة خاصة.")
        return
    res = undo_import_batch()
    await update.effective_message.reply_text(_format_undo_result(res))


async def handle_inventory_undo_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None:
        return
    if not _is_inventory_admin(update):
        await query.answer("هذا الإجراء متاح للمدير فقط.", show_alert=True)
        return
    await query.answer()
    try:
        batch_id = int((query.data or "").split(":", 1)[1])
    except (IndexError, ValueError):
        await query.edit_message_text("معرّف الدفعة غير صالح.")
        return
    res = undo_import_batch(batch_id)
    await query.edit_message_text(_format_undo_result(res))


async def cmd_web(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Send a personal, time-limited magic login link to the customer storefront (/store)."""
    chat = update.effective_chat
    user = update.effective_user
    if chat is None or user is None:
        return
    if chat.type != "private":
        await update.effective_message.reply_text("🔒 لحماية حسابك، أرسل `/web` في محادثة خاصة مع البوت للحصول على رابط الدخول.", parse_mode="Markdown")
        return
    from app.storefront import create_signed_token, get_public_base_url

    with SessionLocal() as db:
        store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")

    token = create_signed_token(str(user.id))
    login_url = f"{get_public_base_url()}/store/login?t={token}"
    kb = InlineKeyboardMarkup([
        [InlineKeyboardButton("🌐 فتح متجر الويب بحسابي", url=login_url)]
    ])
    await update.effective_message.reply_text(
        f"🌐 **متجر {settings.store_name} على الويب**\n\n"
        "اضغط الزر أدناه للدخول مباشرةً بحسابك (صالح لمدة ساعة واحدة):\n"
        "• سلتك وطلباتك **متزامنة تلقائياً** بين الموقع وتيليجرام.\n"
        "• لا تشارك هذا الرابط الشخصي مع أي شخص.",
        parse_mode="Markdown",
        reply_markup=kb,
    )


async def cmd_tabs(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "⌨️ تم إظهار التبويبات السفلية. يمكنك إخفاؤها في أي وقت بالضغط على «🔽 إخفاء التبويبات».",
        reply_markup=_tabs_keyboard(),
    )


def build_application() -> Application:
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
    app = Application.builder().token(settings.telegram_bot_token.strip()).build()
    app.post_init = _register_bot_commands
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("cart", cmd_cart))
    app.add_handler(CommandHandler("orders", cmd_orders))
    app.add_handler(CommandHandler("best", cmd_best))
    app.add_handler(CommandHandler("bundles", cmd_bundles))
    app.add_handler(CommandHandler("offers", cmd_offers))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("template", cmd_template))
    app.add_handler(CommandHandler("export", cmd_export))
    app.add_handler(CommandHandler("stats", cmd_stats))
    app.add_handler(CommandHandler("manage", cmd_manage))
    app.add_handler(CommandHandler("find", cmd_find))
    app.add_handler(CommandHandler("price", cmd_price))
    app.add_handler(CommandHandler("stock", cmd_stock))
    app.add_handler(CommandHandler("pending", cmd_pending))
    app.add_handler(CommandHandler("missed", cmd_missed))
    app.add_handler(CommandHandler("undo", cmd_undo))
    app.add_handler(CommandHandler("wizard", cmd_wizard))
    app.add_handler(CommandHandler("faq", cmd_faq))
    app.add_handler(CommandHandler("web", cmd_web))
    app.add_handler(CommandHandler("tabs", cmd_tabs))
    app.add_handler(CallbackQueryHandler(handle_inventory_import_callback, pattern=r"^inventory_import:[a-f0-9]{32}:(confirm|cancel)$"))
    app.add_handler(CallbackQueryHandler(handle_inventory_undo_callback, pattern=r"^inventory_undo:\d+$"))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.Document.ALL, handle_inventory_document))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))
    return app
