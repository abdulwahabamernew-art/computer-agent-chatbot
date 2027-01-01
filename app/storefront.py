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
    "Laptops": "💻 لابتوبات",
    "Components": "🧩 قطع تجميع",
    "Monitors": "🖥 شاشات",
    "Networking": "🌐 شبكات",
    "Cameras": "📹 كاميرات مراقبة",
    "Cable": "🔌 كابلات وسويتشات",
    "Accessories": "🎧 إكسسوارات",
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


def _resolve_product_image(category: str, image_url: str | None) -> str:
    return _safe_image_url(image_url) or _CAT_DEFAULT_IMAGES.get(category, "")


def _product_media_html(name: str, category: str, image_url: str | None, large: bool = False) -> str:
    icon = _CAT_ICONS.get(category, "📦")
    resolved = _resolve_product_image(category, image_url)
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
    --brand:#c81e1e; --brand-dark:#991b1b; --price:#fca5a5; --link:#e5e7eb; --link-hover:#ff6b6b;
    --bg:#0f1115; --card:#181b22; --surface:#222630; --header:#0a0b0e;
    --ink:#f8fafc; --muted:#b0b8c4; --line:#2d323e; --input-bg:#14171d;
    --badge-bg:#2a1719; --badge-ink:#f8c1c1;
    --ok-bg:#11291d; --ok-ink:#86efac;
    --low-bg:#2e220d; --low-ink:#fde68a;
    --out-bg:#2e1417; --out-ink:#fca5a5;
    --th-bg:#222630; --media-bg:#f3f4f6;
    --pill-bg:#181b22; --trust-bg:#13161c; --nav-ink:#e2e8f0;
    --shadow:0 4px 16px rgba(0,0,0,.38);
  }}
  [data-theme="light"] {{
    --brand:#c81e1e; --brand-dark:#991b1b; --price:#b91c1c; --link:#1e293b; --link-hover:#c81e1e;
    --bg:#f5f6f8; --card:#ffffff; --surface:#f1f3f6; --header:#ffffff;
    --ink:#111827; --muted:#4b5563; --line:#e2e5ec; --input-bg:#ffffff;
    --badge-bg:#fee2e2; --badge-ink:#991b1b;
    --ok-bg:#e7f8ec; --ok-ink:#14632e;
    --low-bg:#fff4e0; --low-ink:#9a5b00;
    --out-bg:#ffe9e9; --out-ink:#991b1b;
    --th-bg:#f3f4f6; --media-bg:#f8f9fb;
    --pill-bg:#ffffff; --trust-bg:#fafafa; --nav-ink:#374151;
    --shadow:0 2px 6px rgba(16,24,40,.06);
  }}
  [data-theme="dark"] {{
    --brand:#2563eb; --brand-dark:#1d4ed8; --price:#93c5fd; --link:#e2e8f0; --link-hover:#60a5fa;
    --bg:#0b1220; --card:#121b2e; --surface:#18233a; --header:#090f1c;
    --ink:#f8fafc; --muted:#a3b1c6; --line:#24324d; --input-bg:#0f172a;
    --badge-bg:#172a4f; --badge-ink:#bfdbfe;
    --ok-bg:#0d2b20; --ok-ink:#86efac;
    --low-bg:#2e240c; --low-ink:#fde68a;
    --out-bg:#31141a; --out-ink:#fca5a5;
    --th-bg:#18233a; --media-bg:#f1f5f9;
    --pill-bg:#121b2e; --trust-bg:#0e1729; --nav-ink:#cbd5e1;
    --shadow:0 4px 16px rgba(0,0,0,.35);
  }}
  * {{ box-sizing:border-box; }}
  body {{ font-family: system-ui, "Segoe UI", Tahoma, sans-serif; background:var(--bg); color:var(--ink); margin:0; line-height:1.5; transition:background .15s, color .15s; }}
  header {{ background:var(--header); border-bottom:1px solid var(--line); position:sticky; top:0; z-index:20; }}
  .topbar {{ max-width:1180px; margin:0 auto; padding:10px 16px; display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; }}
  .logo {{ display:flex; align-items:center; gap:10px; font-size:18px; font-weight:800; color:var(--ink); text-decoration:none; line-height:1.15; }}
  .logo img {{ width:42px; height:42px; border-radius:10px; object-fit:cover; background:#000; border:1px solid var(--line); }}
  .logo small {{ display:block; font-size:11px; font-weight:500; color:var(--muted); }}
  nav {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
  .nav-link {{ color:var(--link); text-decoration:none; font-weight:600; font-size:14px; white-space:nowrap; transition:color .12s; }}
  .nav-link:hover {{ color:var(--link-hover); text-decoration:none; }}
  .theme-switch {{ display:flex; align-items:center; gap:3px; background:var(--surface); border:1px solid var(--line); border-radius:999px; padding:2px; }}
  .theme-btn {{ background:transparent; border:0; border-radius:999px; width:28px; height:28px; padding:0; display:flex; align-items:center; justify-content:center; cursor:pointer; font-size:14px; opacity:.65; }}
  .theme-btn:hover {{ background:var(--card); opacity:1; }}
  .theme-btn.active {{ background:var(--brand); opacity:1; }}
  .user-pill {{ background:var(--badge-bg); color:var(--badge-ink); padding:3px 10px; border-radius:999px; font-size:12px; font-weight:600; }}
  .guest-pill {{ background:var(--surface); color:var(--muted); padding:3px 10px; border-radius:999px; font-size:12px; border:1px solid var(--line); }}
  .wrap {{ max-width:1180px; margin:0 auto; padding:18px 18px 40px; }}
  h1 {{ font-size:24px; margin:4px 0 12px; }}
  h2 {{ font-size:18px; margin:20px 0 10px; }}
  .panel {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:16px 18px; margin-bottom:16px; box-shadow:var(--shadow); }}
  .grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(250px, 1fr)); gap:14px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:14px; padding:15px; display:flex; flex-direction:column; justify-content:space-between; gap:10px; box-shadow:var(--shadow); }}
  .prod-media {{ height:150px; border-radius:10px; overflow:hidden; background:var(--media-bg); display:flex; align-items:center; justify-content:center; margin-bottom:10px; border:1px solid var(--line); }}
  .prod-media img {{ width:100%; height:100%; object-fit:contain; padding:6px; }}
  .item-hero-media {{ height:260px; max-width:380px; border-radius:14px; overflow:hidden; background:var(--media-bg); display:flex; align-items:center; justify-content:center; border:1px solid var(--line); margin-bottom:14px; }}
  .item-hero-media img {{ width:100%; height:100%; object-fit:contain; padding:10px; }}
  .media-fallback {{ width:100%; height:100%; display:flex; align-items:center; justify-content:center; font-size:46px; background:var(--media-bg); }}
  .item-hero-media .media-fallback {{ font-size:80px; }}
  .card h3 {{ font-size:16px; margin:0 0 4px; }}
  .card h3 a {{ color:var(--ink); text-decoration:none; }}
  .card h3 a:hover {{ color:var(--link-hover); }}
  .price {{ font-size:18px; font-weight:800; color:var(--ink); }}
  .muted {{ color:var(--muted); font-size:12px; }}
  .badge {{ display:inline-block; background:var(--badge-bg); color:var(--badge-ink); padding:2px 9px; border-radius:999px; font-size:12px; font-weight:600; }}
  .badge-ok {{ background:var(--ok-bg); color:var(--ok-ink); }}
  .badge-low {{ background:var(--low-bg); color:var(--low-ink); }}
  .badge-out {{ background:var(--out-bg); color:var(--out-ink); }}
  .pills {{ display:flex; flex-wrap:wrap; gap:8px; margin:12px 0 18px; }}
  .pill {{ padding:6px 12px; border-radius:999px; border:1px solid var(--line); background:var(--pill-bg); color:var(--ink); text-decoration:none; font-size:13px; font-weight:600; }}
  .pill.active {{ background:var(--brand); color:#fff; border-color:var(--brand); }}
  button, .btn {{ display:inline-block; background:var(--brand); color:#fff; border:0; border-radius:9px; padding:8px 14px; font-size:13px; font-weight:700; cursor:pointer; text-decoration:none; text-align:center; }}
  button:hover, .btn:hover {{ background:var(--brand-dark); }}
  button:disabled {{ background:#3f4654; color:#9aa4b2; cursor:not-allowed; }}
  .btn-gray {{ background:#475467; }}
  .btn-green {{ background:#15803d; }}
  .btn-green:hover {{ background:#166534; }}
  .btn-red {{ background:#b91c1c; }}
  input[type=text], input[type=search], select, textarea {{ padding:8px 10px; border:1px solid var(--line); border-radius:9px; font-family:inherit; font-size:14px; background:var(--input-bg); color:var(--ink); }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border-radius:12px; overflow:hidden; border:1px solid var(--line); margin-bottom:18px; }}
  th, td {{ padding:10px 12px; border-bottom:1px solid var(--line); text-align:right; font-size:14px; vertical-align:top; }}
  th {{ background:var(--th-bg); }}
  .alert {{ padding:10px 14px; border-radius:10px; margin-bottom:14px; font-size:14px; }}
  .alert.ok {{ background:var(--ok-bg); color:var(--ok-ink); }}
  .alert.err {{ background:var(--out-bg); color:var(--out-ink); }}
  .row {{ display:flex; flex-wrap:wrap; gap:8px; align-items:center; }}
  .fab-wrap {{ position:fixed; left:14px; bottom:18px; display:flex; flex-direction:column; gap:8px; z-index:30; }}
  .fab {{ width:44px; height:44px; display:flex; align-items:center; justify-content:center; border-radius:999px; color:#fff; text-decoration:none; font-size:20px; box-shadow:0 4px 12px rgba(0,0,0,.35); }}
  .fab-wa {{ background:#16a34a; }}
  .fab-tg {{ background:#229ed9; }}
  .trust-bar {{ display:flex; flex-wrap:wrap; justify-content:center; gap:18px; background:var(--trust-bg); border-bottom:1px solid var(--line); padding:8px 14px; font-size:12px; font-weight:600; color:var(--nav-ink); }}
  .card-actions {{ display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-top:8px; }}
  .card-actions form {{ margin:0; }}
  .card-actions button, .card-actions .btn {{ width:100%; padding:8px 6px; font-size:12.5px; }}
  .pager {{ display:flex; flex-wrap:wrap; justify-content:center; align-items:center; gap:8px; margin:22px 0 8px; }}
  .pager a, .pager span {{ padding:7px 14px; border-radius:10px; border:1px solid var(--line); background:var(--card); color:var(--ink); text-decoration:none; font-size:13px; font-weight:700; }}
  .pager span.cur {{ background:var(--brand); color:#fff; border-color:var(--brand); }}
  .mini-grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(220px, 1fr)); gap:10px; margin-bottom:16px; }}
  .mini-card {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:12px; display:flex; flex-direction:column; justify-content:space-between; gap:6px; box-shadow:var(--shadow); }}
  .mini-media {{ height:105px; border-radius:8px; overflow:hidden; background:var(--media-bg); display:flex; align-items:center; justify-content:center; margin-bottom:4px; }}
  .mini-media img {{ width:100%; height:100%; object-fit:contain; }}
  .section-head {{ display:flex; justify-content:space-between; align-items:center; margin:18px 0 8px; }}
  .section-head h2 {{ margin:0; }}
  .mobile-nav {{ display:none; position:fixed; bottom:0; left:0; right:0; background:var(--header); border-top:1px solid var(--line); z-index:40; justify-content:space-around; padding:6px 4px calc(6px + env(safe-area-inset-bottom)); box-shadow:0 -2px 12px rgba(0,0,0,.2); }}
  .mobile-nav a {{ display:flex; flex-direction:column; align-items:center; gap:2px; font-size:11px; font-weight:700; color:var(--nav-ink); text-decoration:none; padding:2px 8px; }}
  .mobile-nav a.active {{ color:var(--link-hover); }}
  .guide-grid {{ display:grid; grid-template-columns:repeat(auto-fill, minmax(210px, 1fr)); gap:10px; margin:14px 0 20px; }}
  .guide-tile {{ display:block; background:var(--card); border:1px solid var(--line); border-radius:12px; padding:14px; text-decoration:none; color:var(--ink); transition:border-color .15s, transform .12s; box-shadow:var(--shadow); }}
  .guide-tile:hover {{ border-color:var(--brand); transform:translateY(-2px); }}
  .guide-tile.active {{ border-color:var(--brand); background:var(--badge-bg); }}
  .guide-panel-inline {{ grid-column:1 / -1; scroll-margin-top:84px; }}
  .guide-tile .ico {{ font-size:26px; display:block; margin-bottom:6px; }}
  .guide-tile b {{ font-size:14.5px; display:block; margin-bottom:3px; }}
  .spec-list {{ margin:8px 0 0; padding-right:18px; }}
  .spec-list li {{ margin-bottom:5px; font-size:14px; }}
  .cta-guide {{ display:flex; flex-wrap:wrap; align-items:center; justify-content:space-between; gap:10px; background:var(--badge-bg); border:1px solid var(--brand); border-radius:12px; padding:10px 14px; margin:10px 0 14px; }}
  footer {{ margin-top:34px; padding:16px 0 24px; border-top:1px solid var(--line); text-align:center; color:var(--muted); font-size:13px; }}
  footer strong {{ color:var(--ink); }}
  @media (max-width: 720px) {{
    .desktop-nav {{ display:none !important; }}
    .mobile-nav {{ display:flex; }}
    .guest-pill {{ display:none; }}
    .wrap {{ padding:14px 12px 92px; }}
    .mini-grid {{ display:flex; overflow-x:auto; scroll-snap-type:x mandatory; gap:10px; padding-bottom:6px; -webkit-overflow-scrolling:touch; }}
    .mini-card {{ min-width:190px; max-width:190px; scroll-snap-align:start; flex:0 0 auto; }}
    .pills {{ flex-wrap:nowrap; overflow-x:auto; padding-bottom:4px; -webkit-overflow-scrolling:touch; }}
    .pill {{ flex:0 0 auto; white-space:nowrap; }}
    .fab-wrap {{ bottom:74px; left:12px; }}
    .grid {{ grid-template-columns:repeat(2, minmax(0, 1fr)); gap:10px; }}
    .card {{ padding:10px; }}
    .prod-media {{ height:115px; }}
    .card h3 {{ font-size:13.5px; }}
    .price {{ font-size:15px; }}
  }}
</style>
</head>
<body>
<header><div class="topbar">
  <a class="logo" href="/store"><img src="/static/images/logo.jpg" alt="{html.escape(settings.store_name)}"><span>{html.escape(settings.store_name)}<small>لخدمات الكمبيوتر وأنظمة الحماية</small></span></a>
  <nav>
    <span class="desktop-nav" style="display:flex;gap:12px;align-items:center">
      <a class="nav-link" href="/store">المنتجات</a>
      <a class="nav-link" href="/store/guide">🧭 اختر جهازك</a>
      <a class="nav-link" href="/store/bundles">🎁 الباقات</a>
      <a class="nav-link" href="/store/policies">❓ السياسات</a>
      <a class="nav-link" href="/store/cart">🛒 سلتي{cart_badge}</a>
      <a class="nav-link" href="/store/orders">📦 طلباتي</a>
    </span>
    {user_html}
    <div class="theme-switch" role="group" aria-label="تغيير المظهر">
      <button type="button" class="theme-btn" data-set-theme="crimson" title="داكن أحمر">🔴</button>
      <button type="button" class="theme-btn" data-set-theme="light" title="فاتح">☀️</button>
      <button type="button" class="theme-btn" data-set-theme="dark" title="داكن أزرق">🌙</button>
    </div>
  </nav>
</div></header>
<div class="trust-bar">
  <span>🚚 توصيل سريع</span>
  <span>💳 دفع مرن</span>
  <span>🛠 دعم فني مباشر</span>
</div>
<div class="wrap">
{body}
<footer>
  <div style="margin-bottom:6px">📞 خدمة العملاء: <a class="nav-link" href="tel:777729304" dir="ltr">777729304</a> &nbsp;|&nbsp; <a class="nav-link" href="tel:771499499" dir="ltr">771499499</a></div>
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


def _laptop_group_key(p: Product) -> str:
    """Group Lenovo ThinkPads into their own dedicated series section."""
    if p.category == "Laptops" and (p.brand or "").strip().lower() == "lenovo" and "thinkpad" in (p.name or "").lower():
        return "Lenovo ThinkPad"
    return (p.brand or "").strip() or "أخرى"


def _render_product_card(p: Product) -> str:
    if p.stock_qty <= 0:
        stock_badge = '<span class="badge badge-out">غير متوفر حالياً</span>'
        add_btn = '<button disabled>غير متوفر</button>'
    elif p.stock_qty <= 3:
        stock_badge = '<span class="badge badge-low">كمية محدودة</span>'
        add_btn = (
            f'<form method="post" action="/store/cart/add">'
            f'<input type="hidden" name="sku" value="{html.escape(p.sku)}">'
            f'<button type="submit">➕ أضف للسلة</button></form>'
        )
    else:
        stock_badge = '<span class="badge badge-ok">متوفر</span>'
        add_btn = (
            f'<form method="post" action="/store/cart/add">'
            f'<input type="hidden" name="sku" value="{html.escape(p.sku)}">'
            f'<button type="submit">➕ أضف للسلة</button></form>'
        )
    sku_esc = html.escape(p.sku)
    wa_url = html.escape(_whatsapp_order_url(p.name, p.sku, p.price_usd))
    return f"""<div class="card">
  <div>
    <a href="/store/item/{sku_esc}" style="text-decoration:none">{_product_media_html(p.name, p.category, p.image_url)}</a>
    <div class="row" style="justify-content:space-between;margin-bottom:6px">
      <span class="badge">{html.escape(_CAT_LABELS.get(p.category, p.category))}</span>
      {stock_badge}
    </div>
    <h3><a href="/store/item/{sku_esc}">{html.escape(p.name)}</a></h3>
    <div class="muted">{html.escape(p.brand)} • كود: {sku_esc}</div>
  </div>
  <div>
    <div class="price">{_fmt_price_html(p.price_usd)}</div>
    <div class="card-actions">
      {add_btn}
      <a class="btn btn-green" href="{wa_url}" target="_blank" rel="noopener">💬 واتساب</a>
    </div>
  </div>
</div>"""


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
        all_cats = sorted({
            r[0] for r in db.query(Product.category).filter(Product.is_active.is_(True)).distinct().all() if r[0]
        })
        cat_q = db.query(Product).filter(Product.is_active.is_(True))
        if category:
            cat_q = cat_q.filter(Product.category == category)
        cat_products = cat_q.all()

        brand_counts: dict[str, int] = {}
        thinkpad_count = 0
        for p in cat_products:
            b = (p.brand or "").strip()
            if b:
                brand_counts[b] = brand_counts.get(b, 0) + 1
            if p.category == "Laptops" and b.lower() == "lenovo" and "thinkpad" in (p.name or "").lower():
                thinkpad_count += 1

        products = cat_products
        if brand:
            if brand == "Lenovo ThinkPad":
                products = [p for p in products if (p.brand or "").strip().lower() == "lenovo" and "thinkpad" in (p.name or "").lower()]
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
            products.sort(key=lambda p: (-p.stock_qty, p.category, p.name))

        total_products = len(products)
        group_mode = group == "brand"
        total_pages = 1 if group_mode else max(1, (total_products + _STORE_PAGE_SIZE - 1) // _STORE_PAGE_SIZE)
        page = max(1, min(page, total_pages))
        show_showcase = not q.strip() and not category and not brand and not group_mode and not in_stock and not sort and page == 1
        if show_showcase:
            by_sku = {p.sku: p for p in products}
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
            bundles_preview = []
            for key, b in list(store_tools.BUNDLES.items())[:3]:
                b_items = [store_tools.serialize_product(by_sku[s]) for s in b["skus"] if s in by_sku]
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
    pills = f'<a class="pill{" active" if not category else ""}" href="/store{("?sort=" + quote(sort)) if sort else ""}">الكل</a>'
    for c in all_cats:
        lbl = _CAT_LABELS.get(c, c)
        extra_grp = "&group=brand" if (c == "Laptops" and group_mode) else ""
        pills += f'<a class="pill{" active" if c == category else ""}" href="/store?category={quote(c)}{sort_qs}{extra_grp}">{html.escape(lbl)}</a>'

    brand_pills_html = ""
    if category or thinkpad_count > 0:
        cat_qs = f"category={quote(category)}&" if category else ""
        b_pills = [
            f'<a class="pill{" active" if not brand and not group_mode else ""}" href="/store?{cat_qs.rstrip("&")}">كل الشركات</a>'
        ]
        if thinkpad_count > 0:
            b_pills.append(
                f'<a class="pill{" active" if brand == "Lenovo ThinkPad" else ""}" '
                f'href="/store?{cat_qs}brand={quote("Lenovo ThinkPad")}{sort_qs}">⭐ Lenovo ThinkPad ({thinkpad_count})</a>'
            )
        for bname, cnt in sorted(brand_counts.items(), key=lambda x: (-x[1], x[0])):
            b_pills.append(
                f'<a class="pill{" active" if brand == bname else ""}" '
                f'href="/store?{cat_qs}brand={quote(bname)}{sort_qs}">{html.escape(bname)} ({cnt})</a>'
            )
        b_pills.append(
            f'<a class="pill{" active" if group_mode else ""}" '
            f'href="/store?{cat_qs}group=brand{sort_qs}">📂 عرض مجمّع حسب الشركة</a>'
        )
        brand_pills_html = f'<div class="pills" style="margin-top:-8px">{"".join(b_pills)}</div>'

    if group_mode:
        grouped: dict[str, list[Product]] = {}
        for p in page_products:
            grouped.setdefault(_laptop_group_key(p), []).append(p)
        order_keys = sorted(
            grouped.keys(),
            key=lambda k: (0 if k == "Lenovo ThinkPad" else (1 if k == "Lenovo" else 2), -len(grouped[k]), k),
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
        if best_sellers:
            bs_cards = "".join(
                f'<div class="mini-card"><div>'
                f'<a href="/store/item/{html.escape(p["sku"])}"><div class="mini-media"><img src="{html.escape(_resolve_product_image(p["category"], p.get("image_url")))}" alt="{html.escape(p["name"])}" loading="lazy"></div></a>'
                f'<span class="badge">⭐ الأكثر مبيعاً</span>'
                f'<div style="font-weight:700;margin-top:6px"><a class="nav-link" style="color:var(--ink)" href="/store/item/{html.escape(p["sku"])}">{html.escape(p["name"][:44])}</a></div>'
                f'<div class="muted">{html.escape(p["brand"])}</div></div>'
                f'<div class="row" style="justify-content:space-between;margin-top:4px"><b style="color:var(--ink)">{_fmt_price_html(p["price_usd"])}</b>'
                f'<a class="nav-link" href="/store/item/{html.escape(p["sku"])}" style="font-size:12px">عرض ←</a></div></div>'
                for p in best_sellers
            )
            showcase_html += f'<div class="section-head"><h2>🏆 الأكثر مبيعاً</h2></div><div class="mini-grid">{bs_cards}</div>'

        if low_offers:
            of_cards = "".join(
                f'<div class="mini-card"><div>'
                f'<a href="/store/item/{html.escape(p["sku"])}"><div class="mini-media"><img src="{html.escape(_resolve_product_image(p["category"], p.get("image_url")))}" alt="{html.escape(p["name"])}" loading="lazy"></div></a>'
                f'<span class="badge badge-low">🔥 كمية محدودة</span>'
                f'<div style="font-weight:700;margin-top:6px"><a class="nav-link" style="color:var(--ink)" href="/store/item/{html.escape(p["sku"])}">{html.escape(p["name"][:44])}</a></div>'
                f'<div class="muted">اطلب الآن قبل النفاد</div></div>'
                f'<div class="row" style="justify-content:space-between;margin-top:4px"><b style="color:var(--ink)">{_fmt_price_html(p["price_usd"])}</b>'
                f'<a class="nav-link" href="/store/item/{html.escape(p["sku"])}" style="font-size:12px">عرض ←</a></div></div>'
                for p in low_offers
            )
            showcase_html += f'<div class="section-head"><h2>🔥 عروض مقترحة (كمية محدودة)</h2><a class="nav-link" href="/store/bundles">كل العروض ←</a></div><div class="mini-grid">{of_cards}</div>'

        if bundles_preview:
            bd_cards = "".join(
                f'<div class="mini-card" style="border-color:var(--brand)"><div><span class="badge">🎁 باقة جاهزة</span>'
                f'<div style="font-weight:800;margin-top:6px">{html.escape(b["name"])}</div>'
                f'<div class="muted">{html.escape(b.get("note", ""))}</div></div>'
                f'<div class="row" style="justify-content:space-between;margin-top:4px"><b style="color:var(--ink)">{_fmt_price_html(b["total_usd"])}</b>'
                f'<a class="nav-link" href="/store/bundles" style="font-size:12px">التفاصيل ←</a></div></div>'
                for b in bundles_preview
            )
            showcase_html += f'<div class="section-head"><h2>🎁 باقات جاهزة مقترحة</h2><a class="nav-link" href="/store/bundles">عرض الكل ←</a></div><div class="mini-grid">{bd_cards}</div>'

    missing_box = """
<div class="panel" style="margin-top:26px;border-color:var(--brand)">
  <h2 style="margin-top:0">🔎 لم تجد المنتج الذي تبحث عنه؟</h2>
  <p class="muted" style="margin-top:0">اكتب اسم الجهاز أو القطعة التي تريدها وسنعمل على توفيرها لك والتواصل معك!</p>
  <form method="post" action="/store/request-missing" class="row">
    <input type="text" name="requested_query" required maxlength="200" placeholder="مثال: كرت شاشة RTX 4070 أو ماوس معيّن..." style="flex:1;min-width:220px">
    <button type="submit">إرسال الطلب للمتجر</button>
  </form>
</div>"""

    guide_cta = (
        '<div class="cta-guide">'
        '<div><b>🧭 محتار أي جهاز يناسب شغلك أو دراستك؟</b> <span class="muted">هندسة، ذكاء اصطناعي، ألعاب، تصميم، محلات، شبكات أو كاميرات!</span></div>'
        '<a class="btn" href="/store/guide">افتح مساعد اختيار الجهاز ←</a>'
        '</div>'
    )
    heading_title = f"{html.escape(brand)}" if brand else (html.escape(_CAT_LABELS.get(category, category)) if category else "📦 جميع المنتجات")
    page_note = "" if group_mode else f'<span class="muted">صفحة {page} من {total_pages}</span>'
    body = f"""
{_alerts_html(request)}
<form method="get" action="/store" class="row" style="margin:6px 0 8px">
  <input type="search" name="q" value="{html.escape(q)}" placeholder="ابحث عن لابتوب، ThinkPad، راوتر، كاميرا، أو كود SKU..." style="flex:1;min-width:200px">
  {'<input type="hidden" name="category" value="' + html.escape(category) + '">' if category else ''}
  {'<input type="hidden" name="brand" value="' + html.escape(brand) + '">' if brand else ''}
  <select name="sort" aria-label="الترتيب">
    <option value=""{' selected' if not sort else ''}>الترتيب: الافتراضي</option>
    <option value="price_asc"{' selected' if sort == 'price_asc' else ''}>الأقل سعراً</option>
    <option value="price_desc"{' selected' if sort == 'price_desc' else ''}>الأعلى سعراً</option>
    <option value="newest"{' selected' if sort == 'newest' else ''}>الأحدث</option>
  </select>
  <label style="font-size:13px"><input type="checkbox" name="in_stock" value="1"{' checked' if in_stock else ''}> المتوفر فقط</label>
  <button type="submit">تطبيق</button>
</form>
<div class="pills">{pills}</div>
{brand_pills_html}
{guide_cta if show_showcase or category == 'Laptops' else ''}
{showcase_html}
<div class="section-head"><h2>{heading_title} ({total_products})</h2>{page_note}</div>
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
        "keywords": ("workstation", "p15", "legion", "tuf", "loq", "rtx", "i7", "ryzen 7", "probook 460", "x1 carbon", "5420"),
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
        "keywords": ("gaming", "legion", "tuf", "loq", "cyborg", "pavilion gaming", "rtx"),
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
        "keywords": ("p15", "workstation", "x1 carbon", "legion", "tuf", "loq", "lat7430", "7430", "cyborg", "2-in-1"),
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
async def store_guide(request: Request, use: str = "ai_eng", budget: str = ""):
    if use not in GUIDE_PROFILES:
        use = "ai_eng"
    profile = GUIDE_PROFILES[use]

    with SessionLocal() as db:
        customer = _get_current_customer(request, db)
        cc = _cart_count(db, customer)
        all_active = db.query(Product).filter(Product.is_active.is_(True), Product.stock_qty > 0).all()

    candidates = [p for p in all_active if p.category in profile["categories"] or _score_product_for_profile(p, profile) >= 8]
    if budget == "eco":
        candidates = [p for p in candidates if float(p.price_usd) <= 450]
    elif budget == "mid":
        candidates = [p for p in candidates if 450 < float(p.price_usd) <= 950]
    elif budget == "pro":
        candidates = [p for p in candidates if float(p.price_usd) > 950]

    candidates.sort(key=lambda p: (-_score_product_for_profile(p, profile), float(p.price_usd)))
    recs = candidates[:8]

    spec_items = "".join(f"<li>{html.escape(s)}</li>" for s in profile["specs"])
    wa_consult = html.escape(
        f"https://wa.me/{_WHATSAPP_NUMBER}?text=" + quote(f"مرحباً {settings.store_name}، أريد استشارة لاختيار جهاز مناسب لـ: {profile['title']}")
    )

    budget_pills = "".join(
        f'<a class="pill{" active" if budget == bval else ""}" href="/store/guide?use={use}{("&budget=" + bval) if bval else ""}#guide-result">{blbl}</a>'
        for bval, blbl in [
            ("", "كل الميزانيات"),
            ("eco", "اقتصادي (حتى $450)"),
            ("mid", "متوسط ($450 – $950)"),
            ("pro", "احترافي (أكثر من $950)"),
        ]
    )

    rec_cards = ""
    for p in recs:
        sku_esc = html.escape(p.sku)
        quick = _extract_quick_specs(p)
        wa_url = html.escape(_whatsapp_order_url(p.name, p.sku, p.price_usd))
        stock_badge = '<span class="badge badge-low">كمية محدودة</span>' if p.stock_qty <= 3 else '<span class="badge badge-ok">متوفر</span>'
        rec_cards += f"""<div class="card">
  <div>
    <a href="/store/item/{sku_esc}" style="text-decoration:none">{_product_media_html(p.name, p.category, p.image_url)}</a>
    <div class="row" style="justify-content:space-between;margin-bottom:6px">
      <span class="badge">{html.escape(p.brand)}</span>
      {stock_badge}
    </div>
    <h3><a href="/store/item/{sku_esc}">{html.escape(p.name)}</a></h3>
    {f'<div class="muted" style="margin-top:4px">{html.escape(quick)}</div>' if quick else f'<div class="muted">{html.escape((p.description or "")[:75])}</div>'}
  </div>
  <div>
    <div class="price">{_fmt_price_html(p.price_usd)}</div>
    <div class="card-actions">
      <form method="post" action="/store/cart/add"><input type="hidden" name="sku" value="{sku_esc}"><button type="submit">➕ أضف للسلة</button></form>
      <a class="btn btn-green" href="{wa_url}" target="_blank" rel="noopener">💬 واتساب</a>
    </div>
  </div>
</div>"""

    inline_details_html = f"""<div id="guide-result" class="guide-panel-inline">
  <div class="panel" style="border-color:var(--brand);margin-top:4px">
    <h2 style="margin-top:0">{profile["icon"]} {html.escape(profile["title"])}</h2>
    <p style="margin:6px 0">{html.escape(profile["summary"])}</p>
    <b style="font-size:14px">المواصفات الموصى بها:</b>
    <ul class="spec-list">{spec_items}</ul>
    <div class="row" style="margin-top:12px">
      <a class="btn btn-green" href="{wa_consult}" target="_blank" rel="noopener">💬 استشر فريقنا مجاناً عبر واتساب</a>
      <a class="btn btn-gray" href="/store?category=Laptops&group=brand">📂 تصفّح اللابتوبات حسب الشركة</a>
    </div>
  </div>
  <div class="pills">{budget_pills}</div>
  <div class="section-head" style="margin-top:8px"><h2>✨ أفضل الترشيحات المتوفرة لك ({len(recs)})</h2></div>
  <div class="grid" style="margin-bottom:10px">{rec_cards or '<div class="panel">لا توجد أجهزة ضمن هذا النطاق السعري حالياً — جرّب اختيار «كل الميزانيات» أو استشرنا عبر واتساب.</div>'}</div>
</div>"""

    # Render each tile and inject the active profile's details IMMEDIATELY below it
    grid_items_html = []
    for key, cfg in GUIDE_PROFILES.items():
        is_act = key == use
        arrow = "▼ مفتوح أدناه" if is_act else "اضغط للعرض"
        grid_items_html.append(
            f'<a class="guide-tile{" active" if is_act else ""}" href="/store/guide?use={key}{("&budget=" + quote(budget)) if budget else ""}#guide-result">'
            f'<span class="ico">{cfg["icon"]}</span>'
            f'<b>{html.escape(cfg["title"])}</b>'
            f'<span class="muted">{html.escape(cfg["short"])} • {arrow}</span></a>'
        )
        if is_act:
            grid_items_html.append(inline_details_html)

    body = f"""
<h1>🧭 مساعد اختيار الجهاز المناسب</h1>
<p class="muted" style="margin-top:0">اختر مجال استخدامك، وستظهر لك المواصفات المناسبة وأفضل الأجهزة المتوفرة <b>تحته مباشرةً</b>:</p>
<div class="guide-grid">{"".join(grid_items_html)}</div>
"""
    return HTMLResponse(_layout(
        f"مساعد الاختيار: {profile['title']}",
        body,
        customer,
        cc,
        description=f"اختر الجهاز الأنسب لـ {profile['title']} مع ترشيحات حقيقية من {settings.store_name}",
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
  {_product_media_html(p.name, p.category, p.image_url, large=True)}
  <span class="badge">{html.escape(_CAT_LABELS.get(p.category, p.category))}</span>
  <h1 style="margin-top:8px">{html.escape(p.name)}</h1>
  <div class="muted">الماركة: {html.escape(p.brand)} | الكود: <b>{html.escape(p.sku)}</b> | الحالة: {avail_txt}</div>
  <div class="price" style="font-size:24px;margin:14px 0">{_fmt_price_html(p.price_usd)}</div>
  <p>{html.escape(p.description or 'لا يوجد وصف تفصيلي إضافي.')}</p>
  {action}
</div>
{f'<h2>المواصفات التقنية</h2><table>{specs_rows}</table>' if specs_rows else ''}
"""
    og_desc = (p.description or f"{p.name} — {p.brand} — ${float(p.price_usd):,.2f}")[:160]
    og_img = p.image_url or _resolve_product_image(p.category, "")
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

    b_html = ""
    for b in bundles:
        items_li = "".join(
            f"<li><a class=\"nav-link\" href=\"/store/item/{html.escape(it['sku'])}\">{html.escape(it['name'])}</a> — {_fmt_price_html(it['price_usd'])}</li>"
            for it in b.get("items", [])
        )
        b_html += f"""<div class="panel">
  <h2 style="margin-top:0">{html.escape(b['name'])}</h2>
  {f'<p class="muted" style="margin-top:0">{html.escape(b["note"])}</p>' if b.get("note") else ''}
  <ul>{items_li}</ul>
  <div class="price">الإجمالي التقديري: {_fmt_price_html(b['total_usd'])}</div>
</div>"""

    low_html = "".join(
        f'<div class="card"><div><h3><a href="/store/item/{html.escape(p["sku"])}">{html.escape(p["name"])}</a></h3>'
        f'<div class="muted">كمية محدودة — اطلب الآن</div></div>'
        f'<div class="price">{_fmt_price_html(p["price_usd"])}</div></div>'
        for p in (offers.get("low_stock") or [])[:6]
    )
    body = f"""
<h1>🎁 الباقات الجاهزة وعروض اليوم</h1>
{b_html or '<div class="panel">لا توجد باقات متاحة حالياً.</div>'}
<h2>🔥 قاربت على النفاد</h2>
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
