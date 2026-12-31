"""Web admin panel (/admin) — same FastAPI app, HTTP Basic auth.

Enabled only when ADMIN_PANEL_PASSWORD is set. If empty, every /admin route
returns 503 so the panel can never be exposed by accident.

Pages:
  GET  /admin                 -> dashboard (stats + latest orders + low stock)
  GET  /admin/orders?status=  -> orders list with status filter
  POST /admin/orders/{code}/status  -> change status + notify customer on Telegram
  GET  /admin/products        -> product list (search/filter/add/toggle)
  POST /admin/products/add    -> create new product
  POST /admin/products/{sku}/update -> update price / stock
  POST /admin/products/{sku}/toggle -> activate / deactivate product
  GET  /admin/feedback        -> customer ratings
  GET  /admin/missed          -> missed demand queries
  GET  /admin/escalations     -> human handoff escalations
  POST /admin/escalations/{id}/resolve -> mark escalation resolved
"""

import html
import logging
import secrets

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from app.bot.handlers import send_customer_status_message
from app.config import settings
from app.db.database import SessionLocal
from app.db.models import OrderFeedback
from app.services import store_tools

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])
security = HTTPBasic(auto_error=False)

STATUS_OPTIONS = [
    ("", "كل الحالات"),
    ("new", "جديد - بانتظار التأكيد"),
    ("confirmed", "تم التأكيد - قيد التجهيز"),
    ("shipped", "تم الشحن - في الطريق إليك"),
    ("delivered", "تم التوصيل"),
    ("cancelled", "ملغي"),
]


def _require_panel_enabled() -> None:
    if not settings.admin_panel_password:
        raise HTTPException(
            status_code=503,
            detail="Admin panel is disabled. Set ADMIN_PANEL_PASSWORD in Render Environment.",
        )


async def require_admin(credentials: HTTPBasicCredentials | None = Depends(security)) -> str:
    _require_panel_enabled()
    if credentials is None:
        raise HTTPException(status_code=401, detail="Authentication required", headers={"WWW-Authenticate": "Basic"})
    user_ok = secrets.compare_digest(credentials.username, settings.admin_panel_username or "admin")
    pass_ok = secrets.compare_digest(credentials.password, settings.admin_panel_password)
    if not (user_ok and pass_ok):
        raise HTTPException(status_code=401, detail="Invalid credentials", headers={"WWW-Authenticate": "Basic"})
    return credentials.username


def _page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} — {html.escape(settings.store_name)}</title>
<style>
  body {{ font-family: system-ui, Tahoma, sans-serif; background:#f4f6fb; color:#1c2434; margin:0; padding:20px; }}
  .wrap {{ max-width:1150px; margin:0 auto; }}
  h1 {{ font-size:24px; margin:4px 0 14px; }}
  nav a {{ margin-left:14px; color:#2b5cff; text-decoration:none; font-weight:600; }}
  .cards {{ display:flex; flex-wrap:wrap; gap:12px; margin:14px 0 22px; }}
  .card {{ background:#fff; border-radius:12px; padding:14px 18px; min-width:150px; box-shadow:0 1px 4px rgba(0,0,0,.08); }}
  .card .num {{ font-size:26px; font-weight:700; }}
  .card .lbl {{ color:#667085; font-size:13px; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; border-radius:12px; overflow:hidden; box-shadow:0 1px 4px rgba(0,0,0,.08); margin-bottom:22px; }}
  th, td {{ padding:10px 12px; border-bottom:1px solid #eef1f6; text-align:right; font-size:14px; vertical-align:top; }}
  th {{ background:#eef2ff; }}
  .badge {{ background:#eef2ff; border-radius:999px; padding:2px 10px; font-size:12px; white-space:nowrap; }}
  button {{ background:#2b5cff; color:#fff; border:0; border-radius:8px; padding:6px 12px; cursor:pointer; font-weight:600; }}
  button:hover {{ background:#1e48d8; }}
  select, input[type=number] {{ padding:6px 8px; border:1px solid #ccd3e0; border-radius:8px; }}
  .muted {{ color:#667085; font-size:12px; }}
  .err {{ background:#ffe9e9; color:#8a1c1c; padding:10px 14px; border-radius:10px; margin-bottom:14px; }}
  .ok {{ background:#e7f8ec; color:#14632e; padding:10px 14px; border-radius:10px; margin-bottom:14px; }}
</style>
</head>
<body><div class="wrap">
<nav>
  <a href="/admin">📊 الرئيسية</a>
  <a href="/admin/orders">📦 الطلبات</a>
  <a href="/admin/products">🧩 المنتجات</a>
  <a href="/admin/feedback">⭐ التقييمات</a>
  <a href="/admin/missed">📉 طلبات ضائعة</a>
  <a href="/admin/escalations">🚨 التصعيدات</a>
</nav>
{body}
</div></body></html>"""


def _status_select(current: str, prefix: str = "") -> str:
    opts = ""
    for value, label in STATUS_OPTIONS[1:]:
        selected = " selected" if value == current else ""
        opts += f'<option value="{value}"{selected}>{html.escape(label)}</option>'
    return f'<select name="status">{opts}</select>'


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def admin_home(request: Request, username: str = Depends(require_admin)):
    with SessionLocal() as db:
        stats = store_tools.get_dashboard_stats(db)
        latest = store_tools.list_all_orders(db, limit=10)
        products = store_tools.list_all_products(db)
    low = [p for p in products if 0 < p["stock_qty"] <= 3]
    out = [p for p in products if p["stock_qty"] <= 0]

    cards = "".join(
        f'<div class="card"><div class="num">{html.escape(str(v))}</div><div class="lbl">{html.escape(k)}</div></div>'
        for k, v in [
            ("إجمالي الطلبات", stats["total_orders"]),
            ("الإيرادات ($)", stats["revenue_usd"]),
            ("طلبات مفتوحة", stats["open_orders"]),
            ("المنتجات", stats["products_count"]),
            ("العملاء", stats["customers_count"]),
            ("متوسط التقييم ⭐", stats["avg_rating"] if stats["avg_rating"] is not None else "-"),
            ("تصعيدات مفتوحة", stats["open_escalations"]),
            ("طلبات ضائعة", stats["missed_demand_count"]),
        ]
    )
    rows = "".join(
        f"<tr><td>{html.escape(o['order_code'])}</td><td>{html.escape(o['customer_name'])}<br>"
        f'<span class="muted">{html.escape(o["phone"])} — {html.escape(o["city"])}</span></td>'
        f"<td>${o['total_usd']}</td><td><span class=\"badge\">{html.escape(o['status_ar'])}</span></td>"
        f"<td class=\"muted\">{html.escape((o['created_at'] or '')[:16].replace('T', ' '))}</td></tr>"
        for o in latest
    )
    low_rows = "".join(
        f"<tr><td>{html.escape(p['name'])}</td><td>{html.escape(p['sku'])}</td><td>{p['stock_qty']}</td></tr>"
        for p in low + out
    )
    body = f"""
<h1>لوحة تحكم {html.escape(settings.store_name)}</h1>
<p class="muted">مرحباً {html.escape(username)} — إدارة الطلبات والمنتجات والتقييمات من مكان واحد.</p>
<div class="cards">{cards}</div>
<h2>📦 أحدث الطلبات</h2>
<table><tr><th>رقم الطلب</th><th>العميل</th><th>الإجمالي</th><th>الحالة</th><th>التاريخ</th></tr>{rows or '<tr><td colspan="5">لا توجد طلبات بعد</td></tr>'}</table>
<h2>⚠️ تنبيهات المخزون (قاربت النفاد أو نافدة)</h2>
<table><tr><th>المنتج</th><th>SKU</th><th>الكمية</th></tr>{low_rows or '<tr><td colspan="3">المخزون سليم</td></tr>'}</table>
"""
    return HTMLResponse(_page("لوحة التحكم", body))


@router.get("/orders", response_class=HTMLResponse)
async def admin_orders(request: Request, status: str = "", username: str = Depends(require_admin)):
    with SessionLocal() as db:
        orders = store_tools.list_all_orders(db, status=status, limit=200)
    filter_opts = "".join(
        f'<option value="{v}"{" selected" if v == status else ""}>{html.escape(lbl)}</option>'
        for v, lbl in STATUS_OPTIONS
    )
    rows = ""
    for o in orders:
        items = "<br>".join(
            f"• {html.escape(it['name'])} ({html.escape(it['sku'])}) × {it['qty']}"
            for it in o["items"]
        )
        rows += f"""<tr>
<td><b>{html.escape(o['order_code'])}</b><br><span class="muted">{html.escape((o['created_at'] or '')[:16].replace('T', ' '))}</span></td>
<td>{html.escape(o['customer_name'])}<br><span class="muted">{html.escape(o['phone'])} — {html.escape(o['city'])}</span></td>
<td>{items}</td><td>${o['total_usd']}</td>
<td><span class="badge">{html.escape(o['status_ar'])}</span>
<form method="post" action="/admin/orders/{html.escape(o['order_code'])}/status" style="margin-top:6px">
{_status_select(o['status'])} <button type="submit">تحديث</button>
</form></td></tr>"""
    err = request.query_params.get("error", "")
    ok_msg = request.query_params.get("ok", "")
    body = f"""
<h1>📦 الطلبات</h1>
{'<div class="err">' + html.escape(err) + "</div>" if err else ""}
{'<div class="ok">' + html.escape(ok_msg) + "</div>" if ok_msg else ""}
<form method="get" action="/admin/orders" style="margin-bottom:14px">
<select name="status">{filter_opts}</select> <button type="submit">تصفية</button>
</form>
<table><tr><th>الطلب</th><th>العميل</th><th>القطع</th><th>الإجمالي</th><th>الحالة / تحديث</th></tr>
{rows or '<tr><td colspan="5">لا توجد طلبات مطابقة</td></tr>'}</table>
"""
    return HTMLResponse(_page("الطلبات", body))


@router.post("/orders/{order_code}/status", include_in_schema=False)
async def admin_update_order_status(
    order_code: str,
    request: Request,
    status: str = Form(...),
    username: str = Depends(require_admin),
):
    with SessionLocal() as db:
        res = store_tools.update_order_status(db, order_code, status)
    if not res.get("ok"):
        return RedirectResponse(
            url=f"/admin/orders?error={html.escape(res.get('error', 'حدث خطأ'))}", status_code=303
        )
    # Notify the customer on Telegram (same helper as the bot buttons).
    from app.main import tg_app

    if tg_app is not None and not res.get("unchanged"):
        try:
            await send_customer_status_message(tg_app.bot, order_code, status)
        except Exception as exc:  # never fail the panel action because of Telegram
            logger.warning("Panel: failed to notify customer for %s: %s", order_code, exc)
    return RedirectResponse(
        url=f"/admin/orders?ok={html.escape('تم تحديث حالة الطلب ' + order_code + ' وإشعار العميل')}",
        status_code=303,
    )


@router.get("/products", response_class=HTMLResponse)
async def admin_products(
    request: Request,
    q: str = "",
    category: str = "",
    low: int = 0,
    username: str = Depends(require_admin),
):
    with SessionLocal() as db:
        all_prods = store_tools.list_all_products(db)
        categories = sorted({p["category"] for p in all_prods if p.get("category")})
        products = store_tools.list_all_products(db, q=q, category=category, low_only=bool(low))
    cat_opts = '<option value="">كل الأقسام</option>' + "".join(
        f'<option value="{html.escape(c)}"{" selected" if c == category else ""}>{html.escape(c)}</option>'
        for c in categories
    )
    add_cat_opts = "".join(
        f'<option value="{html.escape(c)}">{html.escape(c)}</option>'
        for c in (categories or ["Laptops", "Networking", "Cameras", "Components", "Accessories"])
    )
    rows = ""
    for p in products:
        active = p.get("is_active", True)
        status_txt = (
            ("✅ متوفر" if p["stock_qty"] > 0 else "❌ نافد")
            if active
            else "⛔ معطّل"
        )
        toggle_label = "تعطيل" if active else "تفعيل"
        toggle_bg = "#667085" if active else "#14632e"
        rows += f"""<tr>
<td>{html.escape(p['name'])}<br><span class="muted">{html.escape(p['sku'])} — {html.escape(p['category'])}</span></td>
<td><form method="post" action="/admin/products/{html.escape(p['sku'])}/update" style="display:flex;gap:6px;align-items:center">
<input type="number" step="0.01" min="0" name="price_usd" value="{p['price_usd']}" style="width:90px" title="السعر بالدولار">
<input type="number" step="1" min="0" name="stock_qty" value="{p['stock_qty']}" style="width:80px" title="الكمية بالمخزون">
<button type="submit">حفظ</button></form></td>
<td>{status_txt}<form method="post" action="/admin/products/{html.escape(p['sku'])}/toggle" style="margin-top:6px">
<input type="hidden" name="active" value="{'0' if active else '1'}">
<button type="submit" style="background:{toggle_bg};padding:4px 10px;font-size:12px">{toggle_label}</button></form></td></tr>"""
    err = request.query_params.get("error", "")
    ok_msg = request.query_params.get("ok", "")
    body = f"""
<h1>🧩 المنتجات ({len(products)})</h1>
{'<div class="err">' + html.escape(err) + "</div>" if err else ""}
{'<div class="ok">' + html.escape(ok_msg) + "</div>" if ok_msg else ""}
<form method="get" action="/admin/products" style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:14px">
  <input type="text" name="q" value="{html.escape(q)}" placeholder="بحث بالاسم أو SKU أو الماركة" style="padding:6px 10px;border:1px solid #ccd3e0;border-radius:8px;min-width:220px">
  <select name="category">{cat_opts}</select>
  <label style="font-size:13px"><input type="checkbox" name="low" value="1"{' checked' if low else ''}> مخزون منخفض/نافد فقط (≤3)</label>
  <button type="submit">تصفية</button>
  <a href="/admin/products" class="muted" style="text-decoration:none">إعادة ضبط</a>
</form>
<details style="background:#fff;padding:12px 16px;border-radius:12px;box-shadow:0 1px 4px rgba(0,0,0,.08);margin-bottom:16px">
  <summary style="cursor:pointer;font-weight:700">➕ إضافة منتج جديد</summary>
  <form method="post" action="/admin/products/add" style="display:flex;flex-wrap:wrap;gap:8px;margin-top:12px;align-items:center">
    <input type="text" name="sku" required placeholder="SKU (مثال: LAP-HP-15)" style="padding:6px 8px;border:1px solid #ccd3e0;border-radius:8px">
    <input type="text" name="name" required placeholder="اسم المنتج" style="padding:6px 8px;border:1px solid #ccd3e0;border-radius:8px;min-width:200px">
    <input type="text" name="brand" required placeholder="الماركة" style="padding:6px 8px;border:1px solid #ccd3e0;border-radius:8px">
    <select name="category" required>{add_cat_opts}</select>
    <input type="number" step="0.01" min="0" name="price_usd" required placeholder="السعر ($)" style="width:100px">
    <input type="number" step="1" min="0" name="stock_qty" required value="5" placeholder="الكمية" style="width:90px">
    <input type="number" step="1" min="0" name="warranty_months" value="12" placeholder="الضمان (شهر)" style="width:110px">
    <input type="text" name="description" placeholder="وصف مختصر (اختياري)" style="padding:6px 8px;border:1px solid #ccd3e0;border-radius:8px;min-width:240px">
    <button type="submit">إضافة المنتج</button>
  </form>
</details>
<table><tr><th>المنتج</th><th>السعر ($) / الكمية</th><th>الحالة</th></tr>{rows or '<tr><td colspan="3">لا توجد منتجات مطابقة</td></tr>'}</table>
"""
    return HTMLResponse(_page("المنتجات", body))


@router.post("/products/add", include_in_schema=False)
async def admin_add_product(
    sku: str = Form(...),
    name: str = Form(...),
    brand: str = Form(...),
    category: str = Form(...),
    price_usd: float = Form(...),
    stock_qty: int = Form(...),
    warranty_months: int = Form(12),
    description: str = Form(""),
    username: str = Depends(require_admin),
):
    with SessionLocal() as db:
        res = store_tools.create_product_admin(
            db,
            sku=sku,
            name=name,
            brand=brand,
            category=category,
            price_usd=price_usd,
            stock_qty=stock_qty,
            warranty_months=warranty_months,
            description=description,
        )
    if not res.get("ok"):
        return RedirectResponse(
            url=f"/admin/products?error={html.escape(res.get('error', 'حدث خطأ'))}", status_code=303
        )
    return RedirectResponse(
        url=f"/admin/products?ok={html.escape('تم إضافة المنتج ' + sku.strip().upper())}", status_code=303
    )


@router.post("/products/{sku}/toggle", include_in_schema=False)
async def admin_toggle_product(
    sku: str,
    active: int = Form(...),
    username: str = Depends(require_admin),
):
    with SessionLocal() as db:
        res = store_tools.update_product_price_stock(db, sku, is_active=bool(active))
    if not res.get("ok"):
        return RedirectResponse(
            url=f"/admin/products?error={html.escape(res.get('error', 'حدث خطأ'))}", status_code=303
        )
    msg = "تم تفعيل المنتج " if active else "تم تعطيل المنتج "
    return RedirectResponse(
        url=f"/admin/products?ok={html.escape(msg + sku)}", status_code=303
    )


@router.post("/products/{sku}/update", include_in_schema=False)
async def admin_update_product(
    sku: str,
    price_usd: float = Form(...),
    stock_qty: int = Form(...),
    username: str = Depends(require_admin),
):
    with SessionLocal() as db:
        res = store_tools.update_product_price_stock(db, sku, price_usd=price_usd, stock_qty=stock_qty)
    if not res.get("ok"):
        return RedirectResponse(
            url=f"/admin/products?error={html.escape(res.get('error', 'حدث خطأ'))}", status_code=303
        )
    return RedirectResponse(
        url=f"/admin/products?ok={html.escape('تم تحديث المنتج ' + sku)}", status_code=303
    )


@router.get("/feedback", response_class=HTMLResponse)
async def admin_feedback(username: str = Depends(require_admin)):
    with SessionLocal() as db:
        rows = (
            db.query(OrderFeedback)
            .order_by(OrderFeedback.id.desc())
            .limit(100)
            .all()
        )
        data = [
            {
                "order_code": f.order.order_code if f.order else "-",
                "customer": f.customer.full_name if f.customer else "-",
                "rating": f.rating,
                "at": f.created_at.isoformat() if f.created_at else "",
            }
            for f in rows
        ]
    body_rows = "".join(
        f"<tr><td>{html.escape(d['order_code'])}</td><td>{html.escape(d['customer'])}</td>"
        f"<td>{'⭐' * d['rating']} ({d['rating']}/5)</td>"
        f"<td class=\"muted\">{html.escape(d['at'][:16].replace('T', ' '))}</td></tr>"
        for d in data
    )
    body = f"""
<h1>⭐ تقييمات العملاء</h1>
<table><tr><th>الطلب</th><th>العميل</th><th>التقييم</th><th>التاريخ</th></tr>
{body_rows or '<tr><td colspan="4">لا توجد تقييمات بعد — ستظهر هنا بعد توصيل أول طلب وتقييمه</td></tr>'}</table>
"""
    return HTMLResponse(_page("التقييمات", body))


@router.get("/missed", response_class=HTMLResponse)
async def admin_missed(username: str = Depends(require_admin)):
    with SessionLocal() as db:
        items = store_tools.list_missed_demand(db, limit=150)
    reason_ar = {"out_of_stock": "نافد من المخزون", "not_found": "غير موجود بالكتالوج"}
    rows = "".join(
        f"<tr><td>{html.escape(it['requested_query'])}</td>"
        f"<td>{html.escape(it['matched_sku'] or '-')}</td>"
        f"<td><span class=\"badge\">{html.escape(reason_ar.get(it['reason'], it['reason']))}</span></td>"
        f"<td class=\"muted\">{html.escape(it['telegram_user_id'] or '-')}</td>"
        f"<td class=\"muted\">{html.escape((it['created_at'] or '')[:16].replace('T', ' '))}</td></tr>"
        for it in items
    )
    body = f"""
<h1>📉 الطلبات الضائعة ({len(items)})</h1>
<p class="muted">المنتجات التي بحث عنها العملاء ولم تكن متوفرة أو غير موجودة في الكتالوج.</p>
<table><tr><th>ما طلبه العميل</th><th>أقرب SKU</th><th>السبب</th><th>معرّف تيليجرام</th><th>التاريخ</th></tr>
{rows or '<tr><td colspan="5">لا توجد طلبات ضائعة مسجلة بعد</td></tr>'}</table>
"""
    return HTMLResponse(_page("الطلبات الضائعة", body))


@router.get("/escalations", response_class=HTMLResponse)
async def admin_escalations(request: Request, status: str = "", username: str = Depends(require_admin)):
    with SessionLocal() as db:
        items = store_tools.list_escalations(db, status=status, limit=150)
    status_ar = {"open": "مفتوح", "resolved": "تمت المعالجة"}
    rows = ""
    for e in items:
        action_html = (
            f'<form method="post" action="/admin/escalations/{e["id"]}/resolve">'
            f'<button type="submit" style="background:#14632e">تمت المعالجة</button></form>'
            if e["status"] == "open"
            else '<span class="muted">—</span>'
        )
        rows += (
            f"<tr><td>#{e['id']}</td>"
            f"<td>{html.escape(e['customer_name'])}<br><span class=\"muted\">{html.escape(e['phone'] or e['telegram_user_id'])}</span></td>"
            f"<td>{html.escape(e['reason'])}<br><span class=\"muted\">{html.escape(e['summary'])}</span></td>"
            f"<td><span class=\"badge\">{html.escape(status_ar.get(e['status'], e['status']))}</span></td>"
            f"<td class=\"muted\">{html.escape((e['created_at'] or '')[:16].replace('T', ' '))}</td>"
            f"<td>{action_html}</td></tr>"
        )
    ok_msg = request.query_params.get("ok", "")
    err = request.query_params.get("error", "")
    body = f"""
<h1>🚨 التصعيدات والتحويل البشري ({len(items)})</h1>
{'<div class="err">' + html.escape(err) + "</div>" if err else ""}
{'<div class="ok">' + html.escape(ok_msg) + "</div>" if ok_msg else ""}
<form method="get" action="/admin/escalations" style="margin-bottom:14px">
  <select name="status">
    <option value=""{' selected' if not status else ''}>كل الحالات</option>
    <option value="open"{' selected' if status == 'open' else ''}>مفتوح فقط</option>
    <option value="resolved"{' selected' if status == 'resolved' else ''}>تمت المعالجة</option>
  </select>
  <button type="submit">تصفية</button>
</form>
<table><tr><th>#</th><th>العميل</th><th>السبب / الملخص</th><th>الحالة</th><th>التاريخ</th><th>إجراء</th></tr>
{rows or '<tr><td colspan="6">لا توجد تصعيدات مطابقة</td></tr>'}</table>
"""
    return HTMLResponse(_page("التصعيدات", body))


@router.post("/escalations/{escalation_id}/resolve", include_in_schema=False)
async def admin_resolve_escalation(escalation_id: int, username: str = Depends(require_admin)):
    with SessionLocal() as db:
        res = store_tools.resolve_escalation(db, escalation_id)
    if not res.get("ok"):
        return RedirectResponse(
            url=f"/admin/escalations?error={html.escape(res.get('error', 'حدث خطأ'))}", status_code=303
        )
    return RedirectResponse(
        url=f"/admin/escalations?ok={html.escape(f'تم إغلاق التصعيد #{escalation_id} وإعادة تفعيل البوت للعميل')}",
        status_code=303,
    )
