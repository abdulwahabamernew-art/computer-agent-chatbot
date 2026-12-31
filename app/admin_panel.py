"""Web admin panel (/admin) — same FastAPI app, HTTP Basic auth.

Enabled only when ADMIN_PANEL_PASSWORD is set. If empty, every /admin route
returns 503 so the panel can never be exposed by accident.

Pages:
  GET  /admin                 -> dashboard (stats + latest orders + low stock)
  GET  /admin/orders?status=  -> orders list with status filter
  POST /admin/orders/{code}/status  -> change status + notify customer on Telegram
  GET  /admin/products        -> product list
  POST /admin/products/{sku}/update -> update price / stock
  GET  /admin/feedback        -> customer ratings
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
async def admin_products(request: Request, username: str = Depends(require_admin)):
    with SessionLocal() as db:
        products = store_tools.list_all_products(db)
    rows = ""
    for p in products:
        rows += f"""<tr>
<td>{html.escape(p['name'])}<br><span class="muted">{html.escape(p['sku'])} — {html.escape(p['category'])}</span></td>
<td><form method="post" action="/admin/products/{html.escape(p['sku'])}/update" style="display:flex;gap:6px;align-items:center">
<input type="number" step="0.01" min="0" name="price_usd" value="{p['price_usd']}" style="width:90px" title="السعر بالدولار">
<input type="number" step="1" min="0" name="stock_qty" value="{p['stock_qty']}" style="width:80px" title="الكمية بالمخزون">
<button type="submit">حفظ</button></form></td>
<td>{'✅ متوفر' if p['stock_qty'] > 0 else '❌ نافد'}</td></tr>"""
    err = request.query_params.get("error", "")
    ok_msg = request.query_params.get("ok", "")
    body = f"""
<h1>🧩 المنتجات ({len(products)})</h1>
{'<div class="err">' + html.escape(err) + "</div>" if err else ""}
{'<div class="ok">' + html.escape(ok_msg) + "</div>" if ok_msg else ""}
<table><tr><th>المنتج</th><th>السعر ($) / الكمية</th><th>الحالة</th></tr>{rows}</table>
"""
    return HTMLResponse(_page("المنتجات", body))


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
