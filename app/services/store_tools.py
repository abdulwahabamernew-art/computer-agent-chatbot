import uuid
from sqlalchemy import or_
from sqlalchemy.orm import Session

from app.db.models import (
    CartItem,
    Customer,
    ConversationMessage,
    Escalation,
    MissedDemand,
    Order,
    OrderFeedback,
    OrderItem,
    OrderTrackingEvent,
    Policy,
    Product,
)
from app.services.compatibility import check_products_compatibility


def serialize_product(p: Product) -> dict:
    return {
        "sku": p.sku,
        "name": p.name,
        "brand": p.brand,
        "category": p.category,
        "subcategory": p.subcategory,
        "price_usd": p.price_usd,
        "stock_qty": p.stock_qty,
        "in_stock": p.stock_qty > 0,
        "warranty_months": p.warranty_months,
        "description": p.description,
        "specs": p.specs_json,
        "image_url": p.image_url or "",
    }


# ---------- Catalog discovery: best sellers, bundles, offers ----------

BEST_SELLER_SKUS = [
    "NET-TPL-WR840N", "NET-TPL-MR400", "ACC-LOG-M185", "ACC-UPS-650VA",
    "NET-TPL-WA801ND", "LAP-ASU-VIVOBOOK15", "CAM-DAHUA-KIT4", "LAP-MSI-CYBORG15",
    "SSD-SAM-970-1TB", "NET-TPL-AX73", "LAP-LEN-T490", "NET-KT-GIGA",
    "NET-TPL-MR100", "CAM-DAH-BUL2MP", "NET-TPL-SG105", "LAP-LEN-T480",
]

BUNDLES = {
    "home_network": {
        "name": "باقة الإنترنت المنزلي",
        "skus": ["NET-TPL-MR400", "ACC-UPS-650VA", "NET-CAB-CAT6-305"],
        "note": "راوتر 4G + بطارية احتياطية + كيبل شبكة — إنترنت مستقر حتى مع انقطاع الكهرباء",
    },
    "home_network_kt": {
        "name": "باقة الإنترنت الاقتصادي",
        "skus": ["NET-KT-GIGA", "ACC-UPS-650VA", "NET-CAB-CAT6-Q"],
        "note": "مودم KT الكوري + بطارية احتياطية + كيبل شبكة — الخيار الأوفر لإنترنت الشبكات اللاسلكية",
    },
    "cctv_shop": {
        "name": "باقة كاميرات المحلات (Dahua)",
        "skus": ["CAM-DAHUA-KIT4", "NET-TPL-SG1016PE"],
        "note": "طقم 4 كاميرات Dahua كامل + سويتش PoE — مراقبة شاملة لمحلك",
    },
    "cctv_ip": {
        "name": "باقة كاميرات IP عالية الدقة (Hikvision)",
        "skus": ["CAM-HIK-IPKIT", "NET-TPL-SG1016PE"],
        "note": "طقم 4 كاميرات IP من Hikvision + سويتش PoE — وضوح عالٍ للمحلات والشركات",
    },
    "cctv_single": {
        "name": "باقة كاميرا واحدة للمحل",
        "skus": ["CAM-DAH-BUL2MP", "CAM-DAH-XVR8CH"],
        "note": "كاميرا داهوا خارجية + مسجل 8 قنوات — نقطة بداية مراقبة مثالية",
    },
    "gaming_pc": {
        "name": "باقة تجميعة الألعاب",
        "skus": ["CPU-AMD-7600", "MB-MSI-B650M", "RAM-KIN-32D5", "GPU-MSI-4060", "SSD-SAM-970-1TB", "PSU-COR-650"],
        "note": "تجميعة متوازنة لألعاب 1080p/1440p مع فحص توافق كامل",
    },
    "student_laptop": {
        "name": "باقة الطالب الذكية",
        "skus": ["LAP-ASU-VIVOBOOK15", "ACC-LOG-M185", "ACC-BAG-156"],
        "note": "لابتوب دراسة + ماوس لاسلكي + حقيبة ظهر — جاهز للجامعة",
    },
    "office_used": {
        "name": "باقة المكتب الاقتصادي",
        "skus": ["LAP-LEN-T490", "ACC-LOG-M185", "NET-ACC-PATCH5M"],
        "note": "ثينك باد مستعمل موثوق + ماوس + وصلة شبكة — مكتب كامل بأقل تكلفة",
    },
}


def get_best_sellers(db: Session, limit: int = 8) -> dict:
    target_skus = BEST_SELLER_SKUS[:limit]
    rows = db.query(Product).filter(Product.sku.in_(target_skus), Product.is_active.is_(True)).all()
    by_sku = {p.sku: p for p in rows}
    products = [serialize_product(by_sku[sku]) for sku in target_skus if sku in by_sku]
    return {"ok": True, "products": products}


def get_bundles(db: Session) -> dict:
    all_skus = list({sku for b in BUNDLES.values() for sku in b["skus"]})
    rows = db.query(Product).filter(Product.sku.in_(all_skus), Product.is_active.is_(True)).all()
    by_sku = {p.sku: p for p in rows}
    bundles = []
    for key, b in BUNDLES.items():
        items, total, complete = [], 0.0, True
        for sku in b["skus"]:
            p = by_sku.get(sku)
            if p:
                items.append(serialize_product(p))
                total += p.price_usd
            else:
                complete = False
        bundles.append({"key": key, "name": b["name"], "note": b["note"], "items": items, "total_usd": round(total, 2), "complete": complete})
    return {"ok": True, "bundles": bundles}


def get_offers(db: Session) -> dict:
    """Low-stock highlights (urgency) + best sellers — no invented discounts."""
    low = (
        db.query(Product)
        .filter(Product.is_active.is_(True), Product.stock_qty.between(1, 3))
        .order_by(Product.stock_qty.asc(), Product.price_usd.desc())
        .limit(6)
        .all()
    )
    return {
        "ok": True,
        "low_stock": [serialize_product(p) for p in low],
        "best_sellers": get_best_sellers(db, limit=5)["products"],
    }

def get_or_create_customer(
    db: Session,
    telegram_user_id: str,
    full_name: str = "",
    username: str = "",
) -> Customer:
    cust = db.query(Customer).filter(Customer.telegram_user_id == str(telegram_user_id)).first()
    if not cust:
        cust = Customer(
            telegram_user_id=str(telegram_user_id),
            full_name=full_name,
            username=username,
        )
        db.add(cust)
        db.commit()
        db.refresh(cust)
    else:
        changed = False
        if full_name and not cust.full_name:
            cust.full_name = full_name
            changed = True
        if username and cust.username != username:
            cust.username = username
            changed = True
        if changed:
            db.commit()
    return cust


def search_products(
    db: Session,
    query: str = "",
    category: str = "",
    max_price: float | None = None,
    in_stock_only: bool = False,
    limit: int = 8,
) -> list[dict]:
    q = db.query(Product).filter(Product.is_active.is_(True))

    if category:
        cat_like = f"%{category.strip()}%"
        q = q.filter(or_(Product.category.ilike(cat_like), Product.subcategory.ilike(cat_like)))

    if max_price is not None and max_price > 0:
        q = q.filter(Product.price_usd <= max_price)

    if in_stock_only:
        q = q.filter(Product.stock_qty > 0)

    if query:
        for term in query.strip().split():
            like = f"%{term}%"
            q = q.filter(
                or_(
                    Product.name.ilike(like),
                    Product.brand.ilike(like),
                    Product.sku.ilike(like),
                    Product.category.ilike(like),
                    Product.subcategory.ilike(like),
                    Product.description.ilike(like),
                )
            )

    results = q.order_by(Product.stock_qty.desc(), Product.price_usd.asc()).limit(limit).all()
    return [serialize_product(p) for p in results]


def get_product_by_sku(db: Session, sku: str) -> dict | None:
    p = db.query(Product).filter(Product.sku.ilike(sku.strip()), Product.is_active.is_(True)).first()
    return serialize_product(p) if p else None


def get_alternatives(db: Session, sku: str, limit: int = 3) -> list[dict]:
    target = db.query(Product).filter(Product.sku.ilike(sku.strip())).first()
    if not target:
        return []

    candidates = (
        db.query(Product)
        .filter(
            Product.is_active.is_(True),
            Product.id != target.id,
            Product.stock_qty > 0,
            Product.category == target.category,
        )
        .all()
    )
    # Prioritize same subcategory, then closest price
    candidates.sort(
        key=lambda p: (
            0 if p.subcategory == target.subcategory else 1,
            abs(p.price_usd - target.price_usd),
        )
    )
    return [serialize_product(p) for p in candidates[:limit]]


def check_compatibility_by_skus(db: Session, skus: list[str]) -> dict:
    clean_skus = [s.strip().upper() for s in skus if s and s.strip()]
    products = db.query(Product).filter(Product.sku.in_(clean_skus)).all()
    found_skus = {p.sku for p in products}
    missing = [s for s in clean_skus if s not in found_skus]
    result = check_products_compatibility(products)
    result["checked_products"] = [{"sku": p.sku, "name": p.name} for p in products]
    result["missing_skus"] = missing
    return result


def get_policy(db: Session, topic: str = "") -> list[dict]:
    q = db.query(Policy)
    if topic:
        like = f"%{topic.strip()}%"
        q = q.filter(or_(Policy.topic.ilike(like), Policy.title.ilike(like), Policy.content.ilike(like)))
    return [{"topic": p.topic, "title": p.title, "content": p.content} for p in q.all()]


def log_missed_demand(
    db: Session,
    telegram_user_id: str,
    requested_query: str,
    matched_sku: str = "",
    reason: str = "out_of_stock",
) -> dict:
    rec = MissedDemand(
        telegram_user_id=str(telegram_user_id),
        requested_query=requested_query[:300],
        matched_sku=matched_sku[:50],
        reason=reason,
    )
    db.add(rec)
    db.commit()
    return {"logged": True, "reason": reason, "query": requested_query}


# ---------- Cart & Orders ----------

def add_to_cart(db: Session, customer: Customer, sku: str, qty: int = 1) -> dict:
    if qty < 1:
        return {"ok": False, "error": "الكمية يجب أن تكون 1 على الأقل."}

    product = db.query(Product).filter(Product.sku.ilike(sku.strip()), Product.is_active.is_(True)).first()
    if not product:
        return {"ok": False, "error": f"المنتج غير موجود: {sku}"}

    if product.stock_qty <= 0:
        log_missed_demand(db, customer.telegram_user_id, product.name, product.sku, "out_of_stock")
        return {"ok": False, "error": f"نفدت كمية المنتج {product.name} حاليًا."}

    item = (
        db.query(CartItem)
        .filter(CartItem.customer_id == customer.id, CartItem.product_id == product.id)
        .first()
    )
    new_qty = (item.qty if item else 0) + qty
    if new_qty > product.stock_qty:
        return {
            "ok": False,
            "error": f"الكمية المطلوبة من {product.name} غير متوفرة حالياً بالمخزون. يمكنك تقليل الكمية أو التواصل معنا لتأمينها.",
        }

    if item:
        item.qty = new_qty
    else:
        item = CartItem(customer_id=customer.id, product_id=product.id, qty=qty)
        db.add(item)
    db.commit()
    return {"ok": True, "cart": view_cart(db, customer)}


def remove_from_cart(db: Session, customer: Customer, sku: str) -> dict:
    product = db.query(Product).filter(Product.sku.ilike(sku.strip())).first()
    if not product:
        return {"ok": False, "error": "المنتج غير موجود."}
    db.query(CartItem).filter(
        CartItem.customer_id == customer.id,
        CartItem.product_id == product.id,
    ).delete()
    db.commit()
    return {"ok": True, "cart": view_cart(db, customer)}


def clear_cart(db: Session, customer: Customer) -> dict:
    db.query(CartItem).filter(CartItem.customer_id == customer.id).delete()
    db.commit()
    return {"ok": True, "items": [], "total_usd": 0.0}


def view_cart(db: Session, customer: Customer) -> dict:
    rows = db.query(CartItem).filter(CartItem.customer_id == customer.id).all()
    items = []
    total = 0.0
    for r in rows:
        subtotal = round(r.product.price_usd * r.qty, 2)
        total += subtotal
        items.append({
            "sku": r.product.sku,
            "name": r.product.name,
            "unit_price_usd": r.product.price_usd,
            "qty": r.qty,
            "subtotal_usd": subtotal,
        })
    return {"items": items, "total_usd": round(total, 2), "item_count": sum(i["qty"] for i in items)}


def create_order_from_cart(
    db: Session,
    customer: Customer,
    customer_name: str,
    phone: str,
    city: str,
    notes: str = "",
) -> dict:
    rows = db.query(CartItem).filter(CartItem.customer_id == customer.id).all()
    if not rows:
        return {"ok": False, "error": "السلة فارغة. أضف منتجات أولًا قبل إتمام الطلب."}

    # Re-validate live stock atomically inside the transaction
    total = 0.0
    for r in rows:
        if r.product.stock_qty < r.qty:
            return {
                "ok": False,
                "error": f"الكمية المطلوبة من {r.product.name} غير متوفرة حالياً بالمخزون.",
            }
        total += r.product.price_usd * r.qty

    order_code = f"ORD-{uuid.uuid4().hex[:6].upper()}"
    order = Order(
        order_code=order_code,
        customer_id=customer.id,
        customer_name=customer_name.strip(),
        phone=phone.strip(),
        city=city.strip(),
        notes=notes.strip(),
        total_usd=round(total, 2),
        status="new",
    )
    db.add(order)
    db.flush()

    db.add(OrderTrackingEvent(order_id=order.id, status="new", note="تم استلام طلبك بنجاح"))

    low_stock_alerts = []
    for r in rows:
        db.add(OrderItem(
            order_id=order.id,
            sku=r.product.sku,
            product_name=r.product.name,
            unit_price_usd=r.product.price_usd,
            qty=r.qty,
        ))
        r.product.stock_qty -= r.qty
        if r.product.stock_qty <= 3:
            low_stock_alerts.append({
                "sku": r.product.sku,
                "name": r.product.name,
                "stock_qty": r.product.stock_qty,
            })

    db.query(CartItem).filter(CartItem.customer_id == customer.id).delete()

    customer.full_name = customer_name.strip() or customer.full_name
    customer.phone = phone.strip() or customer.phone
    customer.city = city.strip() or customer.city

    db.commit()
    db.refresh(order)

    return {
        "ok": True,
        "order_code": order.order_code,
        "total_usd": order.total_usd,
        "status": order.status,
        "customer_name": order.customer_name,
        "phone": order.phone,
        "city": order.city,
        "items": [
            {
                "sku": it.sku,
                "name": it.product_name,
                "qty": it.qty,
                "unit_price_usd": it.unit_price_usd,
            }
            for it in order.items
        ],
        "low_stock_alerts": low_stock_alerts,
    }


ORDER_STATUS_AR = {
    "new": "جديد - بانتظار التأكيد",
    "confirmed": "تم التأكيد - قيد التجهيز",
    "shipped": "تم الشحن - في الطريق إليك",
    "delivered": "تم التوصيل",
    "cancelled": "ملغي",
}


def list_customer_orders(db: Session, customer: Customer, limit: int = 5) -> dict:
    orders = (
        db.query(Order)
        .filter(Order.customer_id == customer.id)
        .order_by(Order.id.desc())
        .limit(limit)
        .all()
    )
    return {
        "ok": True,
        "orders": [
            {
                "order_code": o.order_code,
                "status": o.status,
                "status_ar": ORDER_STATUS_AR.get(o.status, o.status),
                "total_usd": o.total_usd,
                "city": o.city,
                "created_at": o.created_at.isoformat() if o.created_at else None,
                "item_count": len(o.items),
            }
            for o in orders
        ],
    }


def get_order_tracking(db: Session, order_code: str, customer: Customer | None = None) -> dict:
    q = db.query(Order).filter(Order.order_code.ilike(order_code.strip()))
    if customer is not None:
        q = q.filter(Order.customer_id == customer.id)
    order = q.first()
    if not order:
        return {"ok": False, "error": f"لم يتم العثور على طلب برقم {order_code}."}
    timeline = [
        {
            "status": e.status,
            "status_ar": ORDER_STATUS_AR.get(e.status, e.status),
            "note": e.note or "",
            "at": e.created_at.isoformat() if e.created_at else None,
        }
        for e in order.tracking_events
    ]
    return {
        "ok": True,
        "order_code": order.order_code,
        "status": order.status,
        "status_ar": ORDER_STATUS_AR.get(order.status, order.status),
        "total_usd": order.total_usd,
        "city": order.city,
        "customer_name": order.customer_name,
        "phone": order.phone,
        "items": [
            {"sku": it.sku, "name": it.product_name, "qty": it.qty, "unit_price_usd": it.unit_price_usd}
            for it in order.items
        ],
        "timeline": timeline,
    }

def get_order_status(db: Session, order_code: str, customer: Customer | None = None) -> dict:
    q = db.query(Order).filter(Order.order_code.ilike(order_code.strip()))
    if customer is not None:
        q = q.filter(Order.customer_id == customer.id)
    order = q.first()
    if not order:
        return {"ok": False, "error": f"لم يتم العثور على طلب برقم {order_code}."}
    return {
        "ok": True,
        "order_code": order.order_code,
        "status": order.status,
        "total_usd": order.total_usd,
        "city": order.city,
        "items": [
            {"sku": it.sku, "name": it.product_name, "qty": it.qty, "unit_price_usd": it.unit_price_usd}
            for it in order.items
        ],
    }


def update_order_status(db: Session, order_code: str, new_status: str) -> dict:
    allowed = {"new", "confirmed", "shipped", "delivered", "cancelled"}
    if new_status not in allowed:
        return {"ok": False, "error": f"حالة غير صالحة: {new_status}"}
    order = db.query(Order).filter(Order.order_code.ilike(order_code.strip())).first()
    if not order:
        return {"ok": False, "error": "الطلب غير موجود."}

    old_status = order.status
    if old_status == new_status:
        return {"ok": True, "order_code": order.order_code, "status": order.status, "customer_id": order.customer_id, "unchanged": True}
    order.status = new_status
    db.add(OrderTrackingEvent(order_id=order.id, status=new_status, note=ORDER_STATUS_AR.get(new_status, new_status)))
    # Return stock if cancelled from an active status
    if new_status == "cancelled" and old_status != "cancelled":
        for it in order.items:
            prod = db.query(Product).filter(Product.sku == it.sku).first()
            if prod:
                prod.stock_qty += it.qty

    db.commit()
    return {
        "ok": True,
        "order_code": order.order_code,
        "status": order.status,
        "customer_id": order.customer_id,
    }


def create_escalation(db: Session, customer: Customer, reason: str, summary: str = "") -> dict:
    esc = Escalation(customer_id=customer.id, reason=reason[:300], summary=summary)
    customer.handoff_active = True
    db.add(esc)
    db.commit()
    return {"ok": True, "escalation_id": esc.id, "handoff_active": True}


# ---------- Post-delivery feedback (CSAT) ----------

def submit_order_feedback(db: Session, customer: Customer, order_code: str, rating: int) -> dict:
    """Save (or update) the customer's 1-5 star rating for a delivered order."""
    if rating < 1 or rating > 5:
        return {"ok": False, "error": "التقييم يجب أن يكون بين 1 و5 نجوم."}
    order = (
        db.query(Order)
        .filter(Order.order_code.ilike(order_code.strip()), Order.customer_id == customer.id)
        .first()
    )
    if not order:
        return {"ok": False, "error": f"لم يتم العثور على طلب برقم {order_code}."}
    if order.status != "delivered":
        return {"ok": False, "error": "التقييم متاح بعد توصيل الطلب."}
    fb = db.query(OrderFeedback).filter(OrderFeedback.order_id == order.id).first()
    if fb:
        fb.rating = rating
    else:
        fb = OrderFeedback(order_id=order.id, customer_id=customer.id, rating=rating)
        db.add(fb)
    db.commit()
    return {"ok": True, "order_code": order.order_code, "rating": rating}


def get_customer_summary(db: Session, customer: Customer) -> dict:
    """Rich customer context for the admin (panel + escalation alerts)."""
    orders = (
        db.query(Order)
        .filter(Order.customer_id == customer.id)
        .order_by(Order.id.desc())
        .limit(5)
        .all()
    )
    total_spent = sum(o.total_usd for o in orders)
    last_msgs = (
        db.query(ConversationMessage)
        .filter(ConversationMessage.customer_id == customer.id)
        .order_by(ConversationMessage.id.desc())
        .limit(4)
        .all()
    )
    last_msgs.reverse()
    return {
        "customer_id": customer.id,
        "full_name": customer.full_name or "",
        "username": customer.username or "",
        "telegram_user_id": customer.telegram_user_id,
        "phone": customer.phone or "",
        "city": customer.city or "",
        "orders_count": len(orders),
        "total_spent_usd": round(total_spent, 2),
        "orders": [
            {
                "order_code": o.order_code,
                "status": o.status,
                "status_ar": ORDER_STATUS_AR.get(o.status, o.status),
                "total_usd": o.total_usd,
                "created_at": o.created_at.isoformat() if o.created_at else None,
            }
            for o in orders
        ],
        "recent_messages": [
            {"role": m.role, "text": (m.text or "")[:300]} for m in last_msgs
        ],
    }


# ---------- Admin panel queries ----------

def list_all_orders(db: Session, status: str = "", limit: int = 100) -> list[dict]:
    q = db.query(Order).order_by(Order.id.desc())
    if status:
        q = q.filter(Order.status == status)
    rows = q.limit(limit).all()
    return [
        {
            "id": o.id,
            "order_code": o.order_code,
            "customer_name": o.customer_name,
            "phone": o.phone,
            "city": o.city,
            "notes": o.notes or "",
            "total_usd": o.total_usd,
            "status": o.status,
            "status_ar": ORDER_STATUS_AR.get(o.status, o.status),
            "item_count": len(o.items),
            "created_at": o.created_at.isoformat() if o.created_at else None,
            "items": [
                {"sku": it.sku, "name": it.product_name, "qty": it.qty, "unit_price_usd": it.unit_price_usd}
                for it in o.items
            ],
        }
        for o in rows
    ]


def list_all_products(
    db: Session,
    q: str = "",
    category: str = "",
    low_only: bool = False,
) -> list[dict]:
    query = db.query(Product)
    if category.strip():
        query = query.filter(Product.category == category.strip())
    if q.strip():
        term = f"%{q.strip()}%"
        query = query.filter(
            or_(
                Product.name.ilike(term),
                Product.sku.ilike(term),
                Product.brand.ilike(term),
            )
        )
    if low_only:
        query = query.filter(Product.stock_qty <= 3)
    rows = query.order_by(Product.category.asc(), Product.name.asc()).all()
    out = []
    for p in rows:
        item = serialize_product(p)
        item["is_active"] = bool(p.is_active)
        out.append(item)
    return out


def update_product_price_stock(
    db: Session,
    sku: str,
    price_usd: float | None = None,
    stock_qty: int | None = None,
    is_active: bool | None = None,
) -> dict:
    p = db.query(Product).filter(Product.sku.ilike(sku.strip())).first()
    if not p:
        return {"ok": False, "error": "المنتج غير موجود."}
    if price_usd is not None:
        if price_usd < 0:
            return {"ok": False, "error": "السعر لا يمكن أن يكون سالباً."}
        p.price_usd = round(price_usd, 2)
    if stock_qty is not None:
        if stock_qty < 0:
            return {"ok": False, "error": "الكمية لا يمكن أن تكون سالبة."}
        p.stock_qty = stock_qty
    if is_active is not None:
        p.is_active = bool(is_active)
    db.commit()
    item = serialize_product(p)
    item["is_active"] = bool(p.is_active)
    return {"ok": True, "product": item}


def create_product_admin(
    db: Session,
    sku: str,
    name: str,
    brand: str,
    category: str,
    price_usd: float,
    stock_qty: int,
    warranty_months: int = 0,
    description: str = "",
    image_url: str = "",
) -> dict:
    sku_clean = sku.strip().upper()
    name_clean = name.strip()
    brand_clean = brand.strip()
    category_clean = category.strip()
    if not (sku_clean and name_clean and brand_clean and category_clean):
        return {"ok": False, "error": "يرجى تعبئة الحقول المطلوبة: SKU، الاسم، الماركة، والقسم."}
    if price_usd < 0 or stock_qty < 0 or warranty_months < 0:
        return {"ok": False, "error": "السعر والكمية والضمان لا يمكن أن تكون سالبة."}
    existing = db.query(Product).filter(Product.sku.ilike(sku_clean)).first()
    if existing:
        return {"ok": False, "error": f"رمز المنتج {sku_clean} مستخدم بالفعل."}
    p = Product(
        sku=sku_clean,
        name=name_clean,
        brand=brand_clean,
        category=category_clean,
        price_usd=round(price_usd, 2),
        stock_qty=stock_qty,
        warranty_months=warranty_months,
        description=description.strip(),
        image_url=image_url.strip(),
        is_active=True,
    )
    db.add(p)
    db.commit()
    item = serialize_product(p)
    item["is_active"] = True
    return {"ok": True, "product": item}


def list_missed_demand(db: Session, limit: int = 100) -> list[dict]:
    rows = db.query(MissedDemand).order_by(MissedDemand.id.desc()).limit(limit).all()
    return [
        {
            "id": r.id,
            "telegram_user_id": r.telegram_user_id,
            "requested_query": r.requested_query,
            "matched_sku": r.matched_sku,
            "reason": r.reason,
            "created_at": r.created_at.isoformat() if r.created_at else "",
        }
        for r in rows
    ]


def list_escalations(db: Session, status: str = "", limit: int = 100) -> list[dict]:
    q = db.query(Escalation)
    if status.strip():
        q = q.filter(Escalation.status == status.strip())
    rows = q.order_by(Escalation.id.desc()).limit(limit).all()
    out = []
    for e in rows:
        cust = db.query(Customer).filter(Customer.id == e.customer_id).first()
        out.append({
            "id": e.id,
            "customer_name": cust.full_name if cust else "-",
            "username": cust.username if cust else "",
            "telegram_user_id": cust.telegram_user_id if cust else "",
            "phone": cust.phone if cust else "",
            "reason": e.reason,
            "summary": e.summary,
            "status": e.status,
            "created_at": e.created_at.isoformat() if e.created_at else "",
        })
    return out


def resolve_escalation(db: Session, escalation_id: int) -> dict:
    e = db.query(Escalation).filter(Escalation.id == escalation_id).first()
    if not e:
        return {"ok": False, "error": "التصعيد غير موجود."}
    e.status = "resolved"
    cust = db.query(Customer).filter(Customer.id == e.customer_id).first()
    if cust is not None:
        cust.handoff_active = False
    db.commit()
    return {"ok": True, "id": e.id, "status": e.status}


def get_dashboard_stats(db: Session) -> dict:
    total_orders = db.query(Order).count()
    revenue_rows = db.query(Order).filter(Order.status != "cancelled").all()
    revenue = round(sum(o.total_usd for o in revenue_rows), 2)
    open_orders = db.query(Order).filter(Order.status.in_(["new", "confirmed", "shipped"])).count()
    feedback_rows = db.query(OrderFeedback).all()
    avg_rating = (
        round(sum(f.rating for f in feedback_rows) / len(feedback_rows), 2) if feedback_rows else None
    )
    low_stock = (
        db.query(Product)
        .filter(Product.is_active.is_(True), Product.stock_qty.between(1, 3))
        .count()
    )
    out_of_stock = (
        db.query(Product)
        .filter(Product.is_active.is_(True), Product.stock_qty <= 0)
        .count()
    )
    return {
        "total_orders": total_orders,
        "revenue_usd": revenue,
        "open_orders": open_orders,
        "products_count": db.query(Product).filter(Product.is_active.is_(True)).count(),
        "customers_count": db.query(Customer).count(),
        "avg_rating": avg_rating,
        "feedback_count": len(feedback_rows),
        "low_stock_count": low_stock,
        "out_of_stock_count": out_of_stock,
        "open_escalations": db.query(Escalation).filter(Escalation.status == "open").count(),
        "missed_demand_count": db.query(MissedDemand).count(),
    }
