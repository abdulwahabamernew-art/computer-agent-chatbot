"""Customer-facing web storefront (/store) with Telegram magic-link login.

Completely separate from /admin:
  - Guests can browse active products, search, filter, view details, bundles, offers, and policies.
  - Logged-in customers (via signed link from Telegram /web) share the exact same
    cart, orders, tracking timeline, and CSAT feedback with the Telegram bot.
  - Customers can NEVER view inactive products, other customers' data, or any /admin route.
"""

import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from urllib.parse import quote

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from app.config import settings
from app.db.database import SessionLocal
from app.db.models import Customer, Policy, Product
from app.services import store_tools

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/store", tags=["storefront"])

SESSION_COOKIE = "store_session"
MAGIC_TTL_SECONDS = 3600       # 1 hour for login links sent in Telegram
SESSION_TTL_SECONDS = 604800   # 7 days for logged-in browser session

_CAT_LABELS = {
    "Laptops": "لابتوبات",
    "Components": "قطع تجميع",
    "Monitors": "شاشات",
    "Networking": "شبكات",
    "Cameras": "كاميرات مراقبة",
    "Cable": "كابلات وسويتشات",
    "Accessories": "إكسسوارات",
}

_FALLBACK_EPHEMERAL_SECRET = secrets.token_urlsafe(32)


def _signing_key() -> bytes:
    """Derive a stable HMAC key from configured server secrets."""
    raw = (settings.webhook_secret or settings.telegram_bot_token or _FALLBACK_EPHEMERAL_SECRET).strip()
    return hashlib.sha256(f"storefront-v1:{raw}".encode("utf-8")).digest()


def create_signed_token(telegram_user_id: str, ttl_seconds: int = MAGIC_TTL_SECONDS) -> str:
    exp = int(time.time()) + ttl_seconds
    payload = f"{telegram_user_id}:{exp}"
    sig = hmac.new(_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_signed_token(token: str) -> str | None:
    """Return telegram_user_id if token is validly signed and unexpired, else None."""
    if not token:
        return None
    parts = token.split(":")
    if len(parts) != 3:
        return None
    tg_id, exp_str, sig = parts
    if not tg_id or not exp_str.isdigit():
        return None
    if int(exp_str) < int(time.time()):
        return None
    payload = f"{tg_id}:{exp_str}"
    expected = hmac.new(_signing_key(), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    return tg_id


def get_public_base_url() -> str:
    base = (os.getenv("WEBHOOK_URL", "") or settings.public_webhook_url or "").strip().rstrip("/")
    return base or "https://computer-agent-chatbot.onrender.com"


def _fmt_price_html(price_usd: float) -> str:
    base = f"${float(price_usd):,.2f}"
    rate = float(settings.usd_to_yer_rate or 0)
    if rate > 0:
        yer = round(float(price_usd) * rate)
        return f'{base} <span class="muted">(≈ {yer:,} ر.ي)</span>'
    return base


def _get_current_customer(request: Request, db) -> Customer | None:
    token = request.cookies.get(SESSION_COOKIE, "")
    tg_id = verify_signed_token(token)
    if not tg_id:
        return None
    return db.query(Customer).filter(Customer.telegram_user_id == tg_id).first()


def _redirect(path: str, ok: str = "", error: str = "") -> RedirectResponse:
    if error:
        sep = "&" if "?" in path else "?"
        return RedirectResponse(url=f"{path}{sep}error={quote(error)}", status_code=303)
    if ok:
        sep = "&" if "?" in path else "?"
        return RedirectResponse(url=f"{path}{sep}ok={quote(ok)}", status_code=303)
    return RedirectResponse(url=path, status_code=303)


def _alerts_html(request: Request) -> str:
    err = request.query_params.get("error", "")
    ok_msg = request.query_params.get("ok", "")
    out = ""
    if err:
        out += f'<div class="alert err">{html.escape(err)}</div>'
    if ok_msg:
        out += f'<div class="alert ok">{html.escape(ok_msg)}</div>'
    return out


_WHATSAPP_NUMBER = "967777729304"


def _whatsapp_order_url(name: str, sku: str, price_usd: float) -> str:
    msg = f"مرحباً {settings.store_name}، أرغب بالطلب أو الاستفسار عن:\n• {name}\n• الكود: {sku}\n• السعر: ${float(price_usd):,.2f}"
    return f"https://wa.me/{_WHATSAPP_NUMBER}?text={quote(msg)}"


_CAT_ICONS = {
    "Laptops": "💻",
    "Components": "🧩",
    "Monitors": "🖥",
    "Networking": "🌐",
    "Cameras": "📹",
    "Cable": "🔌",
    "Accessories": "🎧",
}


_CAT_DEFAULT_IMAGES = {
    "Laptops": "/static/images/laptops.svg",
    "Components": "/static/images/components.svg",
    "Monitors": "/static/images/monitors.svg",
    "Networking": "/static/images/networking.svg",
    "Cameras": "/static/images/cameras.svg",
    "Cable": "/static/images/cable.svg",
    "Accessories": "/static/images/accessories.svg",
}


def _safe_image_url(url: str | None) -> str:
    val = (url or "").strip()
    if val.startswith(("https://", "http://", "/static/")):
        return val
    return ""


def _is_camera_fields(category: str, subcategory: str = "", sku: str = "") -> bool:
    return (
        (category or "").strip() == "Cameras"
        or (subcategory or "").strip().lower() == "cameras"
        or (sku or "").strip().upper().startswith("CAM-")
    )


def _resolve_product_image(
    category: str,
    image_url: str | None,
    subcategory: str = "",
    sku: str = "",
) -> str:
    safe = _safe_image_url(image_url)
    if safe:
        return safe
    if _is_camera_fields(category, subcategory, sku):
        return _CAT_DEFAULT_IMAGES["Cameras"]
    return _CAT_DEFAULT_IMAGES.get(category, "")


def _product_media_html(
    name: str,
    category: str,
    image_url: str | None,
    large: bool = False,
    subcategory: str = "",
    sku: str = "",
) -> str:
    eff_cat = "Cameras" if _is_camera_fields(category, subcategory, sku) else category
    icon = _CAT_ICONS.get(eff_cat, "📦")
    resolved = _resolve_product_image(category, image_url, subcategory=subcategory, sku=sku)
    cls = "item-hero-media" if large else "prod-media"
    if resolved:
        return (
            f'<div class="{cls}">'
            f'<img src="{html.escape(resolved)}" alt="{html.escape(name)}" loading="lazy" '
            f'onerror="this.style.display=\'none\';this.nextElementSibling.style.display=\'flex\';">'
            f'<div class="media-fallback" style="display:none">{icon}</div>'
            f'</div>'
        )
    return f'<div class="{cls}"><div class="media-fallback">{icon}</div></div>'


def _layout(
    title: str,
    body: str,
    customer: Customer | None,
    cart_count: int = 0,
    description: str = "",
    og_image: str = "",
) -> str:
    og_desc = description or f"تصفّح لابتوبات، شبكات، كاميرات مراقبة، وقطع كمبيوتر في {settings.store_name}. خدمة العملاء: 777729304 | 771499499"
    og_title = f"{title} — {settings.store_name}"
    safe_og_img = _safe_image_url(og_image) or f"{get_public_base_url()}/static/images/logo.jpg"
    og_img_meta = f'<meta property="og:image" content="{html.escape(safe_og_img)}">'
    user_html = (
        f'<span class="user-pill">👤 {html.escape(customer.full_name or "عميل")}</span> '
        f'<a class="nav-link" href="/store/logout">خروج</a>'
        if customer
        else '<span class="guest-pill">للدخول أرسل <code>/web</code> للبوت</span>'
    )
    cart_badge = f" ({cart_count})" if cart_count > 0 else ""
    return f"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(og_title)}</title>
<link rel="icon" type="image/jpeg" href="/static/images/logo.jpg">
<link rel="apple-touch-icon" href="/static/images/logo.jpg">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:wght@400;500;600;700&display=swap" rel="stylesheet">
<meta name="description" content="{html.escape(og_desc)}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{html.escape(settings.store_name)}">
<meta property="og:title" content="{html.escape(og_title)}">
<meta property="og:description" content="{html.escape(og_desc)}">
{og_img_meta}
<meta name="twitter:card" content="{'summary_large_image' if safe_og_img else 'summary'}">
<meta name="twitter:title" content="{html.escape(og_title)}">
<meta name="twitter:description" content="{html.escape(og_desc)}">
<script>
  (function(){{
    try {{
      var t = localStorage.getItem('store_theme') || 'crimson';
      document.documentElement.setAttribute('data-theme', t);
    }} catch(e) {{
      document.documentElement.setAttribute('data-theme', 'crimson');
    }}
  }})();
</script>
<style>
  :root, [data-theme="crimson"] {{
    --brand:#c81e1e; --brand-dark:#a01818; --wa:#22c55e;
    --link:#d1d5db; --link-hover:#ffffff;
    --bg:#0e0f12; --card:#171a20; --surface:#20242d; --header:#0a0b0e;
    --ink:#f8fafc; --muted:#a1aab8; --line:#262b35; --input-bg:#13161c;
    --badge-bg:#241719; --badge-ink:#fca5a5;
    --ok-dot:#22c55e; --low-dot:#f59e0b; --out-dot:#ef4444;
    --ok-bg:#10251a; --ok-ink:#86efac;
    --low-bg:#2b210e; --low-ink:#fde68a;
    --out-bg:#2b1517; --out-ink:#fca5a5;
    --th-bg:#1e222b; --media-bg:#1e222b;
    --nav-ink:#cbd5e1;
    --radius:12px;
    --shadow:0 2px 10px rgba(0,0,0,.28);
  }}
  [data-theme="light"] {{
    --brand:#c81e1e; --brand-dark:#a01818; --wa:#15803d;
    --link:#374151; --link-hover:#c81e1e;
    --bg:#f7f8fa; --card:#ffffff; --surface:#f1f3f5; --header:#ffffff;
    --ink:#0f172a; --muted:#4b5563; --line:#e5e7eb; --input-bg:#ffffff;
    --badge-bg:#fef2f2; --badge-ink:#b91c1c;
    --ok-dot:#16a34a; --low-dot:#d97706; --out-dot:#dc2626;
    --ok-bg:#ecfdf5; --ok-ink:#065f46;
    --low-bg:#fffbeb; --low-ink:#92400e;
    --out-bg:#fef2f2; --out-ink:#991b1b;
    --th-bg:#f3f4f6; --media-bg:#f3f4f6;
    --nav-ink:#374151;
    --radius:12px;
    --shadow:0 1px 4px rgba(15,23,42,.05);
  }}
  [data-theme="dark"] {{
    --brand:#2563eb; --brand-dark:#1d4ed8; --wa:#22c55e;
    --link:#cbd5e1; --link-hover:#ffffff;
    --bg:#0b1120; --card:#131c31; --surface:#1b2640; --header:#080d1a;
    --ink:#f8fafc; --muted:#94a3b8; --line:#24304a; --input-bg:#0f172a;
    --badge-bg:#172554; --badge-ink:#bfdbfe;
    --ok-dot:#22c55e; --low-dot:#f59e0b; --out-dot:#ef4444;
    --ok-bg:#0d2b20; --ok-ink:#86efac;
    --low-bg:#2e240c; --low-ink:#fde68a;
    --out-bg:#31141a; --out-ink:#fca5a5;
    --th-bg:#1b2640; --media-bg:#1a243d;
    --nav-ink:#cbd5e1;
    --radius:12px;
    --shadow:0 2px 10px rgba(0,0,0,.3);
  }}
  * {{ box-sizing:border-box; }}
  [hidden] {{ display:none !important; }}
  html, body {{ width:100%; max-width:100%; overflow-x:clip; }}
  img {{ max-width:100%; }}
  body {{ font-family:"IBM Plex Sans Arabic", system-ui, "Segoe UI", Tahoma, sans-serif; background:var(--bg); color:var(--ink); margin:0; line-height:1.55; -webkit-font-smoothing:antialiased; }}
  header {{ background:var(--header); border-bottom:1px solid var(--line); position:sticky; top:0; z-index:20; width:100%; }}
  .topbar {{ max-width:1200px; width:100%; margin:0 auto; padding:12px 20px; display:flex; align-items:center; justify-content:space-between; gap:12px; }}
  .logo {{ display:flex; align-items:center; gap:10px; font-size:17px; font-weight:700; color:var(--ink); text-decoration:none; line-height:1.2; min-width:0; }}
  .logo > span {{ min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .logo img {{ width:40px; height:40px; flex-shrink:0; border-radius:9px; object-fit:cover; background:#000; border:1px solid var(--line); }}
  .logo small {{ display:block; font-size:11px; font-weight:400; color:var(--muted); overflow:hidden; text-overflow:ellipsis; }}
  nav {{ display:flex; align-items:center; gap:12px; flex-shrink:0; }}
  .desktop-nav {{ display:flex; gap:18px; align-items:center; }}
  .nav-link {{ color:var(--link); text-decoration:none; font-weight:500; font-size:14px; white-space:nowrap; transition:color .14s; }}
  .nav-link:hover {{ color:var(--link-hover); }}
  .nav-cart {{ display:inline-flex; align-items:center; gap:6px; padding:6px 12px; border:1px solid var(--line); border-radius:9px; color:var(--ink); text-decoration:none; font-size:13px; font-weight:600; background:var(--card); }}
  .nav-cart:hover {{ border-color:var(--brand); }}
  .cart-count {{ background:var(--brand); color:#fff; border-radius:999px; padding:0 7px; font-size:11.5px; font-weight:700; min-width:20px; text-align:center; }}
  .theme-switch {{ display:flex; align-items:center; gap:4px; background:var(--surface); border:1px solid var(--line); border-radius:999px; padding:4px; }}
  .theme-btn {{ width:20px; height:20px; border-radius:999px; border:2px solid transparent; padding:0; cursor:pointer; background:transparent; transition:transform .12s, border-color .12s; }}
  .theme-btn[data-set-theme="crimson"] {{ background:#c81e1e; }}
  .theme-btn[data-set-theme="light"] {{ background:#f8fafc; box-shadow:inset 0 0 0 1px #cbd5e1; }}
  .theme-btn[data-set-theme="dark"] {{ background:#2563eb; }}
  .theme-btn.active {{ border-color:var(--ink); transform:scale(1.1); }}
  .user-pill {{ background:var(--surface); color:var(--ink); padding:4px 10px; border-radius:999px; font-size:12px; font-weight:500; border:1px solid var(--line); }}
  .guest-pill {{ display:none; }}
  .wrap {{ max-width:1200px; width:100%; margin:0 auto; padding:24px 20px 44px; }}
  h1 {{ font-size:24px; font-weight:700; margin:0 0 8px; letter-spacing:-.01em; overflow-wrap:anywhere; }}
  h2 {{ font-size:18px; font-weight:700; margin:0; overflow-wrap:anywhere; }}
  .hero {{ background:var(--card); border:1px solid var(--line); border-radius:16px; padding:22px 24px; margin-bottom:18px; box-shadow:var(--shadow); max-width:100%; }}
  .hero-sub {{ color:var(--muted); font-size:14px; margin:0 0 14px; }}
  .hero-form {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
  .hero-form input[type=search] {{ flex:1 1 200px; min-width:0; max-width:100%; padding:11px 14px; font-size:14px; }}
  .panel {{ background:var(--card); border:1px solid var(--line); border-radius:var(--radius); padding:18px 20px; margin-bottom:16px; box-shadow:var(--shadow); max-width:100%; overflow-wrap:anywhere; }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(248px, 1fr)); gap:16px; width:100%; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:var(--radius); padding:14px; display:flex; flex-direction:column; justify-content:space-between; gap:12px; transition:border-color .15s, transform .15s; box-shadow:var(--shadow); min-width:0; overflow-wrap:anywhere; }}
  .card:hover {{ border-color:#3b4252; transform:translateY(-2px); }}
  [data-theme="light"] .card:hover {{ border-color:#cbd5e1; }}
  .prod-media {{ height:158px; border-radius:10px; overflow:hidden; background:var(--media-bg); display:flex; align-items:center; justify-content:center; margin-bottom:12px; }}
  .prod-media img {{ width:100%; height:100%; object-fit:contain; padding:10px; }}
  .item-hero-media {{ height:270px; max-width:390px; border-radius:14px; overflow:hidden; background:var(--media-bg); display:flex; align-items:center; justify-content:center; border:1px solid var(--line); margin-bottom:16px; }}
  .item-hero-media img {{ width:100%; height:100%; object-fit:contain; padding:12px; }}
  .media-fallback {{ width:100%; height:100%; display:flex; align-items:center; justify-content:center; font-size:44px; background:var(--media-bg); }}
  .item-hero-media .media-fallback {{ font-size:80px; }}
  .card-meta {{ display:flex; justify-content:space-between; align-items:center; gap:6px; font-size:12px; color:var(--muted); margin-bottom:5px; }}
  .status-dot {{ display:inline-flex; align-items:center; gap:5px; font-size:12px; font-weight:500; white-space:nowrap; }}
  .status-dot i {{ width:7px; height:7px; border-radius:999px; display:inline-block; }}
  .dot-ok i {{ background:var(--ok-dot); }} .dot-ok {{ color:var(--ok-ink); }}
  .dot-low i {{ background:var(--low-dot); }} .dot-low {{ color:var(--low-ink); }}
  .dot-out i {{ background:var(--out-dot); }} .dot-out {{ color:var(--out-ink); }}
  .card h3 {{ font-size:14.5px; font-weight:600; margin:0; line-height:1.45; display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; min-height:2.9em; }}
  .card h3 a {{ color:var(--ink); text-decoration:none; }}
  .card h3 a:hover {{ color:var(--brand); }}
  .price {{ font-size:18px; font-weight:700; color:var(--ink); letter-spacing:-.01em; }}
  .muted {{ color:var(--muted); font-size:12.5px; }}
  .badge {{ display:inline-block; background:var(--badge-bg); color:var(--badge-ink); padding:2px 9px; border-radius:999px; font-size:11.5px; font-weight:600; }}
  .badge-ok {{ background:var(--ok-bg); color:var(--ok-ink); }}
  .badge-low {{ background:var(--low-bg); color:var(--low-ink); }}
  .badge-out {{ background:var(--out-bg); color:var(--out-ink); }}
  .pills {{ display:flex; flex-wrap:wrap; gap:8px; margin:14px 0 20px; }}
  .cat-grid {{ display:grid; grid-template-columns:repeat(auto-fit, minmax(112px, 1fr)); gap:8px; margin:4px 0 18px; width:100%; }}
  .cat-btn {{ display:flex; align-items:center; justify-content:center; text-align:center; padding:10px 10px; border-radius:11px; border:1px solid var(--line); background:var(--card); color:var(--ink); text-decoration:none; font-size:13.5px; font-weight:600; transition:border-color .14s, background .14s; box-shadow:var(--shadow); }}
  .cat-btn:hover {{ border-color:var(--brand); }}
  .cat-btn.active {{ background:var(--brand); border-color:var(--brand); color:#fff; }}
  .filter-bar {{ display:flex; flex-wrap:wrap; align-items:center; gap:10px; background:var(--card); border:1px solid var(--line); border-radius:12px; padding:10px 12px; margin:0 0 16px; box-shadow:var(--shadow); }}
  .filter-bar label {{ display:flex; align-items:center; gap:6px; font-size:13px; color:var(--muted); font-weight:600; flex:1 1 200px; min-width:0; }}
  .filter-bar select {{ flex:1; min-width:0; width:100%; padding:9px 12px; font-size:13.5px; font-weight:600; }}
  .filter-bar .btn {{ padding:9px 14px; font-size:13px; white-space:nowrap; }}
  .pill {{ padding:7px 14px; border-radius:999px; border:1px solid var(--line); background:var(--card); color:var(--link); text-decoration:none; font-size:13px; font-weight:500; transition:border-color .12s, color .12s; }}
  .pill:hover {{ border-color:var(--ink); color:var(--ink); }}
  .pill.active {{ background:var(--brand); color:#fff; border-color:var(--brand); font-weight:600; }}
  button, .btn {{ display:inline-flex; align-items:center; justify-content:center; gap:6px; background:var(--brand); color:#fff; border:0; border-radius:9px; padding:9px 15px; font-family:inherit; font-size:13.5px; font-weight:600; cursor:pointer; text-decoration:none; text-align:center; transition:background .12s, border-color .12s; }}
  button:hover, .btn:hover {{ background:var(--brand-dark); }}
  button:disabled {{ background:var(--surface); color:var(--muted); cursor:not-allowed; }}
  .btn-outline {{ background:transparent; color:var(--ink); border:1px solid var(--line); }}
  .btn-outline:hover {{ background:var(--surface); border-color:var(--ink); }}
  .btn-wa {{ background:transparent; color:var(--wa); border:1px solid var(--line); }}
  .btn-wa:hover {{ background:var(--ok-bg); border-color:var(--wa); }}
  .btn-gray {{ background:var(--surface); color:var(--ink); border:1px solid var(--line); }}
  .btn-gray:hover {{ border-color:var(--ink); }}
  .btn-green {{ background:#15803d; color:#fff; }}
  .btn-green:hover {{ background:#166534; }}
  .btn-red {{ background:#b91c1c; color:#fff; }}
  input[type=text], input[type=search], select, textarea {{ padding:8px 12px; border:1px solid var(--line); border-radius:9px; font-family:inherit; font-size:13.5px; background:var(--input-bg); color:var(--ink); outline:none; }}
  input:focus, select:focus, textarea:focus {{ border-color:var(--brand); }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border-radius:var(--radius); overflow:hidden; border:1px solid var(--line); margin-bottom:18px; }}
  th, td {{ padding:11px 13px; border-bottom:1px solid var(--line); text-align:right; font-size:14px; vertical-align:top; }}
  th {{ background:var(--th-bg); font-weight:600; }}
  .alert {{ padding:11px 15px; border-radius:10px; margin-bottom:16px; font-size:14px; border:1px solid transparent; }}
  .alert.ok {{ background:var(--ok-bg); color:var(--ok-ink); }}
  .alert.err {{ background:var(--out-bg); color:var(--out-ink); }}
  .row {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; }}
  .card-actions {{ display:grid; grid-template-columns:1.6fr 1fr; gap:8px; margin-top:10px; }}
  .card-actions form {{ margin:0; }}
  .card-actions button, .card-actions .btn {{ width:100%; padding:8px 8px; font-size:12.5px; }}
  .pager {{ display:flex; flex-wrap:wrap; justify-content:center; align-items:center; gap:8px; margin:24px 0 8px; }}
  .pager a, .pager span {{ padding:7px 14px; border-radius:9px; border:1px solid var(--line); background:var(--card); color:var(--ink); text-decoration:none; font-size:13px; font-weight:600; }}
  .pager a:hover {{ border-color:var(--brand); }}
  .pager span.cur {{ background:var(--brand); color:#fff; border-color:var(--brand); }}
  .mini-grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(235px, 1fr)); gap:14px; margin-bottom:26px; }}
  .mini-card {{ background:var(--card); border:1px solid var(--line); border-radius:var(--radius); padding:13px; display:flex; flex-direction:column; justify-content:space-between; gap:8px; box-shadow:var(--shadow); transition:border-color .15s; }}
  .mini-card:hover {{ border-color:var(--brand); }}
  .mini-media {{ height:118px; border-radius:9px; overflow:hidden; background:var(--media-bg); display:flex; align-items:center; justify-content:center; margin-bottom:4px; }}
  .mini-media img {{ width:100%; height:100%; object-fit:contain; padding:6px; }}
  .section-head {{ display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:10px; margin:26px 0 12px; padding-bottom:8px; border-bottom:1px solid var(--line); }}
  .fab-wrap {{ position:fixed; left:16px; bottom:20px; display:flex; flex-direction:column; gap:8px; z-index:30; }}
  .fab {{ width:44px; height:44px; display:flex; align-items:center; justify-content:center; border-radius:999px; color:#fff; text-decoration:none; font-size:18px; font-weight:700; box-shadow:0 4px 14px rgba(0,0,0,.35); border:1px solid rgba(255,255,255,.12); }}
  .fab-wa {{ background:#16a34a; }}
  .fab-tg {{ background:#229ed9; }}
  .mobile-nav {{ display:none; position:fixed; bottom:0; left:0; right:0; background:var(--header); border-top:1px solid var(--line); z-index:40; justify-content:space-around; padding:8px 4px calc(8px + env(safe-area-inset-bottom)); }}
  .mobile-nav a {{ display:flex; flex-direction:column; align-items:center; gap:2px; font-size:11px; font-weight:600; color:var(--nav-ink); text-decoration:none; padding:2px 8px; }}
  .guide-grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(238px, 1fr)); gap:14px; margin:16px 0 22px; }}
  .guide-tile {{ display:flex; flex-direction:column; justify-content:space-between; gap:14px; background:var(--card); border:1px solid var(--line); border-radius:14px; padding:16px; text-decoration:none; color:var(--ink); transition:border-color .15s, transform .15s; box-shadow:var(--shadow); }}
  .guide-tile:hover {{ border-color:var(--brand); transform:translateY(-2px); }}
  .guide-tile:hover .guide-cta {{ background:var(--brand); color:#fff; border-color:var(--brand); }}
  .guide-tile.active {{ border-color:var(--brand); background:var(--badge-bg); }}
  .guide-panel-inline {{ grid-column:1 / -1; scroll-margin-top:86px; }}
  .guide-tile-top {{ display:flex; flex-direction:column; gap:4px; }}
  .guide-tile .ico {{ font-size:26px; display:inline-flex; align-items:center; justify-content:center; width:46px; height:46px; border-radius:12px; background:var(--surface); border:1px solid var(--line); margin-bottom:6px; }}
  .guide-tile b {{ font-size:15px; font-weight:700; line-height:1.4; display:block; }}
  .guide-tile .muted {{ font-size:13px; line-height:1.45; }}
  .guide-cta {{ display:flex; align-items:center; justify-content:space-between; gap:8px; width:100%; padding:10px 14px; border-radius:10px; background:var(--surface); border:1px solid var(--line); color:var(--ink); font-size:13.5px; font-weight:600; transition:background .15s, color .15s, border-color .15s; }}
  .guide-cta svg {{ width:18px; height:18px; flex-shrink:0; transition:transform .15s; }}
  .guide-tile.active .guide-cta {{ background:var(--brand); border-color:var(--brand); color:#fff; }}
  .guide-tile.active .guide-cta svg {{ transform:rotate(180deg); }}
  .spec-list {{ margin:8px 0 0; padding-right:18px; }}
  .spec-list li {{ margin-bottom:5px; font-size:14px; color:var(--ink); }}
  .trust-strip {{ display:flex; flex-wrap:wrap; justify-content:center; gap:24px; color:var(--muted); font-size:13px; margin-bottom:14px; }}
  footer {{ margin-top:42px; padding:24px 0 28px; border-top:1px solid var(--line); text-align:center; color:var(--muted); font-size:13px; }}
  footer strong {{ color:var(--ink); }}
  @media (max-width: 760px) {{
    .desktop-nav {{ display:none !important; }}
    .mobile-nav {{ display:flex; width:100%; max-width:100vw; }}
    .topbar {{ padding:10px 12px; gap:8px; flex-wrap:wrap; }}
    .logo {{ font-size:15px; gap:8px; flex:1 1 auto; }}
    .logo img {{ width:34px; height:34px; }}
    .logo small {{ font-size:10px; }}
    nav {{ gap:7px; flex-wrap:wrap; justify-content:flex-end; max-width:100%; }}
    .nav-cart {{ padding:5px 9px; font-size:12px; gap:5px; }}
    .cart-count {{ padding:0 6px; font-size:11px; min-width:18px; }}
    .theme-switch {{ padding:3px; gap:3px; }}
    .theme-btn {{ width:18px; height:18px; }}
    .user-pill {{ font-size:11px; padding:3px 8px; max-width:130px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
    .wrap {{ padding:12px 12px 92px; width:100%; max-width:100%; overflow-x:clip; }}
    .hero {{ padding:14px; border-radius:14px; }}
    .hero-form {{ gap:8px; }}
    .hero-form input[type=search] {{ flex:1 1 100%; width:100%; min-width:0; }}
    .hero-form button, .hero-form .btn {{ flex:1 1 auto; padding:9px 12px; font-size:13px; }}
    .panel {{ padding:14px; }}
    .panel input[type=text], .panel input[type=search] {{ min-width:0 !important; width:100%; max-width:100%; }}
    table {{ display:block; width:100%; overflow-x:auto; -webkit-overflow-scrolling:touch; }}
    .mini-grid {{ display:flex; width:100%; max-width:100%; overflow-x:auto; scroll-snap-type:x mandatory; gap:10px; padding-bottom:6px; -webkit-overflow-scrolling:touch; }}
    .mini-card {{ min-width:184px; max-width:184px; scroll-snap-align:start; flex:0 0 auto; }}
    .pills {{ width:100%; max-width:100%; flex-wrap:nowrap; overflow-x:auto; padding-bottom:4px; -webkit-overflow-scrolling:touch; }}
    .pill {{ flex:0 0 auto; white-space:nowrap; }}
    .cat-grid {{ grid-template-columns:repeat(3, minmax(0, 1fr)); gap:7px; }}
    .cat-btn {{ padding:9px 6px; font-size:12.5px; }}
    .filter-bar {{ padding:9px; gap:8px; }}
    .filter-bar label {{ flex:1 1 100%; }}
    .filter-bar .btn {{ flex:1 1 auto; }}
    .fab-wrap {{ bottom:72px; left:12px; }}
    .grid {{ grid-template-columns:repeat(2, minmax(0, 1fr)); gap:10px; width:100%; }}
    .guide-grid {{ grid-template-columns:minmax(0, 1fr); gap:10px; }}
    .card {{ padding:10px; gap:8px; min-width:0; }}
    .card-meta {{ flex-wrap:wrap; font-size:11px; }}
    .prod-media {{ height:114px; margin-bottom:8px; }}
    .card h3 {{ font-size:12.5px; }}
    .price {{ font-size:14.5px; word-break:break-word; }}
    .card-actions {{ grid-template-columns:1fr; gap:6px; }}
    .item-hero-media {{ max-width:100%; height:220px; }}
    .section-head {{ margin:20px 0 10px; }}
  }}
  @media (max-width: 440px) {{
    .logo small {{ display:none; }}
    .logo {{ font-size:14px; }}
    .user-pill {{ max-width:100%; }}
  }}
</style>
</head>
<body>
<header><div class="topbar">
  <a class="logo" href="/store"><img src="/static/images/logo.jpg" alt="{html.escape(settings.store_name)}"><span>{html.escape(settings.store_name)}<small>لخدمات الكمبيوتر وأنظمة الحماية</small></span></a>
  <nav>
    <span class="desktop-nav">
      <a class="nav-link" href="/store">المتجر</a>
      <a class="nav-link" href="/store/guide">اختر جهازك</a>
      <a class="nav-link" href="/store/bundles">الباقات</a>
      <a class="nav-link" href="/store/policies">السياسات</a>
      <a class="nav-link" href="/store/orders">طلباتي</a>
    </span>
    <a class="nav-cart" href="/store/cart">السلة<span class="cart-count">{cart_count}</span></a>
    {user_html}
    <div class="theme-switch" role="group" aria-label="تغيير المظهر">
      <button type="button" class="theme-btn" data-set-theme="crimson" title="داكن أحمر" aria-label="داكن أحمر"></button>
      <button type="button" class="theme-btn" data-set-theme="light" title="فاتح" aria-label="فاتح"></button>
      <button type="button" class="theme-btn" data-set-theme="dark" title="داكن أزرق" aria-label="داكن أزرق"></button>
    </div>
  </nav>
</div></header>
<div class="wrap">
{body}
<footer>
  <div class="trust-strip">
    <span>توصيل سريع</span>
    <span>دفع مرن</span>
    <span>دعم فني مباشر</span>
  </div>
  <div style="margin-bottom:8px">خدمة العملاء: <a class="nav-link" href="tel:777729304" dir="ltr">777729304</a> &nbsp;|&nbsp; <a class="nav-link" href="tel:771499499" dir="ltr">771499499</a></div>
  {html.escape(settings.store_name)} — تطوير النظام: <strong>م عبدالوهاب عامر</strong>
</footer>
</div>
<script>
  (function(){{
    var btns = document.querySelectorAll('[data-set-theme]');
    function sync(t){{
      btns.forEach(function(b){{ b.classList.toggle('active', b.getAttribute('data-set-theme') === t); }});
    }}
    var cur = document.documentElement.getAttribute('data-theme') || 'crimson';
    sync(cur);
    btns.forEach(function(b){{
      b.addEventListener('click', function(){{
        var t = b.getAttribute('data-set-theme');
        document.documentElement.setAttribute('data-theme', t);
        try {{ localStorage.setItem('store_theme', t); }} catch(e) {{}}
        sync(t);
      }});
    }});
  }})();
</script>
<nav class="mobile-nav" aria-label="التنقل السريع">
  <a href="/store">🏠<span>الرئيسية</span></a>
  <a href="/store/guide">🧭<span>اختر جهازك</span></a>
  <a href="/store/bundles">🎁<span>الباقات</span></a>
  <a href="/store/cart">🛒<span>سلتي{cart_badge}</span></a>
  <a href="/store/orders">📦<span>طلباتي</span></a>
</nav>
<div class="fab-wrap">
  <a class="fab fab-wa" title="واتساب خدمة العملاء" aria-label="واتساب" href="https://wa.me/{_WHATSAPP_NUMBER}?text={quote('مرحباً ' + settings.store_name + '، أرغب بالاستفسار عن منتج.')}" target="_blank" rel="noopener">💬</a>
  <a class="fab fab-tg" title="بوت تيليجرام" aria-label="تيليجرام" href="https://t.me/my_comp_store_bot" target="_blank" rel="noopener">🤖</a>
</div>
</body></html>"""


def _cart_count(db, customer: Customer | None) -> int:
    if not customer:
        return 0
    return sum(int(it["qty"]) for it in store_tools.view_cart(db, customer).get("items", []))


@router.get("/login", include_in_schema=False)
async def store_login(t: str = "", request: Request = None):
    tg_id = verify_signed_token(t)
    if not tg_id:
        return _redirect("/store", error="رابط الدخول غير صالح أو منتهي الصلاحية. أرسل /web في بوت تيليجرام للحصول على رابط جديد.")
    with SessionLocal() as db:
        store_tools.get_or_create_customer(db, tg_id)
    session_token = create_signed_token(tg_id, ttl_seconds=SESSION_TTL_SECONDS)
    resp = _redirect("/store", ok="تم تسجيل دخولك بنجاح! سلتك وطلباتك متزامنة الآن مع تيليجرام.")
    is_https = request is not None and request.url.scheme == "https"
    resp.set_cookie(
        SESSION_COOKIE,
        session_token,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        secure=is_https,
    )
    return resp


@router.get("/logout", include_in_schema=False)
async def store_logout():
    resp = _redirect("/store", ok="تم تسجيل الخروج بنجاح.")
    resp.delete_cookie(SESSION_COOKIE)
    return resp


_STORE_PAGE_SIZE = 16


_LAPTOP_SERIES_ORDER = [
    ("ThinkPad P15", "ThinkPad P15 (Workstation)"),
    ("HP ZBook", "HP ZBook (Workstation)"),
    ("Dell Precision", "Dell Precision (Workstation)"),
    ("Lenovo Legion", "Lenovo Legion (ألعاب)"),
    ("ASUS Gaming", "ASUS TUF / ROG (ألعاب)"),
    ("أجهزة الألعاب", "لابتوبات الألعاب"),
    ("Lenovo ThinkPad", "Lenovo ThinkPad"),
]


def _matches_laptop_series(p: Product, series: str) -> bool:
    if p.category != "Laptops":
        return False
    b_low = (p.brand or "").strip().lower()
    txt = f"{p.name or ''} {p.sku or ''} {p.description or ''}".lower()
    if series == "ThinkPad P15":
        return "p15" in txt and ("thinkpad" in txt or b_low == "lenovo")
    if series == "HP ZBook":
        return "zbook" in txt
    if series == "Dell Precision":
        return "precision" in txt
    if series == "Lenovo Legion":
        return "legion" in txt
    if series == "ASUS Gaming":
        return b_low == "asus" and any(k in txt for k in ("tuf", "rog", "gaming"))
    if series == "أجهزة الألعاب":
        return any(k in txt for k in ("gaming", "legion", "tuf", "rog", "loq", "cyborg", "pavilion gaming", "omen", "nitro", "dell g15"))
    if series == "Lenovo ThinkPad":
        return b_low == "lenovo" and "thinkpad" in txt
    return False


def _laptop_group_key(p: Product) -> str:
    """Group laptops by workstation/gaming series first, then brand."""
    if p.category == "Laptops":
        if _matches_laptop_series(p, "ThinkPad P15"):
            return "ThinkPad P15 (Workstation)"
        if _matches_laptop_series(p, "HP ZBook"):
            return "HP ZBook (Workstation)"
        if _matches_laptop_series(p, "Dell Precision"):
            return "Dell Precision (Workstation)"
        if _matches_laptop_series(p, "Lenovo Legion"):
            return "Lenovo Legion (ألعاب)"
        if _matches_laptop_series(p, "ASUS Gaming"):
            return "ASUS TUF / ROG (ألعاب)"
        if _matches_laptop_series(p, "أجهزة الألعاب"):
            return "ألعاب أخرى (LOQ / Omen / Dell G / Nitro / MSI)"
        if _matches_laptop_series(p, "Lenovo ThinkPad"):
            return "Lenovo ThinkPad"
    return (p.brand or "").strip() or "أخرى"


def _render_product_card(p: Product) -> str:
    if p.stock_qty <= 0:
        status_html = '<span class="status-dot dot-out"><i></i>غير متوفر</span>'
        add_btn = '<button disabled>غير متوفر</button>'
    elif p.stock_qty <= 3:
        status_html = '<span class="status-dot dot-low"><i></i>كمية محدودة</span>'
        add_btn = (
            f'<form method="post" action="/store/cart/add">'
            f'<input type="hidden" name="sku" value="{html.escape(p.sku)}">'
            f'<button type="submit">أضف للسلة</button></form>'
        )
    else:
        status_html = '<span class="status-dot dot-ok"><i></i>متوفر</span>'
        add_btn = (
            f'<form method="post" action="/store/cart/add">'
            f'<input type="hidden" name="sku" value="{html.escape(p.sku)}">'
            f'<button type="submit">أضف للسلة</button></form>'
        )
    sku_esc = html.escape(p.sku)
    wa_url = html.escape(_whatsapp_order_url(p.name, p.sku, p.price_usd))
    return f"""<div class="card">
  <div>
    <a href="/store/item/{sku_esc}" style="text-decoration:none">{_product_media_html(p.name, p.category, p.image_url, subcategory=p.subcategory or "", sku=p.sku)}</a>
    <div class="card-meta">
      <span>{html.escape(p.brand)}</span>
      {status_html}
    </div>
    <h3><a href="/store/item/{sku_esc}">{html.escape(p.name)}</a></h3>
  </div>
  <div>
    <div class="price">{_fmt_price_html(p.price_usd)}</div>
    <div class="card-actions">
      {add_btn}
      <a class="btn btn-wa" href="{wa_url}" target="_blank" rel="noopener">واتساب</a>
    </div>
  </div>
</div>"""


_CATEGORY_PRIORITY = {
    "Laptops": 0,     # أجهزة الكمبيوتر / اللابتوبات
    "Components": 1,  # قطع التجميع
    "Monitors": 2,    # الشاشات
    "Cameras": 3,     # كاميرات المراقبة
    "Networking": 4,  # أجهزة الشبكات
    "Cable": 5,       # كابلات وسويتشات
    "Accessories": 6, # الإكسسوارات
}

_FEATURED_LAPTOP_SKUS = [
    "LAP-LEN-P15G2",
    "LAP-HP-ZBOOK-F15G8",
    "LAP-LEGION5I",
    "LAP-ASU-TUF15",
]

_FEATURED_CAMERA_SKUS = [
    "CAM-DAHUA-KIT4",
    "CAM-HIK-IPKIT",
    "CAM-WIRELESS-KIT",
    "CAM-DAH-XVR8CH",
]


_PRIORITY_SKU_ORDER = {
    "LAP-LEN-P15G2": 0,
    "LAP-LEN-P15G1": 1,
    "LAP-HP-ZBOOK-F15G8": 2,
    "LAP-HP-ZBOOK-P15G7": 3,
    "LAP-DEL-PREC5560": 4,
    "LAP-DEL-PREC7560": 5,
    "LAP-LEGION5I": 6,
    "LAP-LEN-LEG5PRO": 7,
    "LAP-ASU-ROG-G15": 8,
    "LAP-ASU-TUF15": 9,
    "LAP-ASU-TUF17": 10,
    "LAP-APP-MBP14-M1P": 11,
    "LAP-APP-MBA-M1": 12,
    "LAP-DEL-XPS15": 13,
    "LAP-HP-OMEN16": 14,
    "LAP-LEN-X1C": 15,
    "LAP-LEN-LOQ15": 16,
    "LAP-DEL-G15": 17,
    "LAP-ACR-NITRO5": 18,
}


def _product_priority_key(p: Product) -> tuple:
    eff_cat = "Cameras" if _is_camera_fields(p.category, p.subcategory or "", p.sku) else (p.category or "")
    return (
        0 if p.stock_qty > 0 else 1,
        _CATEGORY_PRIORITY.get(eff_cat, 99),
        _PRIORITY_SKU_ORDER.get(p.sku, 100),
        -int(p.stock_qty > 3),
        (p.name or "").lower(),
    )


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse, include_in_schema=False)
async def store_home(
    request: Request,
    q: str = "",
    category: str = "",
    brand: str = "",
    group: str = "",
    in_stock: int = 0,
    sort: str = "",
    page: int = 1,
):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        cc = _cart_count(db, customer)
        all_active = db.query(Product).filter(Product.is_active.is_(True)).all()
        all_cats_set = {p.category for p in all_active if p.category}
        has_cameras = any(_is_camera_fields(p.category, p.subcategory or "", p.sku) for p in all_active)
        if has_cameras:
            all_cats_set.add("Cameras")
        all_cats = sorted(all_cats_set, key=lambda c: (_CATEGORY_PRIORITY.get(c, 99), c))

        if category == "Cameras":
            cat_products = [p for p in all_active if _is_camera_fields(p.category, p.subcategory or "", p.sku)]
        elif category:
            cat_products = [p for p in all_active if p.category == category]
        else:
            cat_products = list(all_active)

        brand_counts: dict[str, int] = {}
        series_counts: dict[str, int] = {}
        for p in cat_products:
            b = (p.brand or "").strip()
            if b:
                brand_counts[b] = brand_counts.get(b, 0) + 1
            if category == "Laptops":
                for skey, _ in _LAPTOP_SERIES_ORDER:
                    if _matches_laptop_series(p, skey):
                        series_counts[skey] = series_counts.get(skey, 0) + 1

        products = cat_products
        if brand:
            if any(brand == skey for skey, _ in _LAPTOP_SERIES_ORDER):
                products = [p for p in products if _matches_laptop_series(p, brand)]
            else:
                b_low = brand.strip().lower()
                products = [p for p in products if (p.brand or "").strip().lower() == b_low]
        if in_stock:
            products = [p for p in products if p.stock_qty > 0]
        if q.strip():
            ql = q.strip().lower()
            products = [
                p for p in products
                if ql in (p.name or "").lower()
                or ql in (p.brand or "").lower()
                or ql in (p.sku or "").lower()
                or ql in (p.description or "").lower()
            ]
        if sort == "price_asc":
            products.sort(key=lambda p: (float(p.price_usd), p.name))
        elif sort == "price_desc":
            products.sort(key=lambda p: (-float(p.price_usd), p.name))
        elif sort == "newest":
            products.sort(key=lambda p: -p.id)
        else:
            products.sort(key=_product_priority_key)

        total_products = len(products)
        group_mode = group == "brand"
        total_pages = 1 if group_mode else max(1, (total_products + _STORE_PAGE_SIZE - 1) // _STORE_PAGE_SIZE)
        page = max(1, min(page, total_pages))
        show_showcase = not q.strip() and not category and not brand and not group_mode and not in_stock and not sort and page == 1
        laptop_offers: list[Product] = []
        camera_offers: list[Product] = []
        if show_showcase:
            by_sku = {p.sku: p for p in products}
            # 1) Featured computers & laptops first
            picked_lap_skus: set[str] = set()
            for l_sku in _FEATURED_LAPTOP_SKUS:
                lp = by_sku.get(l_sku)
                if lp and lp.stock_qty > 0:
                    laptop_offers.append(lp)
                    picked_lap_skus.add(l_sku)
            if len(laptop_offers) < 4:
                extra_laps = sorted(
                    (
                        p for p in products
                        if p.category == "Laptops"
                        and p.sku not in picked_lap_skus
                        and p.stock_qty > 0
                    ),
                    key=lambda x: (-x.stock_qty, -float(x.price_usd), x.name),
                )
                laptop_offers.extend(extra_laps[: 4 - len(laptop_offers)])

            # 2) Featured surveillance camera kits & offers
            picked_skus: set[str] = set()
            for c_sku in _FEATURED_CAMERA_SKUS:
                cp = by_sku.get(c_sku)
                if cp and cp.stock_qty > 0:
                    camera_offers.append(cp)
                    picked_skus.add(c_sku)
            if len(camera_offers) < 4:
                extra_cams = sorted(
                    (
                        p for p in products
                        if _is_camera_fields(p.category, p.subcategory or "", p.sku)
                        and p.sku not in picked_skus
                        and p.stock_qty > 0
                    ),
                    key=lambda x: (-float(x.price_usd), x.name),
                )
                camera_offers.extend(extra_cams[: 4 - len(camera_offers)])

            best_sellers = [
                store_tools.serialize_product(by_sku[sku])
                for sku in store_tools.BEST_SELLER_SKUS[:4]
                if sku in by_sku
            ]
            low_offers = [
                store_tools.serialize_product(p)
                for p in sorted(
                    (p for p in products if 1 <= p.stock_qty <= 3),
                    key=lambda x: (x.stock_qty, -x.price_usd),
                )[:4]
            ]
            bundle_keys = ["cctv_shop", "cctv_ip", "cctv_single", "home_network"]
            bundles_preview = []
            for key in bundle_keys:
                b = store_tools.BUNDLES.get(key)
                if not b:
                    continue
                b_items = [store_tools.serialize_product(by_sku[s]) for s in b["skus"] if s in by_sku]
                if not b_items:
                    continue
                bundles_preview.append({
                    "key": key,
                    "name": b["name"],
                    "note": b["note"],
                    "items": b_items,
                    "total_usd": round(sum(it["price_usd"] for it in b_items), 2),
                })
        else:
            best_sellers = []
            low_offers = []
            bundles_preview = []

        if group_mode:
            page_products = products
        else:
            start_idx = (page - 1) * _STORE_PAGE_SIZE
            page_products = products[start_idx : start_idx + _STORE_PAGE_SIZE]

    sort_qs = f"&sort={quote(sort)}" if sort else ""
    cat_grid_html = f'<a class="cat-btn{" active" if not category else ""}" href="/store{("?sort=" + quote(sort)) if sort else ""}">الكل</a>'
    for c in all_cats:
        lbl = _CAT_LABELS.get(c, c)
        extra_grp = "&group=brand" if (c == "Laptops" and group_mode) else ""
        cat_grid_html += f'<a class="cat-btn{" active" if c == category else ""}" href="/store?category={quote(c)}{sort_qs}{extra_grp}">{html.escape(lbl)}</a>'

    # Clean dropdown filter bar when a category is selected (no crowded pill cloud!)
    filter_bar_html = ""
    if category:
        brand_opts = [f'<option value=""{" selected" if not brand else ""}>الكل ({len(cat_products)})</option>']
        if category == "Laptops":
            series_opts = []
            for skey, slbl in _LAPTOP_SERIES_ORDER:
                cnt = series_counts.get(skey, 0)
                if cnt > 0:
                    series_opts.append(
                        f'<option value="{html.escape(skey)}"{" selected" if brand == skey else ""}>{html.escape(slbl)} ({cnt})</option>'
                    )
            if series_opts:
                brand_opts.append(f'<optgroup label="الفئات والسلاسل">{"".join(series_opts)}</optgroup>')
        corp_opts = [
            f'<option value="{html.escape(bname)}"{" selected" if brand == bname else ""}>{html.escape(bname)} ({cnt})</option>'
            for bname, cnt in sorted(brand_counts.items(), key=lambda x: (-x[1], x[0]))
        ]
        if corp_opts:
            brand_opts.append(f'<optgroup label="حسب الشركة">{"".join(corp_opts)}</optgroup>')

        toggle_grp_href = (
            f"/store?category={quote(category)}"
            + (f"&brand={quote(brand)}" if brand else "")
            + sort_qs
            + ("" if group_mode else "&group=brand")
        )
        toggle_grp_lbl = "عرض شبكي عادي" if group_mode else "عرض مجمّع حسب النوع"
        filter_bar_html = (
            '<form method="get" action="/store" class="filter-bar">'
            f'<input type="hidden" name="category" value="{html.escape(category)}">'
            + (f'<input type="hidden" name="q" value="{html.escape(q)}">' if q.strip() else '')
            + (f'<input type="hidden" name="in_stock" value="1">' if in_stock else '')
            + (f'<input type="hidden" name="group" value="brand">' if group_mode else '')
            + f'<label>النوع / الشركة:<select name="brand" onchange="this.form.submit()" aria-label="النوع أو الشركة">{"".join(brand_opts)}</select></label>'
            + '<label>الترتيب:<select name="sort" onchange="this.form.submit()" aria-label="الترتيب">'
            + f'<option value=""{" selected" if not sort else ""}>الافتراضي</option>'
            + f'<option value="price_asc"{" selected" if sort == "price_asc" else ""}>الأقل سعراً</option>'
            + f'<option value="price_desc"{" selected" if sort == "price_desc" else ""}>الأعلى سعراً</option>'
            + f'<option value="newest"{" selected" if sort == "newest" else ""}>الأحدث</option>'
            + '</select></label>'
            + f'<a class="btn{" " if group_mode else " btn-outline"}" href="{toggle_grp_href}">{toggle_grp_lbl}</a>'
            + '</form>'
        )

    if group_mode:
        grouped: dict[str, list[Product]] = {}
        for p in page_products:
            grouped.setdefault(_laptop_group_key(p), []).append(p)
        grp_prio = {
            "ThinkPad P15 (Workstation)": 0,
            "HP ZBook (Workstation)": 1,
            "Dell Precision (Workstation)": 2,
            "Lenovo Legion (ألعاب)": 3,
            "ASUS TUF / ROG (ألعاب)": 4,
            "ألعاب أخرى (LOQ / Omen / Dell G / Nitro / MSI)": 5,
            "Lenovo ThinkPad": 6,
            "Lenovo": 7,
        }
        order_keys = sorted(
            grouped.keys(),
            key=lambda k: (grp_prio.get(k, 10), -len(grouped[k]), k),
        )
        catalog_html = ""
        for gname in order_keys:
            g_items = grouped[gname]
            g_cards = "".join(_render_product_card(p) for p in g_items)
            catalog_html += (
                f'<div class="section-head"><h2>🏷 {html.escape(gname)} ({len(g_items)})</h2></div>'
                f'<div class="grid">{g_cards}</div>'
            )
        if not catalog_html:
            catalog_html = '<div class="panel">لا توجد منتجات مطابقة لبحثك حالياً.</div>'
    else:
        cards = "".join(_render_product_card(p) for p in page_products)
        catalog_html = f'<div class="grid">{cards or "<div class=panel>لا توجد منتجات مطابقة لبحثك حالياً.</div>"}</div>'

    def _page_url(target_page: int) -> str:
        params = [f"page={target_page}"]
        if q.strip():
            params.append(f"q={quote(q.strip())}")
        if category:
            params.append(f"category={quote(category)}")
        if brand:
            params.append(f"brand={quote(brand)}")
        if in_stock:
            params.append("in_stock=1")
        if sort:
            params.append(f"sort={quote(sort)}")
        return "/store?" + "&".join(params)

    pager_html = ""
    if not group_mode and total_pages > 1:
        p_parts = []
        if page > 1:
            p_parts.append(f'<a href="{_page_url(page - 1)}">◀️ السابق</a>')
        for num in range(1, total_pages + 1):
            if num == page:
                p_parts.append(f'<span class="cur">{num}</span>')
            elif num == 1 or num == total_pages or abs(num - page) <= 1:
                p_parts.append(f'<a href="{_page_url(num)}">{num}</a>')
        if page < total_pages:
            p_parts.append(f'<a href="{_page_url(page + 1)}">التالي ▶️</a>')
        pager_html = f'<div class="pager">{"".join(p_parts)}</div>'
    showcase_html = ""
    if show_showcase:
        if laptop_offers:
            lap_cards = "".join(_render_product_card(p) for p in laptop_offers)
            showcase_html += (
                '<div class="section-head"><h2>💻 أجهزة الكمبيوتر واللابتوبات</h2>'
                '<a class="nav-link" href="/store?category=Laptops" style="font-size:13px">عرض جميع اللابتوبات</a></div>'
                f'<div class="grid" style="margin-bottom:26px">{lap_cards}</div>'
            )

        if camera_offers:
            cam_cards = "".join(_render_product_card(p) for p in camera_offers)
            showcase_html += (
                '<div class="section-head"><h2>📹 عروض كاميرات المراقبة وأنظمة الحماية</h2>'
                '<a class="nav-link" href="/store?category=Cameras" style="font-size:13px">عرض جميع الكاميرات</a></div>'
                f'<div class="grid" style="margin-bottom:26px">{cam_cards}</div>'
            )

        if best_sellers:
            bs_cards = "".join(
                f'<div class="mini-card"><div>'
                f'<a href="/store/item/{html.escape(p["sku"])}"><div class="mini-media"><img src="{html.escape(_resolve_product_image(p["category"], p.get("image_url"), subcategory=p.get("subcategory") or "", sku=p["sku"]))}" alt="{html.escape(p["name"])}" loading="lazy"></div></a>'
                f'<div class="muted">{html.escape(p["brand"])}</div>'
                f'<div style="font-weight:600;font-size:14px;margin-top:2px"><a class="nav-link" style="color:var(--ink)" href="/store/item/{html.escape(p["sku"])}">{html.escape(p["name"][:44])}</a></div></div>'
                f'<div class="row" style="justify-content:space-between;margin-top:6px"><b style="color:var(--ink)">{_fmt_price_html(p["price_usd"])}</b>'
                f'<a class="nav-link" href="/store/item/{html.escape(p["sku"])}" style="font-size:12px">التفاصيل</a></div></div>'
                for p in best_sellers
            )
            showcase_html += f'<div class="section-head"><h2>الأكثر مبيعاً</h2></div><div class="mini-grid">{bs_cards}</div>'

        if bundles_preview:
            bd_cards = "".join(
                f'<div class="mini-card"><div><span class="badge">{"باقة مراقبة" if b["key"].startswith("cctv") else "باقة جاهزة"}</span>'
                f'<div style="font-weight:700;font-size:15px;margin-top:8px">{html.escape(b["name"])}</div>'
                f'<div class="muted" style="margin-top:4px">{html.escape(b.get("note", ""))}</div></div>'
                f'<div class="row" style="justify-content:space-between;margin-top:8px"><b style="color:var(--ink)">{_fmt_price_html(b["total_usd"])}</b>'
                f'<a class="btn btn-outline" href="/store/bundles" style="padding:5px 10px;font-size:12px">التفاصيل</a></div></div>'
                for b in bundles_preview
            )
            showcase_html += f'<div class="section-head"><h2>الباقات الجاهزة</h2><a class="nav-link" href="/store/bundles" style="font-size:13px">عرض الكل</a></div><div class="mini-grid">{bd_cards}</div>'

    missing_box = """
<div class="panel" style="margin-top:30px">
  <h2 style="margin-bottom:6px">لم تجد الجهاز الذي تبحث عنه؟</h2>
  <p class="muted" style="margin:0 0 12px">اكتب اسم الجهاز أو القطعة المطلوبة وسنعمل على توفيرها لك والتواصل معك.</p>
  <form method="post" action="/store/request-missing" class="row">
    <input type="text" name="requested_query" required maxlength="200" placeholder="مثال: RTX 4070 أو ThinkPad X1..." style="flex:1;min-width:220px">
    <button type="submit">إرسال الطلب</button>
  </form>
</div>"""

    heading_title = f"{html.escape(brand)}" if brand else (html.escape(_CAT_LABELS.get(category, category)) if category else "جميع المنتجات")
    sort_bar = "" if category else (
        f'<form method="get" action="/store" class="row">'
        + (f'<input type="hidden" name="q" value="{html.escape(q)}">' if q.strip() else '')
        + (f'<input type="hidden" name="in_stock" value="1">' if in_stock else '')
        + '<select name="sort" onchange="this.form.submit()" aria-label="الترتيب">'
        + f'<option value=""{" selected" if not sort else ""}>الافتراضي</option>'
        + f'<option value="price_asc"{" selected" if sort == "price_asc" else ""}>الأقل سعراً</option>'
        + f'<option value="price_desc"{" selected" if sort == "price_desc" else ""}>الأعلى سعراً</option>'
        + f'<option value="newest"{" selected" if sort == "newest" else ""}>الأحدث</option>'
        + '</select>'
        + '</form>'
    )
    body = f"""
{_alerts_html(request)}
<div style="margin:2px 0 14px">
  <a class="btn" href="/store/guide" style="padding:10px 18px;font-size:14px">🧭 مساعد اختيار الجهاز الذكي</a>
</div>
<div class="cat-grid">{cat_grid_html}</div>
{filter_bar_html}
{showcase_html}
<div class="section-head">
  <h2>{heading_title} <span class="muted" style="font-weight:500">({total_products})</span></h2>
  {sort_bar}
</div>
{catalog_html}
{pager_html}
{missing_box}
"""
    return HTMLResponse(_layout("المتجر", body, customer, cc))


GUIDE_PROFILES = {
    "ai_eng": {
        "icon": "🤖",
        "title": "هندسة، ذكاء اصطناعي وبرمجة متقدمة",
        "short": "AI • برمجة • محاكاة • CAD",
        "summary": "تحتاج معالجاً قوياً متعدد الأنوية وذاكرة RAM كبيرة للتعامل مع Python وDocker والتعلّم الآلي وبرامج الهندسة.",
        "specs": [
            "المعالج: Core i7 / Ryzen 7 (أو Workstation Xeon / HX)",
            "الذاكرة (RAM): 16GB كحد أدنى — ويُفضّل 32GB للتدريب والمشاريع الثقيلة",
            "التخزين: 512GB–1TB NVMe SSD سريع",
            "كرت الشاشة: كرت مخصص (RTX / Quadro) للبرامج الهندسية والذكاء الاصطناعي",
        ],
        "categories": ("Laptops",),
        "keywords": ("workstation", "p15", "zbook", "precision", "legion", "tuf", "rog", "loq", "omen", "rtx", "m1 pro", "i7", "ryzen 7", "probook 460", "x1 carbon", "5420"),
    },
    "gaming": {
        "icon": "🎮",
        "title": "ألعاب وجرافيك عالية (Gaming & 3D)",
        "short": "ألعاب • 3D • بث مباشر",
        "summary": "الأولوية الأولى هنا لكرت الشاشة المخصص (RTX) ونظام التبريد القوي والشاشة عالية التحديث.",
        "specs": [
            "كرت الشاشة: NVIDIA RTX 3050 / 4050 / 4060 أو أعلى",
            "المعالج: Core i5/i7 من سلسلة H/HX أو Ryzen 7",
            "الذاكرة (RAM): 16GB قابلة للترقية",
            "التبريد والشاشة: مروحتان + شاشة 144Hz لتجربة لعب سلسة",
        ],
        "categories": ("Laptops",),
        "keywords": ("gaming", "legion", "tuf", "rog", "loq", "omen", "nitro", "dell g15", "cyborg", "pavilion gaming", "rtx"),
    },
    "design": {
        "icon": "🎨",
        "title": "تصميم جرافيك ومونتاج فيديو",
        "short": "Photoshop • Premiere • Blender",
        "summary": "تحتاج توازناً ممتازاً بين دقة ألوان الشاشة، سرعة الذاكرة والتخزين، وكرت شاشة أو معالج قوي.",
        "specs": [
            "الشاشة: FHD / IPS دقيقة الألوان (15.6 أو 14 بوصة مريحة)",
            "الذاكرة (RAM): 16GB أو أكثر للعمل على طبقات ومشاريع متعددة",
            "التخزين: 512GB SSD سريع لفتح المشاريع الثقيلة",
            "المعالج/الكرت: Core i7 / Workstation أو لابتوب Gaming بأداء عالٍ",
        ],
        "categories": ("Laptops",),
        "keywords": ("p15", "zbook", "precision", "workstation", "xps", "macbook", "m1", "x1 carbon", "legion", "tuf", "rog", "loq", "lat7430", "7430", "cyborg", "2-in-1"),
    },
    "study": {
        "icon": "📚",
        "title": "دراسة جامعية وأعمال مكتبية",
        "short": "جامعة • Office • تصفّح",
        "summary": "أهم ما تحتاجه هو خفة الوزن، بطارية مريحة، لوحة مفاتيح ممتازة، وأداء سلس لبرامج الدراسة والاجتماعات.",
        "specs": [
            "المعالج: Core i5 أو i7 اقتصادي (أو Core 7 حديث)",
            "الذاكرة (RAM): 8GB–16GB تكفي بامتياز للدراسة وتعدد المهام",
            "التخزين: 256GB–512GB SSD لإقلاع فوري خلال ثوانٍ",
            "الوزن والمتانة: هيكل عملي سهل الحمل يومياً (مثل ThinkPad / Vivobook / Aspire)",
        ],
        "categories": ("Laptops",),
        "keywords": ("vivobook", "aspire", "ideapad", "student", "t490", "t14", "v15", "450 g8", "probook"),
    },
    "pos_light": {
        "icon": "🏪",
        "title": "أنظمة محلات، كاشير ومحاسبة ومهام خفيفة",
        "short": "نقاط بيع • محاسبة • اقتصاد",
        "summary": "لا تحتاج دفع مبالغ كبيرة! الأجهزة العملية المستعملة النظيفة (مثل ThinkPad وLatitude وEliteBook) تتحمل العمل الطويل بأقل تكلفة.",
        "specs": [
            "النوع الأنسب: Lenovo ThinkPad / Dell Latitude / HP EliteBook (فئة الأعمال المتينة)",
            "المعالج: Core i5 عملي اقتصادي في استهلاك الطاقة",
            "الذاكرة والتخزين: 8GB RAM + 256GB SSD لتشغيل نظام المحاسبة بسرعة",
            "الميزة الكبرى: صيانة سهلة، قطع متوفرة، وعمر افتراضي طويل جداً",
        ],
        "categories": ("Laptops",),
        "keywords": ("t480", "t490", "e14", "t14", "7420", "840 g8", "used", "v15", "450 g8"),
    },
    "networking": {
        "icon": "🌐",
        "title": "شبكات وإنترنت للمنازل والشركات",
        "short": "راوترات • Wi-Fi 6 • مقوّيات",
        "summary": "اختر حسب مساحة التغطية وعدد المستخدمين: راوتر 4G للانترنت المتنقل، أو Wi-Fi 6 وAccess Point لتغطية قوية ومستقرة.",
        "specs": [
            "للمنزل الصغير: راوتر Wi-Fi اقتصادي أو مودم 4G LTE جاهز",
            "للمكاتب والمباني: Access Point احترافي (Ubiquiti / TP-Link EAP)",
            "لربط المسافات: أطباق ربط خارجية (PowerBeam / CPE510)",
            "لحماية الشبكة: يفضّل إضافة بطارية UPS للراوتر عند انقطاع الكهرباء",
        ],
        "categories": ("Networking",),
        "keywords": ("wifi", "wi-fi", "ax", "mr", "powerbeam", "u6", "cpe", "eap", "kt giga", "router"),
    },
    "cameras": {
        "icon": "📹",
        "title": "أنظمة كاميرات مراقبة للمحلات والمنازل",
        "short": "Dahua • Hikvision • IP",
        "summary": "لأنظمة المراقبة الموثوقة اختر دقة مناسبة (2MP–5MP) ومسجل بعدد القنوات الكافي مع سويتش PoE لكاميرات IP.",
        "specs": [
            "للمحل الصغير/المنزل: طقم 4 كاميرات مع مسجل DVR/XVR 4 قنوات",
            "للمحلات الكبيرة والمستودعات: كاميرات IP 5MP مع مسجل 8 قنوات",
            "التوصيل: كابل Cat6 جيد + سويتش PoE لكاميرات IP",
            "للاستمرارية: جهاز UPS أو منظم جهد لحماية المسجل والكاميرات",
        ],
        "categories": ("Cameras", "Networking"),
        "keywords": ("camera", "dahua", "hikvision", "xvr", "dvr", "nvr", "unv", "wireless", "kit", "poe"),
    },
}


def _score_product_for_profile(p: Product, profile: dict) -> int:
    score = 0
    if p.category in profile["categories"]:
        score += 10
    haystack = " ".join([
        p.name or "",
        p.brand or "",
        p.subcategory or "",
        p.description or "",
        json.dumps(p.specs_json or {}, ensure_ascii=False),
    ]).lower()
    for kw in profile["keywords"]:
        if kw in haystack:
            score += 4
    if p.stock_qty > 0:
        score += 3
    return score


def _extract_quick_specs(p: Product) -> str:
    specs = p.specs_json if isinstance(p.specs_json, dict) else {}
    parts: list[str] = []
    if specs.get("cpu"):
        parts.append(str(specs["cpu"]))
    if specs.get("gpu"):
        parts.append(str(specs["gpu"]))
    if specs.get("ram_gb"):
        parts.append(f"RAM {specs['ram_gb']}GB")
    elif specs.get("ram"):
        parts.append(str(specs["ram"]))
    if specs.get("storage_gb"):
        parts.append(f"{specs['storage_gb']}GB SSD")
    elif specs.get("storage"):
        parts.append(str(specs["storage"]))
    if specs.get("screen_inch"):
        parts.append(f'{specs["screen_inch"]}"')
    if specs.get("resolution"):
        parts.append(str(specs["resolution"]))
    if specs.get("channels"):
        parts.append(f"{specs['channels']}CH")
    return " • ".join(parts[:4])


@router.get("/guide", response_class=HTMLResponse)
async def store_guide(request: Request, use: str = "", budget: str = ""):
    active_use = use.strip() if use.strip() in GUIDE_PROFILES else ""
    active_budget = budget.strip() if budget.strip() in ("eco", "mid", "pro") else ""
    profile = GUIDE_PROFILES.get(active_use) if active_use else None

    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        cc = _cart_count(db, customer)
        all_active = db.query(Product).filter(Product.is_active.is_(True), Product.stock_qty > 0).all()

    chevron_svg = '<svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 7.5L10 12.5L15 7.5"/></svg>'

    def _matches_budget(price_usd: float, bval: str) -> bool:
        if bval == "eco":
            return price_usd <= 450
        if bval == "mid":
            return 450 < price_usd <= 950
        if bval == "pro":
            return price_usd > 950
        return True

    grid_items_html = []
    for key, cfg in GUIDE_PROFILES.items():
        is_act = key == active_use
        tile_href = "/store/guide" if is_act else f"/store/guide?use={key}"
        cta_label = "إغلاق هذا التبويب" if is_act else "عرض المواصفات والأجهزة"

        candidates = [
            p for p in all_active
            if p.category in cfg["categories"] or _score_product_for_profile(p, cfg) >= 8
        ]
        candidates.sort(key=lambda p: (-_score_product_for_profile(p, cfg), float(p.price_usd)))
        # Keep up to 16 best candidates so instant client-side budget filtering always has rich matches
        recs = candidates[:16]

        spec_items = "".join(f"<li>{html.escape(s)}</li>" for s in cfg["specs"])
        wa_consult = html.escape(
            f"https://wa.me/{_WHATSAPP_NUMBER}?text=" + quote(f"مرحباً {settings.store_name}، أريد استشارة لاختيار جهاز مناسب لـ: {cfg['title']}")
        )
        cur_budget = active_budget if is_act else ""
        budget_pills = "".join(
            f'<button type="button" class="pill{" active" if cur_budget == bval else ""}" data-guide-budget="{bval}">{blbl}</button>'
            for bval, blbl in [
                ("", "كل الميزانيات"),
                ("eco", "اقتصادي (حتى $450)"),
                ("mid", "متوسط ($450 – $950)"),
                ("pro", "احترافي (أكثر من $950)"),
            ]
        )

        rec_cards = ""
        visible_count = 0
        for p in recs:
            price_val = float(p.price_usd)
            show_card = _matches_budget(price_val, cur_budget) and visible_count < 8
            if show_card:
                visible_count += 1
            sku_esc = html.escape(p.sku)
            quick = _extract_quick_specs(p)
            wa_url = html.escape(_whatsapp_order_url(p.name, p.sku, p.price_usd))
            status_html = '<span class="status-dot dot-low"><i></i>كمية محدودة</span>' if p.stock_qty <= 3 else '<span class="status-dot dot-ok"><i></i>متوفر</span>'
            rec_cards += f"""<div class="card" data-price="{price_val:.2f}"{"" if show_card else " hidden"}>
  <div>
    <a href="/store/item/{sku_esc}" style="text-decoration:none">{_product_media_html(p.name, p.category, p.image_url, subcategory=p.subcategory or "", sku=p.sku)}</a>
    <div class="card-meta">
      <span>{html.escape(p.brand)}</span>
      {status_html}
    </div>
    <h3><a href="/store/item/{sku_esc}">{html.escape(p.name)}</a></h3>
    {f'<div class="muted" style="margin-top:4px">{html.escape(quick)}</div>' if quick else ''}
  </div>
  <div>
    <div class="price">{_fmt_price_html(p.price_usd)}</div>
    <div class="card-actions">
      <form method="post" action="/store/cart/add"><input type="hidden" name="sku" value="{sku_esc}"><button type="submit">أضف للسلة</button></form>
      <a class="btn btn-wa" href="{wa_url}" target="_blank" rel="noopener">واتساب</a>
    </div>
  </div>
</div>"""

        browse_href = "/store?category=Cameras" if key == "cameras" else ("/store?category=Networking" if key == "networking" else "/store?category=Laptops&group=brand")
        browse_lbl = "📹 تصفّح جميع الكاميرات" if key == "cameras" else ("🌐 تصفّح أجهزة الشبكات" if key == "networking" else "📂 تصفّح اللابتوبات حسب الشركة")
        empty_hidden = "" if visible_count == 0 else " hidden"

        panel_html = f"""<div id="guide-panel-{key}" class="guide-panel-inline" data-guide-panel="{key}"{"" if is_act else " hidden"}>
  <div class="panel" style="border-color:var(--brand);margin-top:4px">
    <div class="row" style="justify-content:space-between;align-items:flex-start;margin-bottom:6px">
      <h2 style="margin:0">{cfg["icon"]} {html.escape(cfg["title"])}</h2>
      <a class="btn btn-outline" href="/store/guide" data-guide-close="{key}" style="padding:6px 12px;font-size:12.5px">✕ إغلاق</a>
    </div>
    <p style="margin:6px 0">{html.escape(cfg["summary"])}</p>
    <b style="font-size:14px">المواصفات الموصى بها:</b>
    <ul class="spec-list">{spec_items}</ul>
    <div class="row" style="margin-top:12px">
      <a class="btn btn-green" href="{wa_consult}" target="_blank" rel="noopener">💬 استشر فريقنا مجاناً عبر واتساب</a>
      <a class="btn btn-gray" href="{browse_href}">{browse_lbl}</a>
    </div>
  </div>
  <div class="pills" data-budget-bar="{key}">{budget_pills}</div>
  <div class="section-head" style="margin-top:8px"><h2>✨ أفضل الترشيحات المتوفرة لك (<span data-rec-count>{visible_count}</span>)</h2></div>
  <div class="grid" data-rec-grid style="margin-bottom:10px">{rec_cards}</div>
  <div class="panel" data-rec-empty{empty_hidden}>لا توجد أجهزة ضمن هذا النطاق السعري حالياً — جرّب اختيار «كل الميزانيات» أو استشرنا عبر واتساب.</div>
  <div style="text-align:center;margin:10px 0 6px">
    <a class="btn btn-outline" href="/store/guide" data-guide-close="{key}">▲ إغلاق هذا التبويب وعرض باقي الخيارات</a>
  </div>
</div>"""

        grid_items_html.append(
            f'<a class="guide-tile{" active" if is_act else ""}" href="{tile_href}" '
            f'data-guide-toggle="{key}" aria-expanded="{"true" if is_act else "false"}" aria-controls="guide-panel-{key}">'
            f'<div class="guide-tile-top">'
            f'<span class="ico">{cfg["icon"]}</span>'
            f'<b>{html.escape(cfg["title"])}</b>'
            f'<span class="muted">{html.escape(cfg["short"])}</span>'
            f'</div>'
            f'<span class="guide-cta"><span data-cta-label>{cta_label}</span>{chevron_svg}</span>'
            f'</a>'
        )
        grid_items_html.append(panel_html)

    guide_js = """<script>
(function(){
  var tiles = document.querySelectorAll('[data-guide-toggle]');
  var panels = document.querySelectorAll('[data-guide-panel]');

  function setTileState(key, open){
    var tile = document.querySelector('[data-guide-toggle="' + key + '"]');
    var panel = document.querySelector('[data-guide-panel="' + key + '"]');
    if (!tile || !panel) return;
    tile.classList.toggle('active', open);
    tile.setAttribute('aria-expanded', open ? 'true' : 'false');
    tile.setAttribute('href', open ? '/store/guide' : '/store/guide?use=' + key);
    var lbl = tile.querySelector('[data-cta-label]');
    if (lbl) lbl.textContent = open ? 'إغلاق هذا التبويب' : 'عرض المواصفات والأجهزة';
    panel.hidden = !open;
  }

  function closeAll(){
    tiles.forEach(function(t){ setTileState(t.getAttribute('data-guide-toggle'), false); });
    if (window.history && history.replaceState) {
      history.replaceState(null, '', '/store/guide');
    }
  }

  tiles.forEach(function(tile){
    tile.addEventListener('click', function(e){
      e.preventDefault();
      var key = tile.getAttribute('data-guide-toggle');
      var isOpen = tile.classList.contains('active');
      if (isOpen) {
        setTileState(key, false);
        if (window.history && history.replaceState) {
          history.replaceState(null, '', '/store/guide');
        }
        return;
      }
      tiles.forEach(function(t){ setTileState(t.getAttribute('data-guide-toggle'), false); });
      setTileState(key, true);
      if (window.history && history.replaceState) {
        history.replaceState(null, '', '/store/guide?use=' + key);
      }
      var panel = document.querySelector('[data-guide-panel="' + key + '"]');
      if (panel && panel.scrollIntoView) {
        panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
      }
    });
  });

  document.querySelectorAll('[data-guide-close]').forEach(function(btn){
    btn.addEventListener('click', function(e){
      e.preventDefault();
      var key = btn.getAttribute('data-guide-close');
      closeAll();
      var tile = document.querySelector('[data-guide-toggle="' + key + '"]');
      if (tile && tile.scrollIntoView) {
        tile.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    });
  });

  document.querySelectorAll('[data-budget-bar]').forEach(function(bar){
    var key = bar.getAttribute('data-budget-bar');
    var panel = document.querySelector('[data-guide-panel="' + key + '"]');
    if (!panel) return;
    var btns = bar.querySelectorAll('[data-guide-budget]');
    var cards = panel.querySelectorAll('[data-rec-grid] .card');
    var countEl = panel.querySelector('[data-rec-count]');
    var emptyEl = panel.querySelector('[data-rec-empty]');
    btns.forEach(function(btn){
      btn.addEventListener('click', function(){
        var bval = btn.getAttribute('data-guide-budget');
        btns.forEach(function(b){ b.classList.toggle('active', b === btn); });
        var shown = 0;
        cards.forEach(function(card){
          var price = parseFloat(card.getAttribute('data-price') || '0');
          var ok = (bval === '') || (bval === 'eco' && price <= 450) || (bval === 'mid' && price > 450 && price <= 950) || (bval === 'pro' && price > 950);
          if (ok && shown < 8) {
            card.hidden = false;
            shown++;
          } else {
            card.hidden = true;
          }
        });
        if (countEl) countEl.textContent = String(shown);
        if (emptyEl) emptyEl.hidden = shown > 0;
      });
    });
  });
})();
</script>"""

    body = f"""
<h1>🧭 مساعد اختيار الجهاز المناسب</h1>
<p class="muted" style="margin-top:0">اضغط على أي خيار لتفتح قائمته فوراً تحته، واضغط عليه مرة أخرى لإغلاقها:</p>
<div class="guide-grid">{"".join(grid_items_html)}</div>
{guide_js}
"""
    page_title = f"مساعد الاختيار: {profile['title']}" if profile else "مساعد اختيار الجهاز المناسب"
    page_desc = (
        f"اختر الجهاز الأنسب لـ {profile['title']} مع ترشيحات حقيقية من {settings.store_name}"
        if profile
        else f"اختر مجال استخدامك وسيساعدك متجر {settings.store_name} في اختيار الجهاز والمواصفات الأنسب لك"
    )
    return HTMLResponse(_layout(
        page_title,
        body,
        customer,
        cc,
        description=page_desc,
    ))


@router.post("/request-missing", include_in_schema=False)
async def store_request_missing(request: Request, requested_query: str = Form(...)):
    query_txt = requested_query.strip()[:200]
    if not query_txt:
        return _redirect("/store", error="يرجى كتابة اسم المنتج المطلوب.")
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        tg_id = customer.telegram_user_id if customer else "web-guest"
        store_tools.log_missed_demand(db, tg_id, query_txt, matched_sku="", reason="not_found")
    return _redirect("/store", ok=f"شكراً لك! تم تسجيل طلبك («{query_txt}») وسيعمل فريقنا على توفيره.")


@router.get("/item/{sku}", response_class=HTMLResponse)
async def store_item_detail(sku: str, request: Request):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        cc = _cart_count(db, customer)
        p = db.query(Product).filter(Product.sku == sku.strip().upper(), Product.is_active.is_(True)).first()
    if not p:
        return _redirect("/store", error="المنتج غير موجود أو غير متاح حالياً.")

    specs_rows = ""
    if isinstance(p.specs_json, dict) and p.specs_json:
        for k, v in p.specs_json.items():
            specs_rows += f"<tr><th>{html.escape(str(k))}</th><td>{html.escape(str(v))}</td></tr>"

    wa_url = html.escape(_whatsapp_order_url(p.name, p.sku, p.price_usd))
    if p.stock_qty > 0:
        action = (
            f'<form method="post" action="/store/cart/add" class="row">'
            f'<input type="hidden" name="sku" value="{html.escape(p.sku)}">'
            f'<input type="hidden" name="next" value="/store/item/{html.escape(p.sku)}">'
            f'<button type="submit">➕ أضف للسلة</button>'
            f'<a class="btn btn-green" href="{wa_url}" target="_blank" rel="noopener">💬 اطلب عبر واتساب</a>'
            f'<a class="btn btn-gray" href="/store/cart">عرض السلة</a></form>'
        )
    else:
        action = (
            f'<div class="row">'
            f'<span class="badge badge-out">نفد من المخزون حالياً</span>'
            f'<a class="btn btn-green" href="{wa_url}" target="_blank" rel="noopener">💬 استفسر عبر واتساب</a>'
            f'</div>'
        )

    avail_txt = (
        "غير متوفر حالياً"
        if p.stock_qty <= 0
        else ("كمية محدودة — اطلب الآن" if p.stock_qty <= 3 else "متوفر")
    )
    body = f"""
<p><a class="nav-link" href="/store">→ العودة للمنتجات</a></p>
{_alerts_html(request)}
<div class="panel">
  {_product_media_html(p.name, p.category, p.image_url, large=True, subcategory=p.subcategory or "", sku=p.sku)}
  <span class="badge">{html.escape("كاميرات مراقبة" if _is_camera_fields(p.category, p.subcategory or "", p.sku) else _CAT_LABELS.get(p.category, p.category))}</span>
  <h1 style="margin-top:8px">{html.escape(p.name)}</h1>
  <div class="muted">الماركة: {html.escape(p.brand)} | الكود: <b>{html.escape(p.sku)}</b> | الحالة: {avail_txt}</div>
  <div class="price" style="font-size:24px;margin:14px 0">{_fmt_price_html(p.price_usd)}</div>
  <p>{html.escape(p.description or 'لا يوجد وصف تفصيلي إضافي.')}</p>
  {action}
</div>
{f'<h2>المواصفات التقنية</h2><table>{specs_rows}</table>' if specs_rows else ''}
"""
    og_desc = (p.description or f"{p.name} — {p.brand} — ${float(p.price_usd):,.2f}")[:160]
    og_img = p.image_url or _resolve_product_image(p.category, "", subcategory=p.subcategory or "", sku=p.sku)
    if og_img.startswith("/static/"):
        og_img = f"{get_public_base_url()}{og_img}"
    return HTMLResponse(_layout(p.name, body, customer, cc, description=og_desc, og_image=og_img))


@router.get("/bundles", response_class=HTMLResponse)
async def store_bundles(request: Request):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        cc = _cart_count(db, customer)
        bundles = store_tools.get_bundles(db).get("bundles", [])
        offers = store_tools.get_offers(db)

    def _bundle_card(b: dict) -> str:
        items_li = "".join(
            f"<li><a class=\"nav-link\" href=\"/store/item/{html.escape(it['sku'])}\">{html.escape(it['name'])}</a> — {_fmt_price_html(it['price_usd'])}</li>"
            for it in b.get("items", [])
        )
        wa_b = html.escape(
            f"https://wa.me/{_WHATSAPP_NUMBER}?text="
            + quote(f"مرحباً {settings.store_name}، أرغب بالطلب أو الاستفسار عن:\n• {b['name']}\n• الإجمالي التقديري: ${float(b['total_usd']):,.2f}")
        )
        return f"""<div class="panel">
  <span class="badge">{"باقة كاميرات مراقبة" if b["key"].startswith("cctv") else "باقة جاهزة"}</span>
  <h2 style="margin-top:8px">{html.escape(b['name'])}</h2>
  {f'<p class="muted" style="margin-top:4px">{html.escape(b["note"])}</p>' if b.get("note") else ''}
  <ul>{items_li}</ul>
  <div class="row" style="justify-content:space-between;margin-top:10px">
    <div class="price">الإجمالي التقديري: {_fmt_price_html(b['total_usd'])}</div>
    <a class="btn btn-wa" href="{wa_b}" target="_blank" rel="noopener">اطلب عبر واتساب</a>
  </div>
</div>"""

    cam_bundles = [b for b in bundles if b["key"].startswith("cctv") and b.get("items")]
    other_bundles = [b for b in bundles if not b["key"].startswith("cctv") and b.get("items")]
    cam_b_html = "".join(_bundle_card(b) for b in cam_bundles)
    other_b_html = "".join(_bundle_card(b) for b in other_bundles)

    low_html = "".join(
        f'<div class="card"><div><h3><a href="/store/item/{html.escape(p["sku"])}">{html.escape(p["name"])}</a></h3>'
        f'<div class="muted">كمية محدودة — اطلب الآن</div></div>'
        f'<div class="price">{_fmt_price_html(p["price_usd"])}</div></div>'
        for p in (offers.get("low_stock") or [])[:6]
    )
    body = f"""
<h1>الباقات الجاهزة وعروض اليوم</h1>
{f'<div class="section-head"><h2>📹 باقات وعروض كاميرات المراقبة</h2><a class="nav-link" href="/store?category=Cameras" style="font-size:13px">عرض جميع الكاميرات</a></div>{cam_b_html}' if cam_b_html else ''}
<div class="section-head"><h2>الباقات الجاهزة الأخرى</h2></div>
{other_b_html or '<div class="panel">لا توجد باقات متاحة حالياً.</div>'}
<div class="section-head"><h2>كمية محدودة</h2></div>
<div class="grid">{low_html or '<div class="panel">لا توجد عروض نافدة حالياً.</div>'}</div>
"""
    return HTMLResponse(_layout("الباقات والعروض", body, customer, cc))


@router.get("/policies", response_class=HTMLResponse)
async def store_policies(request: Request):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        cc = _cart_count(db, customer)
        policies = db.query(Policy).order_by(Policy.topic.asc()).all()
    cards = "".join(
        f'<div class="panel"><h2 style="margin-top:0">{html.escape(p.title)}</h2><p>{html.escape(p.content)}</p></div>'
        for p in policies
    )
    body = (
        f"<h1>❓ السياسات والأسئلة الشائعة</h1>"
        f'<div class="panel" style="border-color:var(--brand)">'
        f'📞 <b>تواصل مع خدمة عملاء {html.escape(settings.store_name)}:</b> '
        f'<a class="nav-link" href="tel:777729304" dir="ltr">777729304</a> &nbsp;|&nbsp; '
        f'<a class="nav-link" href="tel:771499499" dir="ltr">771499499</a>'
        f"</div>"
        f"{cards or '<div class=\"panel\">لا توجد سياسات مسجّلة.</div>'}"
    )
    return HTMLResponse(_layout("السياسات", body, customer, cc))


@router.get("/cart", response_class=HTMLResponse)
async def store_cart(request: Request):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        if not customer:
            body = (
                "<h1>🛒 سلة المشتريات</h1>"
                '<div class="panel">لعرض سلتك وإتمام الطلب، افتح بوت تيليجرام وأرسل الأمر <b><code>/web</code></b> '
                "لتحصل على رابط دخول آمن ومباشر بحسابك (بدون كلمة سر!).</div>"
            )
            return HTMLResponse(_layout("السلة", body, None, 0))
        cart = store_tools.view_cart(db, customer)
        cc = sum(int(it["qty"]) for it in cart.get("items", []))
        saved_name = customer.full_name or ""
        saved_phone = customer.phone or ""
        saved_city = customer.city or ""

    items = cart.get("items", [])
    rows = "".join(
        f"<tr><td><a class=\"nav-link\" href=\"/store/item/{html.escape(it['sku'])}\">{html.escape(it['name'])}</a><br>"
        f"<span class=\"muted\">{html.escape(it['sku'])}</span></td>"
        f"<td>{_fmt_price_html(it['unit_price_usd'])}</td>"
        f"<td><div class=\"row\" style=\"gap:4px\">"
        f"<form method=\"post\" action=\"/store/cart/qty\"><input type=\"hidden\" name=\"sku\" value=\"{html.escape(it['sku'])}\"><input type=\"hidden\" name=\"delta\" value=\"-1\"><button type=\"submit\" class=\"btn-gray\" style=\"padding:3px 9px\">−</button></form>"
        f"<b style=\"min-width:22px;text-align:center\">{it['qty']}</b>"
        f"<form method=\"post\" action=\"/store/cart/qty\"><input type=\"hidden\" name=\"sku\" value=\"{html.escape(it['sku'])}\"><input type=\"hidden\" name=\"delta\" value=\"1\"><button type=\"submit\" style=\"padding:3px 9px\">+</button></form>"
        f"</div></td>"
        f"<td><b>{_fmt_price_html(it['subtotal_usd'])}</b></td>"
        f"<td><form method=\"post\" action=\"/store/cart/remove\">"
        f"<input type=\"hidden\" name=\"sku\" value=\"{html.escape(it['sku'])}\">"
        f"<button type=\"submit\" class=\"btn-red\">حذف</button></form></td></tr>"
        for it in items
    )
    checkout_html = (
        f"""<div class="panel">
  <h2 style="margin-top:0">✅ إتمام الطلب</h2>
  <form method="post" action="/store/checkout" style="display:grid;gap:10px;max-width:520px">
    <label>الاسم الكامل:<br><input type="text" name="customer_name" required value="{html.escape(saved_name)}" style="width:100%"></label>
    <label>رقم الهاتف:<br><input type="text" name="phone" required value="{html.escape(saved_phone)}" style="width:100%"></label>
    <label>المدينة:<br><input type="text" name="city" required value="{html.escape(saved_city)}" style="width:100%"></label>
    <label>ملاحظات (اختياري):<br><textarea name="notes" rows="2" style="width:100%"></textarea></label>
    <button type="submit" class="btn-green">تأكيد الطلب ({_fmt_price_html(cart['total_usd']).replace('<span class="muted">', '').replace('</span>', '')})</button>
  </form>
</div>"""
        if items
        else '<div class="panel">سلتك فارغة حالياً — <a class="nav-link" href="/store">تصفّح المنتجات</a>.</div>'
    )
    body = f"""
<h1>🛒 سلة المشتريات ({cc})</h1>
{_alerts_html(request)}
{f'<table><tr><th>المنتج</th><th>السعر</th><th>الكمية</th><th>الإجمالي</th><th>إجراء</th></tr>{rows}</table>' if items else ''}
{checkout_html}
"""
    return HTMLResponse(_layout("السلة", body, customer, cc))


@router.post("/cart/add", include_in_schema=False)
async def store_cart_add(
    request: Request,
    sku: str = Form(...),
    qty: int = Form(1),
    next: str = Form("/store/cart"),
):
    safe_next = next if next.startswith("/store") else "/store/cart"
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        if not customer:
            return _redirect("/store", error="أرسل /web في بوت تيليجرام للدخول بحسابك وإضافة المنتجات للسلة.")
        res = store_tools.add_to_cart(db, customer, sku, max(1, qty))
    if not res.get("ok"):
        return _redirect(safe_next, error=res.get("error", "تعذرت الإضافة للسلة."))
    return _redirect(safe_next, ok=f"تمت إضافة {sku} إلى سلتك.")


@router.post("/cart/qty", include_in_schema=False)
async def store_cart_qty(request: Request, sku: str = Form(...), delta: int = Form(...)):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        if not customer:
            return _redirect("/store", error="يرجى تسجيل الدخول عبر /web في تيليجرام.")
        if delta > 0:
            res = store_tools.add_to_cart(db, customer, sku, 1)
            if not res.get("ok"):
                return _redirect("/store/cart", error=res.get("error", "تعذر تحديث الكمية."))
        elif delta < 0:
            from app.db.models import CartItem

            item = (
                db.query(CartItem)
                .join(Product, CartItem.product_id == Product.id)
                .filter(CartItem.customer_id == customer.id, Product.sku == sku.strip().upper())
                .first()
            )
            if item:
                if item.qty <= 1:
                    db.delete(item)
                else:
                    item.qty -= 1
                db.commit()
    return _redirect("/store/cart")


@router.post("/cart/remove", include_in_schema=False)
async def store_cart_remove(request: Request, sku: str = Form(...)):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        if not customer:
            return _redirect("/store", error="يرجى تسجيل الدخول عبر /web في تيليجرام.")
        store_tools.remove_from_cart(db, customer, sku)
    return _redirect("/store/cart", ok=f"تم حذف {sku} من سلتك.")


@router.post("/checkout", include_in_schema=False)
async def store_checkout(
    request: Request,
    customer_name: str = Form(...),
    phone: str = Form(...),
    city: str = Form(...),
    notes: str = Form(""),
):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        if not customer:
            return _redirect("/store", error="يرجى تسجيل الدخول عبر /web في تيليجرام.")
        res = store_tools.create_order_from_cart(
            db, customer, customer_name.strip(), phone.strip(), city.strip(), notes.strip()
        )
        tg_id = customer.telegram_user_id

    if not res.get("ok"):
        return _redirect("/store/cart", error=res.get("error", "تعذر إنشاء الطلب."))

    # Notify customer & admin on Telegram (best effort; never fails checkout)
    from app.main import tg_app

    if tg_app is not None:
        order_code = res["order_code"]
        items_txt = "\n".join(
            f"• {it['name']} ({it['sku']}) × {it['qty']} = ${it.get('subtotal_usd', it.get('unit_price_usd', 0) * it['qty'])}"
            for it in res.get("items", [])
        )
        try:
            await tg_app.bot.send_message(
                chat_id=tg_id,
                text=(
                    f"🧾 تم استلام طلبك من الموقع بنجاح!\n"
                    f"رقم الطلب: {order_code}\n"
                    f"الإجمالي: ${res['total_usd']}\n\n{items_txt}\n\n"
                    "يمكنك تتبع طلبك في أي وقت من /orders أو من صفحة طلباتي في الموقع."
                ),
            )
        except Exception as exc:
            logger.warning("Storefront: failed customer receipt for %s: %s", order_code, exc)
        if settings.admin_chat_id:
            try:
                admin_kb = InlineKeyboardMarkup([
                    [
                        InlineKeyboardButton("✅ تأكيد", callback_data=f"ord:{order_code}:confirmed"),
                        InlineKeyboardButton("🚚 تم الشحن", callback_data=f"ord:{order_code}:shipped"),
                        InlineKeyboardButton("📬 تم التوصيل", callback_data=f"ord:{order_code}:delivered"),
                        InlineKeyboardButton("❌ إلغاء", callback_data=f"ord:{order_code}:cancelled"),
                    ]
                ])
                await tg_app.bot.send_message(
                    chat_id=settings.admin_chat_id,
                    text=(
                        f"🌐 طلب جديد من الموقع: {order_code}\n"
                        f"العميل: {res['customer_name']}\n"
                        f"الهاتف: {res['phone']}\n"
                        f"المدينة: {res['city']}\n"
                        f"الإجمالي: ${res['total_usd']}\n{items_txt}"
                    ),
                    reply_markup=admin_kb,
                )
            except Exception as exc:
                logger.warning("Storefront: failed admin notify for %s: %s", order_code, exc)

    return _redirect("/store/orders", ok=f"تم استلام طلبك بنجاح! رقم الطلب: {res['order_code']}")


@router.get("/orders", response_class=HTMLResponse)
async def store_orders(request: Request):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        if not customer:
            body = (
                "<h1>📦 طلباتي</h1>"
                '<div class="panel">لعرض طلباتك وتتبعها، افتح بوت تيليجرام وأرسل الأمر <b><code>/web</code></b> '
                "لتحصل على رابط دخول آمن ومباشر بحسابك.</div>"
            )
            return HTMLResponse(_layout("طلباتي", body, None, 0))
        cc = _cart_count(db, customer)
        orders = store_tools.list_customer_orders(db, customer, limit=25).get("orders", [])
        details = [
            store_tools.get_order_tracking(db, o["order_code"], customer=customer)
            for o in orders
        ]

    cards = ""
    for d in details:
        if not d.get("ok"):
            continue
        code = html.escape(d["order_code"])
        timeline = "".join(
            f"<li><span class=\"muted\">{html.escape((ev.get('at') or '')[:16].replace('T', ' '))}</span> — {html.escape(ev['status_ar'])}</li>"
            for ev in (d.get("timeline") or [])
        )
        rate_html = ""
        if d.get("status") == "delivered":
            rate_html = (
                f'<form method="post" action="/store/orders/{code}/rate" class="row" style="margin-top:10px">'
                f'<span class="muted">قيّم تجربتك:</span>'
                + "".join(
                    f'<button type="submit" name="rating" value="{s}" style="background:#f59e0b;padding:4px 9px">{s}⭐</button>'
                    for s in range(1, 6)
                )
                + "</form>"
            )
        cards += f"""<div class="panel">
  <div class="row" style="justify-content:space-between">
    <b>طلب <code>{code}</code></b>
    <span class="badge">{html.escape(d['status_ar'])}</span>
  </div>
  <div class="muted" style="margin:4px 0">الإجمالي: <b>{_fmt_price_html(d['total_usd'])}</b></div>
  <ul>{timeline}</ul>
  {rate_html}
</div>"""

    body = f"""
<h1>📦 طلباتي ({len(orders)})</h1>
{_alerts_html(request)}
{cards or '<div class="panel">لا توجد طلبات مسجّلة حتى الآن — <a class="nav-link" href="/store">ابدأ التسوق</a>.</div>'}
"""
    return HTMLResponse(_layout("طلباتي", body, customer, cc))


@router.post("/orders/{order_code}/rate", include_in_schema=False)
async def store_rate_order(order_code: str, request: Request, rating: int = Form(...)):
    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        if not customer:
            return _redirect("/store", error="يرجى تسجيل الدخول عبر /web في تيليجرام.")
        res = store_tools.submit_order_feedback(db, customer, order_code, rating)
    if not res.get("ok"):
        return _redirect("/store/orders", error=res.get("error", "تعذر حفظ التقييم."))
    return _redirect("/store/orders", ok=f"شكراً جزيلاً! تم تسجيل تقييمك ({rating}/5) للطلب {order_code}.")
