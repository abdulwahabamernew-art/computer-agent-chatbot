import logging
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ChatAction
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from app.ai.agent import agent, clear_conversation_history
from app.config import settings
from app.db.database import SessionLocal
from app.services import store_tools

logger = logging.getLogger(__name__)


def _format_cart_text(cart: dict) -> str:
    if not cart["items"]:
        return "🛒 سلتك فارغة حاليًا.\nيمكنك تصفح المنتجات أو سؤال البوت عمّا تحتاجه."
    lines = ["🛒 محتويات سلتك الحالية:"]
    for item in cart["items"]:
        lines.append(
            f"• {item['name']} (`{item['sku']}`)\n"
            f"  الكمية: {item['qty']} × ${item['unit_price_usd']} = ${item['subtotal_usd']}"
        )
    lines.append(f"\n💰 **الإجمالي:** ${cart['total_usd']}")
    lines.append("\nلإتمام الطلب، أرسل لي رسالة تتضمن: **الاسم الكامل، رقم الهاتف، والمدينة**.")
    return "\n".join(lines)


def _format_orders_text(orders: list[dict]) -> str:
    if not orders:
        return "📦 لا توجد طلبات بعد.\nتصفح المنتجات أو اسألني عمّا تحتاجه، وسأساعدك في إنشاء طلبك الأول."
    lines = ["📦 **طلباتي الأخيرة:**", ""]
    for o in orders:
        lines.append(f"• **{o['order_code']}** — {o['status_ar']}")
        lines.append(f"  💰 الإجمالي: ${o['total_usd']} | 🏙 المدينة: {o['city']} | 🧩 القطع: {o['item_count']}")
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
    lines.append(f"\n💰 **الإجمالي:** ${t['total_usd']}")
    return "\n".join(lines)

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


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    with SessionLocal() as db:
        store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")

    welcome = (
        f"أهلًا بك في **{settings.store_name}**! 💻🌐\n\n"
        "يمكنني مساعدتك في:\n"
        "• البحث عن لابتوبات، قطع تجميع، شبكات، شاشات وإكسسوارات.\n"
        "• ترشيح جهاز أو باقة حسب **استخدامك وميزانيتك**.\n"
        "• **فحص التوافق** بين القطع (CPU / Motherboard / RAM / PSU / PoE).\n"
        "• إضافة المنتجات للسلة وتأكيد طلبك مباشرة.\n\n"
        "اختر قسمًا أو اكتب سؤالك مباشرة 👇"
    )
    await update.message.reply_text(welcome, reply_markup=_category_keyboard(), parse_mode="Markdown")


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    text = (
        "الأوامر المتاحة:\n"
        "/start - القائمة الرئيسية والأقسام\n"
        "/cart - عرض السلة الحالية\n"
        "/orders - طلباتي وتتبعها (أو /orders ORD-XXXXXX)\n"
        "/clear - بدء محادثة جديدة ومسح السجل\n"
        "/resume - إعادة تفعيل المساعد الذكي بعد التحويل البشري\n"
        "/help - عرض المساعدة\n\n"
        "مثال سؤال: *أريد راوتر Wi-Fi 6 مع سويتش PoE لكاميرات المراقبة*."
    )
    await update.message.reply_text(text, parse_mode="Markdown")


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
        reply_markup=InlineKeyboardMarkup(buttons) if buttons else _category_keyboard(),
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
    await update.message.reply_text(text, parse_mode="Markdown")

async def cmd_clear(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")
        clear_conversation_history(db, customer)
        customer.handoff_active = False
        db.commit()
    await update.message.reply_text("✅ تم مسح سجل المحادثة. يمكنك بدء سؤال جديد الآن!")


async def cmd_resume(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user = update.effective_user
    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")
        customer.handoff_active = False
        db.commit()
    await update.message.reply_text("✅ تم إعادة تفعيل المساعد الذكي. كيف أساعدك؟")


async def handle_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()
    data = query.data or ""
    user = query.from_user

    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")

        if data.startswith("cat:"):
            category = data.split(":", 1)[1]
            products = store_tools.search_products(db, category=category, in_stock_only=True, limit=6)
            if not products:
                await query.message.reply_text("لا توجد منتجات متوفرة في هذا القسم حاليًا.")
                return
            lines = [f"📦 أبرز المنتجات المتوفرة في قسم **{category}**:"]
            for p in products:
                lines.append(f"• **{p['name']}** (`{p['sku']}`)\n  ${p['price_usd']} | المتوفر: {p['stock_qty']}")
            await query.message.reply_text(
                "\n".join(lines),
                reply_markup=_product_actions_keyboard(products),
                parse_mode="Markdown",
            )

        elif data.startswith("add:"):
            sku = data.split(":", 1)[1]
            res = store_tools.add_to_cart(db, customer, sku, 1)
            if res.get("ok"):
                await query.message.reply_text(
                    f"✅ تمت إضافة `{sku}` إلى السلة.\n"
                    f"الإجمالي الحالي: **${res['cart']['total_usd']}** ({res['cart']['item_count']} قطعة)",
                    reply_markup=InlineKeyboardMarkup([
                        [InlineKeyboardButton("🛒 عرض السلة وإتمام الطلب", callback_data="action:cart")]
                    ]),
                    parse_mode="Markdown",
                )
            else:
                await query.message.reply_text(f"⚠️ {res.get('error')}")

        elif data.startswith("rm:"):
            sku = data.split(":", 1)[1]
            res = store_tools.remove_from_cart(db, customer, sku)
            await query.message.reply_text(_format_cart_text(res["cart"]), parse_mode="Markdown")

        elif data == "action:cart":
            cart = store_tools.view_cart(db, customer)
            await query.message.reply_text(_format_cart_text(cart), parse_mode="Markdown")

        elif data == "action:clear_cart":
            store_tools.clear_cart(db, customer)
            await query.message.reply_text("🗑 تم تفريغ السلة بنجاح.")

        elif data == "action:human":
            esc = store_tools.create_escalation(db, customer, "طلب العميل التحدث مع موظف عبر الزر")
            await query.message.reply_text(
                "👨‍💼 تم تحويل محادثتك إلى فريق المبيعات والدعم الفني. سيتواصل معك موظف في أقرب وقت.\n"
                "(لإعادة تفعيل المساعد الذكي لاحقًا، أرسل /resume)"
            )
            await _notify_admin(
                context,
                f"🚨 طلب تواصل بشري #{esc['escalation_id']}\n"
                f"العميل: {customer.full_name} (@{customer.username})\n"
                f"ID: {customer.telegram_user_id}",
            )

        elif data.startswith("ord:"):
            # Admin order status button: ord:ORDER_CODE:STATUS
            parts = data.split(":")
            if len(parts) == 3:
                _, order_code, new_status = parts
                res = store_tools.update_order_status(db, order_code, new_status)
                if res.get("ok"):
                    await query.message.reply_text(f"✅ تم تحديث حالة الطلب `{order_code}` إلى: **{new_status}**", parse_mode="Markdown")
                else:
                    await query.message.reply_text(f"⚠️ {res.get('error')}")


async def _send_agent_reply(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    customer,
    reply,
) -> None:
    kb = _product_actions_keyboard(reply.suggested_skus)
    await update.message.reply_text(reply.text, reply_markup=kb)

    if reply.created_order:
        o = reply.created_order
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

    if reply.escalated:
        e = reply.escalated
        await _notify_admin(
            context,
            f"🚨 تحويل لموظف بشري #{e['escalation_id']}\n"
            f"العميل: {customer.full_name} (@{customer.username})\n"
            f"ID: {customer.telegram_user_id}\n"
            f"السبب: {e['reason']}\n"
            f"الملخص: {e['summary']}",
        )


async def handle_text_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    user = update.effective_user
    text = update.message.text.strip()

    with SessionLocal() as db:
        customer = store_tools.get_or_create_customer(db, str(user.id), user.full_name or "", user.username or "")

        if customer.handoff_active:
            await update.message.reply_text(
                "محادثتك محوّلة حاليًا لموظف بشري وسيتم الرد عليك قريبًا.\n"
                "إذا رغبت في العودة للمساعد الذكي الآن، أرسل /resume."
            )
            return

        try:
            await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
        except Exception:
            pass  # Typing indicator is cosmetic; never let it abort the agent run

        try:
            reply = agent.handle_message(db, customer, user_text=text)
        except Exception as exc:
            logger.exception("Agent error for user %s: %s", user.id, exc)
            await update.message.reply_text("عذرًا، واجهت مشكلة تقنية لحظية أثناء معالجة طلبك. حاول مرة أخرى.")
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

        try:
            await context.bot.send_chat_action(chat_id=update.effective_chat.id, action=ChatAction.TYPING)
        except Exception:
            pass  # Typing indicator is cosmetic; never let it abort the agent run

        try:
            tg_file = await context.bot.get_file(voice.file_id)
            audio_bytes = bytes(await tg_file.download_as_bytearray())
            mime_type = voice.mime_type or "audio/ogg"
            reply = agent.handle_message(
                db,
                customer,
                audio_bytes=audio_bytes,
                audio_mime_type=mime_type,
            )
        except Exception as exc:
            logger.exception("Voice agent error for user %s: %s", user.id, exc)
            await update.message.reply_text("عذرًا، ما قدرت أفهم الرسالة الصوتية الآن بسبب مشكلة لحظية. جرّب إرسالها مرة ثانية أو اكتب طلبك.")
            return

        await _send_agent_reply(update, context, customer, reply)


def build_application() -> Application:
    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is not configured.")
    app = Application.builder().token(settings.telegram_bot_token.strip()).build()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("cart", cmd_cart))
    app.add_handler(CommandHandler("orders", cmd_orders))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CallbackQueryHandler(handle_callback))
    app.add_handler(MessageHandler(filters.VOICE, handle_voice_message))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_message))
    return app
