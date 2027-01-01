"""Web admin panel (/admin) — same FastAPI app, HTTP Basic auth.

Enabled only when ADMIN_PANEL_PASSWORD is set. If empty, every /admin route
returns 503 so the panel can never be exposed by accident.

Pages:
  GET  /admin                        -> dashboard (stats + latest orders + low stock)
  GET  /admin/orders?status=         -> orders list with status filter & Excel export
  POST /admin/orders/{code}/status   -> change status + notify customer on Telegram
  GET  /admin/products               -> product list (search/filter/add/bulk-price/toggle)
  POST /admin/products/add           -> create new product
  POST /admin/products/bulk-price    -> bulk % price adjustment by category
  POST /admin/products/{sku}/update  -> quick update price / stock
  POST /admin/products/{sku}/toggle  -> activate / deactivate product
  GET  /admin/products/{sku}/edit    -> full product editor form
  POST /admin/products/{sku}/edit    -> save full product details
  GET  /admin/data                   -> import / export / full backup / import history & Undo
  GET  /admin/export/{kind}          -> Excel downloads (products, low-stock, template, orders, backup)
  POST /admin/import                 -> upload & apply Excel/CSV (supports partial updates)
  POST /admin/import/{id}/undo       -> revert an ImportBatch snapshot
  GET  /admin/policies               -> view & edit store policies (warranty, shipping, etc.)
  POST /admin/policies/{topic}/update-> save updated policy text
  GET  /admin/audit                  -> data quality check & slow-moving stock report
  GET  /admin/feedback               -> customer ratings
  GET  /admin/missed                 -> missed demand queries (ranked + raw)
  GET  /admin/escalations            -> human handoff escalations
  POST /admin/escalations/{id}/resolve -> mark escalation resolved
"""

import html
import json
import logging
import secrets
from io import BytesIO
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from openpyxl import Workbook
from sqlalchemy import func

from app.bot.handlers import _build_inventory_export, _build_inventory_template, send_customer_status_message
from app.config import settings
from app.db.database import SessionLocal
from app.db.models import (
    Customer,
    ImportBatch,
    MissedDemand,
    Order,
    OrderFeedback,
    OrderItem,
    Policy,
    Product,
)
from app.services import store_tools
from app.services.inventory_sync import (
    MAX_FILE_BYTES,
    InventoryImportError,
    import_products_with_batch,
    parse_inventory_file,
    preview_inventory_details,
    undo_import_batch,
)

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

TAB_MAPPED_CATEGORIES = {
    "Laptops", "Components", "Monitors", "Networking", "Cameras", "Cable", "Accessories",
}

_XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _redirect(path: str, ok: str = "", error: str = "") -> RedirectResponse:
    if error:
        sep = "&" if "?" in path else "?"
        return RedirectResponse(url=f"{path}{sep}error={quote(error)}", status_code=303)
    if ok:
        sep = "&" if "?" in path else "?"
        return RedirectResponse(url=f"{path}{sep}ok={quote(ok)}", status_code=303)
    return RedirectResponse(url=path, status_code=303)


def _xlsx_response(buf: BytesIO, filename: str) -> StreamingResponse:
    buf.seek(0)
    return StreamingResponse(
        buf,
        media_type=_XLSX_MIME,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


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
<link rel="icon" type="image/jpeg" href="/static/images/logo.jpg">
<style>
  body {{ font-family: system-ui, Tahoma, sans-serif; background:#f4f6fb; color:#1c2434; margin:0; padding:20px; }}
  .wrap {{ max-width:1180px; margin:0 auto; }}
  h1 {{ font-size:24px; margin:6px 0 14px; }}
  h2 {{ font-size:18px; margin:22px 0 10px; }}
  nav {{ display:flex; flex-wrap:wrap; gap:12px; background:#fff; padding:12px 16px; border-radius:12px; box-shadow:0 1px 4px rgba(0,0,0,.06); margin-bottom:16px; }}
  nav a {{ color:#2b5cff; text-decoration:none; font-weight:600; font-size:14px; white-space:nowrap; }}
  nav a:hover {{ text-decoration:underline; }}
  .cards {{ display:flex; flex-wrap:wrap; gap:12px; margin:14px 0 22px; }}
  .card {{ background:#fff; border-radius:12px; padding:14px 18px; min-width:145px; box-shadow:0 1px 4px rgba(0,0,0,.08); }}
  .card .num {{ font-size:26px; font-weight:700; }}
  .card .lbl {{ color:#667085; font-size:13px; }}
  .panel {{ background:#fff; padding:16px 18px; border-radius:12px; box-shadow:0 1px 4px rgba(0,0,0,.08); margin-bottom:16px; }}
  table {{ width:100%; border-collapse:collapse; background:#fff; border-radius:12px; overflow:hidden; box-shadow:0 1px 4px rgba(0,0,0,.08); margin-bottom:22px; }}
  th, td {{ padding:10px 12px; border-bottom:1px solid #eef1f6; text-align:right; font-size:14px; vertical-align:top; }}
  th {{ background:#eef2ff; }}
  .badge {{ background:#eef2ff; border-radius:999px; padding:2px 10px; font-size:12px; white-space:nowrap; display:inline-block; }}
  button, .btn {{ display:inline-block; background:#2b5cff; color:#fff; border:0; border-radius:8px; padding:7px 14px; cursor:pointer; font-weight:600; text-decoration:none; font-size:13px; }}
  button:hover, .btn:hover {{ background:#1e48d8; }}
  .btn-green {{ background:#14632e; }}
  .btn-green:hover {{ background:#0f4c23; }}
  .btn-gray {{ background:#667085; }}
  .btn-gray:hover {{ background:#4d5565; }}
  .btn-red {{ background:#b42318; }}
  .btn-red:hover {{ background:#8f1b13; }}
  select, input[type=number], input[type=text], textarea {{ padding:6px 10px; border:1px solid #ccd3e0; border-radius:8px; font-family:inherit; }}
  textarea {{ width:100%; box-sizing:border-box; min-height:90px; }}
  .muted {{ color:#667085; font-size:12px; }}
  .err {{ background:#ffe9e9; color:#8a1c1c; padding:10px 14px; border-radius:10px; margin-bottom:14px; white-space:pre-line; }}
  .ok {{ background:#e7f8ec; color:#14632e; padding:10px 14px; border-radius:10px; margin-bottom:14px; white-space:pre-line; }}
  .warn {{ background:#fff6e5; color:#8a5a00; padding:10px 14px; border-radius:10px; margin-bottom:14px; white-space:pre-line; }}
  .row-actions {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; }}
</style>
</head>
<body><div class="wrap">
<nav style="align-items:center">
  <img src="/static/images/logo.jpg" alt="{html.escape(settings.store_name)}" style="width:32px;height:32px;border-radius:8px;object-fit:cover;margin-left:4px">
  <a href="/admin">📊 الرئيسية</a>
  <a href="/admin/orders">📦 الطلبات</a>
  <a href="/admin/products">🧩 المنتجات</a>
  <a href="/admin/data">📥 استيراد/تصدير</a>
  <a href="/admin/policies">📜 السياسات</a>
  <a href="/admin/audit">🔍 فحص الجودة</a>
  <a href="/admin/feedback">⭐ التقييمات</a>
  <a href="/admin/missed">📉 طلبات ضائعة</a>
  <a href="/admin/escalations">🚨 التصعيدات</a>
</nav>
{body}
<footer style="margin-top:28px;padding:12px 0;border-top:1px solid #e2e8f0;text-align:center;color:#667085;font-size:13px">
  {html.escape(settings.store_name)} — تطوير النظام: <strong style="color:#1c2434">م عبدالوهاب عامر</strong>
</footer>
</div></body></html>"""


def _status_select(current: str) -> str:
    opts = "".join(
        f'<option value="{value}"{" selected" if value == current else ""}>{html.escape(label)}</option>'
        for value, label in STATUS_OPTIONS[1:]
    )
    return f'<select name="status">{opts}</select>'


def _alerts_html(request: Request) -> str:
    err = request.query_params.get("error", "")
    ok_msg = request.query_params.get("ok", "")
    warn_msg = request.query_params.get("warn", "")
    out = ""
    if err:
        out += f'<div class="err">{html.escape(err)}</div>'
    if warn_msg:
        out += f'<div class="warn">{html.escape(warn_msg)}</div>'
    if ok_msg:
        out += f'<div class="ok">{html.escape(ok_msg)}</div>'
    return out


def _build_orders_workbook(db) -> BytesIO:
    wb = Workbook()
    ws_o = wb.active
    ws_o.title = "orders"
    ws_o.append(["order_code", "status", "customer_name", "phone", "city", "total_usd", "notes", "created_at"])
    orders = db.query(Order).order_by(Order.id.desc()).all()
    for o in orders:
        ws_o.append([
            o.order_code, o.status, o.customer_name, o.phone, o.city,
            float(o.total_usd), o.notes or "", o.created_at.isoformat() if o.created_at else "",
        ])
    ws_o.freeze_panes = "A2"
    ws_o.auto_filter.ref = ws_o.dimensions

    ws_i = wb.create_sheet("order_items")
    ws_i.append(["order_code", "sku", "product_name", "unit_price_usd", "qty", "line_total_usd"])
    order_map = {o.id: o.order_code for o in orders}
    for it in db.query(OrderItem).order_by(OrderItem.id.desc()).all():
        ws_i.append([
            order_map.get(it.order_id, str(it.order_id)),
            it.sku, it.product_name, float(it.unit_price_usd), int(it.qty),
            round(float(it.unit_price_usd) * int(it.qty), 2),
        ])
    ws_i.freeze_panes = "A2"
    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def _build_full_backup_workbook(db) -> BytesIO:
    wb = Workbook()

    # 1. products
    ws_p = wb.active
    ws_p.title = "products"
    ws_p.append(["sku", "name", "brand", "category", "price_usd", "stock_qty", "subcategory", "warranty_months", "description", "specs_json", "image_url", "is_active"])
    for p in db.query(Product).order_by(Product.category.asc(), Product.sku.asc()).all():
        ws_p.append([
            p.sku, p.name, p.brand, p.category, float(p.price_usd), int(p.stock_qty),
            p.subcategory or "", int(p.warranty_months), p.description or "",
            json.dumps(p.specs_json, ensure_ascii=False) if p.specs_json else "",
            p.image_url or "",
            "true" if p.is_active else "false",
        ])
    ws_p.freeze_panes = "A2"

    # 2. orders & 3. order_items
    orders = db.query(Order).order_by(Order.id.desc()).all()
    order_map = {o.id: o.order_code for o in orders}
    ws_o = wb.create_sheet("orders")
    ws_o.append(["order_code", "status", "customer_name", "phone", "city", "total_usd", "notes", "created_at"])
    for o in orders:
        ws_o.append([
            o.order_code, o.status, o.customer_name, o.phone, o.city,
            float(o.total_usd), o.notes or "", o.created_at.isoformat() if o.created_at else "",
        ])
    ws_oi = wb.create_sheet("order_items")
    ws_oi.append(["order_code", "sku", "product_name", "unit_price_usd", "qty"])
    for it in db.query(OrderItem).order_by(OrderItem.id.desc()).all():
        ws_oi.append([order_map.get(it.order_id, ""), it.sku, it.product_name, float(it.unit_price_usd), int(it.qty)])

    # 4. customers
    customers = db.query(Customer).order_by(Customer.id.desc()).all()
    cust_map = {c.id: c.full_name for c in customers}
    ws_c = wb.create_sheet("customers")
    ws_c.append(["telegram_user_id", "full_name", "username", "phone", "city", "handoff_active", "created_at"])
    for c in customers:
        ws_c.append([
            c.telegram_user_id, c.full_name, c.username, c.phone, c.city,
            "true" if c.handoff_active else "false",
            c.created_at.isoformat() if c.created_at else "",
        ])

    # 5. missed_demand
    ws_m = wb.create_sheet("missed_demand")
    ws_m.append(["requested_query", "matched_sku", "reason", "telegram_user_id", "created_at"])
    for m in db.query(MissedDemand).order_by(MissedDemand.id.desc()).all():
        ws_m.append([m.requested_query, m.matched_sku, m.reason, m.telegram_user_id, m.created_at.isoformat() if m.created_at else ""])

    # 6. feedback
    ws_f = wb.create_sheet("feedback")
    ws_f.append(["order_code", "customer", "rating", "created_at"])
    for f in db.query(OrderFeedback).order_by(OrderFeedback.id.desc()).all():
        ws_f.append([order_map.get(f.order_id, ""), cust_map.get(f.customer_id, ""), f.rating, f.created_at.isoformat() if f.created_at else ""])

    # 7. policies
    ws_pol = wb.create_sheet("policies")
    ws_pol.append(["topic", "title", "content"])
    for pol in db.query(Policy).order_by(Policy.topic.asc()).all():
        ws_pol.append([pol.topic, pol.title, pol.content])

    buf = BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def admin_home(request: Request, username: str = Depends(require_admin)):
    with SessionLocal() as db:
        stats = store_tools.get_dashboard_stats(db)
        latest = store_tools.list_all_orders(db, limit=10)
        products = store_tools.list_all_products(db)
    low = [p for p in products if p.get("is_active", True) and 0 < p["stock_qty"] <= 3]
    out = [p for p in products if p.get("is_active", True) and p["stock_qty"] <= 0]

    cards = "".join(
        f'<div class="card"><div class="num">{html.escape(str(v))}</div><div class="lbl">{html.escape(k)}</div></div>'
        for k, v in [
            ("إجمالي الطلبات", stats["total_orders"]),
            ("الإيرادات ($)", stats["revenue_usd"]),
            ("طلبات مفتوحة", stats["open_orders"]),
            ("المنتجات النشطة", stats["products_count"]),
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
        f"<tr><td><a href=\"/admin/products/{html.escape(p['sku'])}/edit\">{html.escape(p['name'])}</a></td>"
        f"<td>{html.escape(p['sku'])}</td><td>{p['stock_qty']}</td></tr>"
        for p in out + low
    )
    body = f"""
<h1>لوحة تحكم {html.escape(settings.store_name)}</h1>
<p class="muted">مرحباً {html.escape(username)} — تحكم كامل بالمنتجات والطلبات والسياسات والاستيراد/التصدير من مكان واحد.</p>
<div class="row-actions" style="margin-bottom:14px">
  <a class="btn" href="/admin/data">📥 استيراد / تصدير / نسخ احتياطي</a>
  <a class="btn btn-green" href="/admin/export/backup">💾 تنزيل نسخة احتياطية شاملة</a>
  <a class="btn btn-gray" href="/admin/audit">🔍 فحص جودة البيانات</a>
</div>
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
    body = f"""
<h1>📦 الطلبات ({len(orders)})</h1>
{_alerts_html(request)}
<div class="row-actions" style="margin-bottom:14px">
  <form method="get" action="/admin/orders" class="row-actions">
    <select name="status">{filter_opts}</select> <button type="submit">تصفية</button>
  </form>
  <a class="btn btn-green" href="/admin/export/orders">📥 تصدير الطلبات Excel</a>
</div>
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
        return _redirect("/admin/orders", error=res.get("error", "حدث خطأ"))
    from app.main import tg_app

    if tg_app is not None and not res.get("unchanged"):
        try:
            await send_customer_status_message(tg_app.bot, order_code, status)
        except Exception as exc:
            logger.warning("Panel: failed to notify customer for %s: %s", order_code, exc)
    return _redirect("/admin/orders", ok=f"تم تحديث حالة الطلب {order_code} وإشعار العميل")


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
        status_txt = ("✅ متوفر" if p["stock_qty"] > 0 else "❌ نافد") if active else "⛔ معطّل"
        toggle_label = "إخفاء" if active else "إظهار"
        toggle_cls = "btn-gray" if active else "btn-green"
        sku_esc = html.escape(p["sku"])
        rows += f"""<tr>
<td><b>{html.escape(p['name'])}</b><br><span class="muted">{sku_esc} — {html.escape(p['category'])}</span></td>
<td><form method="post" action="/admin/products/{sku_esc}/update" class="row-actions">
<input type="number" step="0.01" min="0" name="price_usd" value="{p['price_usd']}" style="width:90px" title="السعر بالدولار">
<input type="number" step="1" min="0" name="stock_qty" value="{p['stock_qty']}" style="width:80px" title="الكمية بالمخزون">
<button type="submit">حفظ</button></form></td>
<td>{status_txt}<div class="row-actions" style="margin-top:6px">
<a class="btn" href="/admin/products/{sku_esc}/edit" style="padding:4px 10px;font-size:12px">✏️ تحرير كامل</a>
<form method="post" action="/admin/products/{sku_esc}/toggle">
<input type="hidden" name="active" value="{'0' if active else '1'}">
<button type="submit" class="{toggle_cls}" style="padding:4px 10px;font-size:12px">{toggle_label}</button></form></div></td></tr>"""

    body = f"""
<h1>🧩 المنتجات ({len(products)})</h1>
{_alerts_html(request)}
<div class="row-actions" style="margin-bottom:14px">
  <form method="get" action="/admin/products" class="row-actions">
    <input type="text" name="q" value="{html.escape(q)}" placeholder="بحث بالاسم أو SKU أو الماركة" style="min-width:220px">
    <select name="category">{cat_opts}</select>
    <label style="font-size:13px"><input type="checkbox" name="low" value="1"{' checked' if low else ''}> نافد/منخفض فقط (≤3)</label>
    <button type="submit">تصفية</button>
    <a href="/admin/products" class="muted" style="text-decoration:none">إعادة ضبط</a>
  </form>
  <a class="btn btn-green" href="/admin/export/products">📥 تصدير Excel</a>
  <a class="btn btn-gray" href="/admin/data">📤 استيراد / تراجع</a>
</div>
<details class="panel">
  <summary style="cursor:pointer;font-weight:700">➕ إضافة منتج جديد</summary>
  <form method="post" action="/admin/products/add" class="row-actions" style="margin-top:12px">
    <input type="text" name="sku" required placeholder="SKU (مثال: LAP-HP-15)">
    <input type="text" name="name" required placeholder="اسم المنتج" style="min-width:200px">
    <input type="text" name="brand" required placeholder="الماركة">
    <select name="category" required>{add_cat_opts}</select>
    <input type="number" step="0.01" min="0" name="price_usd" required placeholder="السعر ($)" style="width:100px">
    <input type="number" step="1" min="0" name="stock_qty" required value="5" placeholder="الكمية" style="width:90px">
    <input type="number" step="1" min="0" name="warranty_months" value="0" placeholder="الضمان (شهر - اختياري)" style="width:130px">
    <input type="text" name="description" placeholder="وصف مختصر (اختياري)" style="min-width:240px">
    <input type="text" name="image_url" placeholder="رابط الصورة https://... (اختياري)" dir="ltr" style="min-width:240px">
    <button type="submit">إضافة المنتج</button>
  </form>
</details>
<details class="panel">
  <summary style="cursor:pointer;font-weight:700">💹 تعديل جماعي للأسعار بنسبة مئوية</summary>
  <form method="post" action="/admin/products/bulk-price" class="row-actions" style="margin-top:12px">
    <select name="category">{cat_opts}</select>
    <input type="number" step="0.5" min="-80" max="200" name="percent" required placeholder="مثال: 5 أو -10" style="width:130px">
    <span class="muted">% (موجب للرفع، سالب للخصم)</span>
    <button type="submit" class="btn-red" onclick="return confirm('هل أنت متأكد من تعديل أسعار هذا القسم جماعياً؟')">تطبيق النسبة</button>
  </form>
  <p class="muted">يتم حفظ نسخة تراجع تلقائية (ImportBatch) قبل التعديل بحيث يمكنك التراجع من صفحة استيراد/تصدير.</p>
</details>
<table><tr><th>المنتج</th><th>السعر ($) / الكمية</th><th>الحالة / إجراءات</th></tr>{rows or '<tr><td colspan="3">لا توجد منتجات مطابقة</td></tr>'}</table>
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
    warranty_months: int = Form(0),
    description: str = Form(""),
    image_url: str = Form(""),
    username: str = Depends(require_admin),
):
    img = image_url.strip()
    if img and not img.startswith(("https://", "http://")):
        return _redirect("/admin/products", error="رابط الصورة يجب أن يبدأ بـ https:// أو http://")
    with SessionLocal() as db:
        res = store_tools.create_product_admin(
            db, sku=sku, name=name, brand=brand, category=category,
            price_usd=price_usd, stock_qty=stock_qty,
            warranty_months=warranty_months, description=description, image_url=img,
        )
    if not res.get("ok"):
        return _redirect("/admin/products", error=res.get("error", "حدث خطأ"))
    return _redirect("/admin/products", ok=f"تم إضافة المنتج {sku.strip().upper()}")


@router.post("/products/bulk-price", include_in_schema=False)
async def admin_bulk_price(
    category: str = Form(""),
    percent: float = Form(...),
    username: str = Depends(require_admin),
):
    if percent == 0 or percent < -80 or percent > 200:
        return _redirect("/admin/products", error="النسبة يجب أن تكون بين -80% و +200% وغير صفرية.")
    factor = 1.0 + (percent / 100.0)
    with SessionLocal() as db:
        q = db.query(Product)
        if category:
            q = q.filter(Product.category == category)
        items = q.all()
        if not items:
            return _redirect("/admin/products", error="لا توجد منتجات في هذا القسم.")
        previous = {}
        for p in items:
            old_price = float(p.price_usd)
            new_price = max(0.01, round(old_price * factor, 2))
            if new_price != old_price:
                previous[p.sku] = {"price_usd": old_price}
                p.price_usd = new_price
        if not previous:
            return _redirect("/admin/products", ok="لم تتغير أي أسعار.")
        batch = ImportBatch(
            filename=f"bulk-price:{category or 'ALL'}:{percent:+g}%",
            added_count=0,
            updated_count=len(previous),
            snapshot_json={"created_skus": [], "previous": previous},
            reverted=False,
        )
        db.add(batch)
        db.commit()
        batch_id = batch.id
    label = category or "كل الأقسام"
    return _redirect(
        "/admin/products",
        ok=f"تم تعديل أسعار {len(previous)} منتج في ({label}) بنسبة {percent:+g}% (دفعة #{batch_id} — يمكن التراجع عنها من صفحة استيراد/تصدير).",
    )


@router.get("/products/{sku}/edit", response_class=HTMLResponse)
async def admin_edit_product_form(sku: str, request: Request, username: str = Depends(require_admin)):
    with SessionLocal() as db:
        p = db.query(Product).filter(Product.sku == sku.strip().upper()).first()
    if not p:
        return _redirect("/admin/products", error=f"المنتج {sku} غير موجود.")
    specs_str = json.dumps(p.specs_json, ensure_ascii=False, indent=2) if p.specs_json else "{}"
    sku_esc = html.escape(p.sku)
    body = f"""
<h1>✏️ تحرير كامل: {html.escape(p.name)}</h1>
{_alerts_html(request)}
<p class="muted">SKU: <b>{sku_esc}</b> — <a href="/admin/products">العودة للمنتجات</a></p>
<form method="post" action="/admin/products/{sku_esc}/edit" class="panel" style="display:grid;gap:12px;max-width:720px">
  <label>الاسم:<br><input type="text" name="name" required value="{html.escape(p.name)}" style="width:100%;box-sizing:border-box"></label>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
    <label>الماركة:<br><input type="text" name="brand" required value="{html.escape(p.brand)}" style="width:100%;box-sizing:border-box"></label>
    <label>القسم:<br><input type="text" name="category" required value="{html.escape(p.category)}" style="width:100%;box-sizing:border-box"></label>
  </div>
  <div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:12px">
    <label>الفئة الفرعية:<br><input type="text" name="subcategory" value="{html.escape(p.subcategory or '')}" style="width:100%;box-sizing:border-box"></label>
    <label>السعر ($):<br><input type="number" step="0.01" min="0" name="price_usd" required value="{p.price_usd}" style="width:100%;box-sizing:border-box"></label>
    <label>الكمية:<br><input type="number" step="1" min="0" name="stock_qty" required value="{p.stock_qty}" style="width:100%;box-sizing:border-box"></label>
  </div>
  <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px">
    <label>مدة الضمان (شهر):<br><input type="number" step="1" min="0" name="warranty_months" required value="{p.warranty_months}" style="width:100%;box-sizing:border-box"></label>
    <label>الحالة:<br><select name="is_active" style="width:100%;box-sizing:border-box">
      <option value="1"{' selected' if p.is_active else ''}>نشط (ظاهر للعملاء)</option>
      <option value="0"{' selected' if not p.is_active else ''}>معطّل (مخفي)</option>
    </select></label>
  </div>
  <label>رابط صورة المنتج (اختياري):<br><input type="text" name="image_url" dir="ltr" value="{html.escape(p.image_url or '')}" placeholder="https://example.com/product.jpg" style="width:100%;box-sizing:border-box"></label>
  {f'<div><img src="{html.escape(p.image_url)}" alt="" style="max-height:140px;border-radius:10px;border:1px solid #e2e8f0"></div>' if p.image_url else ''}
  <label>الوصف:<br><textarea name="description">{html.escape(p.description or '')}</textarea></label>
  <label>المواصفات (JSON):<br><textarea name="specs_json" dir="ltr" style="font-family:monospace">{html.escape(specs_str)}</textarea></label>
  <div class="row-actions">
    <button type="submit">💾 حفظ جميع التغييرات</button>
    <a class="btn btn-gray" href="/admin/products">إلغاء</a>
  </div>
</form>
"""
    return HTMLResponse(_page(f"تحرير {p.sku}", body))


@router.post("/products/{sku}/edit", include_in_schema=False)
async def admin_edit_product_save(
    sku: str,
    name: str = Form(...),
    brand: str = Form(...),
    category: str = Form(...),
    subcategory: str = Form(""),
    price_usd: float = Form(...),
    stock_qty: int = Form(...),
    warranty_months: int = Form(0),
    is_active: int = Form(1),
    description: str = Form(""),
    image_url: str = Form(""),
    specs_json: str = Form("{}"),
    username: str = Depends(require_admin),
):
    sku_norm = sku.strip().upper()
    img = image_url.strip()
    if img and not img.startswith(("https://", "http://")):
        return _redirect(f"/admin/products/{sku_norm}/edit", error="رابط الصورة يجب أن يبدأ بـ https:// أو http://")
    try:
        specs = json.loads(specs_json.strip() or "{}")
        if not isinstance(specs, dict):
            raise ValueError("يجب أن يكون كائن JSON {}")
    except Exception as exc:
        return _redirect(f"/admin/products/{sku_norm}/edit", error=f"خطأ في صيغة المواصفات JSON: {exc}")

    if price_usd < 0 or stock_qty < 0 or warranty_months < 0:
        return _redirect(f"/admin/products/{sku_norm}/edit", error="القيم الرقمية لا يمكن أن تكون سالبة.")

    with SessionLocal() as db:
        p = db.query(Product).filter(Product.sku == sku_norm).first()
        if not p:
            return _redirect("/admin/products", error=f"المنتج {sku_norm} غير موجود.")
        p.name = name.strip()
        p.brand = brand.strip()
        p.category = category.strip()
        p.subcategory = subcategory.strip()
        p.price_usd = round(float(price_usd), 2)
        p.stock_qty = int(stock_qty)
        p.warranty_months = int(warranty_months)
        p.is_active = bool(is_active)
        p.description = description.strip()
        p.image_url = img
        p.specs_json = specs
        db.commit()
    return _redirect("/admin/products", ok=f"تم حفظ التعديلات الكاملة للمنتج {sku_norm}")


@router.post("/products/{sku}/toggle", include_in_schema=False)
async def admin_toggle_product(
    sku: str,
    active: int = Form(...),
    username: str = Depends(require_admin),
):
    with SessionLocal() as db:
        res = store_tools.update_product_price_stock(db, sku, is_active=bool(active))
    if not res.get("ok"):
        return _redirect("/admin/products", error=res.get("error", "حدث خطأ"))
    msg = "تم تفعيل المنتج " if active else "تم تعطيل المنتج "
    return _redirect("/admin/products", ok=msg + sku)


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
        return _redirect("/admin/products", error=res.get("error", "حدث خطأ"))
    return _redirect("/admin/products", ok="تم تحديث المنتج " + sku)


@router.get("/data", response_class=HTMLResponse)
async def admin_data_hub(request: Request, username: str = Depends(require_admin)):
    with SessionLocal() as db:
        batches = db.query(ImportBatch).order_by(ImportBatch.id.desc()).limit(25).all()
    batch_rows = ""
    for b in batches:
        btn = (
            f'<form method="post" action="/admin/import/{b.id}/undo" onsubmit="return confirm(\'هل أنت متأكد من التراجع عن هذه الدفعة؟\')">'
            f'<button type="submit" class="btn-red" style="padding:4px 10px;font-size:12px">↩️ تراجع</button></form>'
            if not b.reverted
            else '<span class="muted">تم التراجع</span>'
        )
        batch_rows += (
            f"<tr><td>#{b.id}</td><td>{html.escape(b.filename or '-')}</td>"
            f"<td>+{b.added_count} / ~{b.updated_count}</td>"
            f"<td><span class=\"badge\">{'↩️ متراجَع عنه' if b.reverted else '✅ مطبّق'}</span></td>"
            f"<td class=\"muted\">{html.escape(b.created_at.isoformat()[:16].replace('T', ' ') if b.created_at else '')}</td>"
            f"<td>{btn}</td></tr>"
        )
    body = f"""
<h1>📥 استيراد / تصدير / نسخ احتياطي</h1>
{_alerts_html(request)}
<div class="panel">
  <h2 style="margin-top:0">📤 التصدير والنسخ الاحتياطي (Excel)</h2>
  <div class="row-actions">
    <a class="btn btn-green" href="/admin/export/products">📦 كل المنتجات</a>
    <a class="btn" href="/admin/export/low-stock">⚠️ النافد والمنخفض (≤3)</a>
    <a class="btn btn-gray" href="/admin/export/template">📄 القالب الفارغ (Template)</a>
    <a class="btn" href="/admin/export/orders">📋 الطلبات للمحاسبة</a>
    <a class="btn btn-green" href="/admin/export/backup">💾 نسخة احتياطية شاملة (7 أوراق)</a>
  </div>
  <p class="muted">النسخة الشاملة تحتوي على أوراق: products, orders, order_items, customers, missed_demand, feedback, policies.</p>
</div>

<div class="panel">
  <h2 style="margin-top:0">📥 استيراد أو تحديث المنتجات من Excel / CSV</h2>
  <p class="muted">يدعم <b>التحديث الجزئي</b> للمنتجات الموجودة (يكفي عمود <code>sku</code> مع الأعمدة المراد تعديلها فقط، مثل <code>price_usd</code> أو <code>stock_qty</code>).</p>
  <form method="post" action="/admin/import" enctype="multipart/form-data" class="row-actions">
    <input type="file" name="file" accept=".xlsx,.csv" required>
    <button type="submit">رفع وتطبيق التحديث</button>
  </form>
</div>

<h2>🕓 سجل الاستيراد والتعديلات الجماعية (Undo)</h2>
<table><tr><th>#</th><th>المصدر / الملف</th><th>جديد / محدّث</th><th>الحالة</th><th>التاريخ</th><th>تراجع</th></tr>
{batch_rows or '<tr><td colspan="6">لا توجد دفعات استيراد مسجّلة بعد</td></tr>'}</table>
"""
    return HTMLResponse(_page("استيراد وتصدير", body))


@router.get("/export/{kind}")
async def admin_export(kind: str, username: str = Depends(require_admin)):
    with SessionLocal() as db:
        if kind == "products":
            items = db.query(Product).order_by(Product.category.asc(), Product.sku.asc()).all()
            return _xlsx_response(_build_inventory_export(items), "products_export.xlsx")
        if kind == "low-stock":
            items = (
                db.query(Product)
                .filter(Product.is_active.is_(True), Product.stock_qty <= 3)
                .order_by(Product.stock_qty.asc(), Product.sku.asc())
                .all()
            )
            return _xlsx_response(_build_inventory_export(items), "products_low_stock.xlsx")
        if kind == "template":
            return _xlsx_response(_build_inventory_template(), "products_template.xlsx")
        if kind == "orders":
            return _xlsx_response(_build_orders_workbook(db), "orders_export.xlsx")
        if kind == "backup":
            return _xlsx_response(_build_full_backup_workbook(db), "store_full_backup.xlsx")
    raise HTTPException(status_code=404, detail="Unknown export type")


@router.post("/import", include_in_schema=False)
async def admin_import_upload(file: UploadFile = File(...), username: str = Depends(require_admin)):
    filename = file.filename or "upload.xlsx"
    content = await file.read(MAX_FILE_BYTES + 1)
    if len(content) > MAX_FILE_BYTES:
        return _redirect("/admin/data", error="حجم الملف أكبر من الحد المسموح (5 MB).")
    try:
        rows = parse_inventory_file(filename, content)
        details = preview_inventory_details(rows)
        if details["added"] == 0 and details["updated"] == 0:
            return _redirect("/admin/data", ok="جميع القيم مطابقة لقاعدة البيانات الحالية — لا توجد تغييرات.")
        res = import_products_with_batch(rows, filename=filename[:180])
    except InventoryImportError as exc:
        return _redirect("/admin/data", error=str(exc))
    except Exception:
        logger.exception("Admin web import failed.")
        return _redirect("/admin/data", error="فشل الاستيراد ولم يتم حفظ أي تغيير.")

    msg = f"تم الاستيراد بنجاح (دفعة #{res['batch_id']}): جديد {res['added']} | محدّث {res['updated']} | بدون تغيير {details['unchanged']}."
    if details["warnings"]:
        warn = "تحذيرات سعر:\n" + "\n".join(details["warnings"])
        return RedirectResponse(url=f"/admin/data?ok={quote(msg)}&warn={quote(warn)}", status_code=303)
    return _redirect("/admin/data", ok=msg)


@router.post("/import/{batch_id}/undo", include_in_schema=False)
async def admin_import_undo(batch_id: int, username: str = Depends(require_admin)):
    res = undo_import_batch(batch_id)
    if not res.get("ok"):
        return _redirect("/admin/data", error=res.get("error", "تعذر التراجع."))
    msg = (
        f"تم التراجع عن الدفعة #{res['batch_id']}: "
        f"أُعيدت {res['restored']} منتجات لقيمتها السابقة، حُذفت {res['removed']}"
        + (f"، وأُخفيت {res['deactivated']} (مرتبطة بطلبات)." if res.get("deactivated") else ".")
    )
    return _redirect("/admin/data", ok=msg)


@router.get("/policies", response_class=HTMLResponse)
async def admin_policies(request: Request, username: str = Depends(require_admin)):
    with SessionLocal() as db:
        policies = db.query(Policy).order_by(Policy.topic.asc()).all()
    cards = ""
    for pol in policies:
        t_esc = html.escape(pol.topic)
        cards += f"""
<form method="post" action="/admin/policies/{t_esc}/update" class="panel">
  <div class="row-actions" style="margin-bottom:8px">
    <span class="badge">{t_esc}</span>
    <input type="text" name="title" required value="{html.escape(pol.title)}" style="min-width:260px;font-weight:600">
  </div>
  <textarea name="content" required>{html.escape(pol.content)}</textarea>
  <div style="margin-top:8px"><button type="submit">💾 حفظ السياسة</button></div>
</form>"""
    body = f"""
<h1>📜 سياسات المتجر والأسئلة الشائعة</h1>
{_alerts_html(request)}
<p class="muted">أي تعديل هنا ينعكس فوراً في أمر <code>/faq</code> في تيليجرام وفي إجابات المساعد الذكي Gemini.</p>
{cards or '<div class="panel">لا توجد سياسات مسجّلة.</div>'}
"""
    return HTMLResponse(_page("السياسات", body))


@router.post("/policies/{topic}/update", include_in_schema=False)
async def admin_update_policy(
    topic: str,
    title: str = Form(...),
    content: str = Form(...),
    username: str = Depends(require_admin),
):
    with SessionLocal() as db:
        pol = db.query(Policy).filter(Policy.topic == topic.strip()).first()
        if not pol:
            return _redirect("/admin/policies", error=f"السياسة {topic} غير موجودة.")
        pol.title = title.strip()
        pol.content = content.strip()
        db.commit()
    return _redirect("/admin/policies", ok=f"تم تحديث سياسة ({topic}) بنجاح.")


@router.get("/audit", response_class=HTMLResponse)
async def admin_audit(username: str = Depends(require_admin)):
    with SessionLocal() as db:
        products = db.query(Product).order_by(Product.category.asc(), Product.sku.asc()).all()
        sold_skus = {
            r[0] for r in db.query(OrderItem.sku).distinct().all()
        }
    no_desc = [p for p in products if p.is_active and not (p.description or "").strip()]
    bad_price = [p for p in products if p.is_active and float(p.price_usd) <= 0]
    unmapped_cat = [p for p in products if p.is_active and p.category not in TAB_MAPPED_CATEGORIES]
    name_counts: dict[str, list[Product]] = {}
    for p in products:
        key = " ".join((p.name or "").strip().casefold().split())
        name_counts.setdefault(key, []).append(p)
    dupes = [group for group in name_counts.values() if len(group) > 1]
    slow_stock = [p for p in products if p.is_active and p.stock_qty > 0 and p.sku not in sold_skus]

    def _sku_links(items: list[Product]) -> str:
        return "".join(
            f'<tr><td><a href="/admin/products/{html.escape(p.sku)}/edit">{html.escape(p.name)}</a></td>'
            f'<td>{html.escape(p.sku)}</td><td>{html.escape(p.category)}</td><td>${p.price_usd:g}</td><td>{p.stock_qty}</td></tr>'
            for p in items[:30]
        ) or '<tr><td colspan="5">✅ ممتاز — لا توجد مشاكل هنا</td></tr>'

    dupe_rows = "".join(
        f"<tr><td>{html.escape(g[0].name)}</td><td>{', '.join(html.escape(p.sku) for p in g)}</td></tr>"
        for g in dupes
    ) or '<tr><td colspan="2">✅ لا توجد أسماء مكرّرة</td></tr>'

    body = f"""
<h1>🔍 فحص جودة البيانات والمخزون الراكد</h1>
<div class="cards">
  <div class="card"><div class="num">{len(bad_price)}</div><div class="lbl">سعر ≤ $0</div></div>
  <div class="card"><div class="num">{len(unmapped_cat)}</div><div class="lbl">أقسام غير مرتبطة بتبويب</div></div>
  <div class="card"><div class="num">{len(no_desc)}</div><div class="lbl">بدون وصف</div></div>
  <div class="card"><div class="num">{len(dupes)}</div><div class="lbl">أسماء مكرّرة</div></div>
  <div class="card"><div class="num">{len(slow_stock)}</div><div class="lbl">مخزون بدون مبيعات</div></div>
</div>
<h2>🔴 منتجات بسعر $0 أو غير صالح ({len(bad_price)})</h2>
<table><tr><th>المنتج</th><th>SKU</th><th>القسم</th><th>السعر</th><th>الكمية</th></tr>{_sku_links(bad_price)}</table>
<h2>⚠️ أقسام غير مرتبطة بتبويبات البوت ({len(unmapped_cat)})</h2>
<table><tr><th>المنتج</th><th>SKU</th><th>القسم</th><th>السعر</th><th>الكمية</th></tr>{_sku_links(unmapped_cat)}</table>
<h2>📝 منتجات نشطة بدون وصف ({len(no_desc)})</h2>
<table><tr><th>المنتج</th><th>SKU</th><th>القسم</th><th>السعر</th><th>الكمية</th></tr>{_sku_links(no_desc)}</table>
<h2>🔁 أسماء مكرّرة بأكواد SKU مختلفة ({len(dupes)})</h2>
<table><tr><th>الاسم</th><th>الأكواد</th></tr>{dupe_rows}</table>
<h2>🐢 منتجات متوفرة لم تُسجَّل لها مبيعات ({len(slow_stock)})</h2>
<p class="muted">مرشّحة لعروض اليوم أو باقات ترويجية لتسريع دوران رأس المال (أول 30 منتجاً).</p>
<table><tr><th>المنتج</th><th>SKU</th><th>القسم</th><th>السعر</th><th>الكمية</th></tr>{_sku_links(slow_stock)}</table>
"""
    return HTMLResponse(_page("فحص الجودة", body))


@router.get("/feedback", response_class=HTMLResponse)
async def admin_feedback(username: str = Depends(require_admin)):
    with SessionLocal() as db:
        rows = db.query(OrderFeedback).order_by(OrderFeedback.id.desc()).limit(100).all()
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
        top = (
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
    reason_ar = {"out_of_stock": "نافد من المخزون", "not_found": "غير موجود بالكتالوج"}
    top_rows = "".join(
        f"<tr><td><b>{html.escape(r.q)}</b></td><td>{r.cnt}×</td>"
        f"<td><span class=\"badge\">{html.escape(reason_ar.get(r.reason or '', r.reason or ''))}</span></td></tr>"
        for r in top
    )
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
<h2>🏆 أكثر 10 طلبات ضائعة تكراراً</h2>
<table><tr><th>ما طلبه العميل</th><th>عدد الطلبات</th><th>السبب</th></tr>
{top_rows or '<tr><td colspan="3">لا توجد طلبات ضائعة مسجلة بعد</td></tr>'}</table>
<h2>📜 السجل الكامل</h2>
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
            f'<button type="submit" class="btn-green">تمت المعالجة</button></form>'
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
    body = f"""
<h1>🚨 التصعيدات والتحويل البشري ({len(items)})</h1>
{_alerts_html(request)}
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
        return _redirect("/admin/escalations", error=res.get("error", "حدث خطأ"))
    return _redirect("/admin/escalations", ok=f"تم إغلاق التصعيد #{escalation_id} وإعادة تفعيل البوت للعميل")
