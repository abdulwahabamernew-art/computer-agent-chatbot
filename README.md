# 🤖 متجر عالم الحاسوب — Computer Agent Chatbot (`computer-agent-chatbot`)

بوت مبيعات وخدمة عملاء ذكي على تيليجرام لمتجر **عالم الحاسوب** (لابتوبات، شبكات وإنترنت، كاميرات مراقبة، تجميعات وقطع كمبيوتر، إكسسوارات وكابلات)، مبني بـ **Python 3.12 + FastAPI + Gemini 2.5 Flash + Neon PostgreSQL**.

## المميزات الأساسية
- **Gemini 2.5 Flash + Function Calling (`google-genai`)**: النموذج لا يؤلف أسعارًا أو مخزونًا؛ يستدعي قاعدة البيانات الحية مباشرة مع إعادة محاولة تلقائية وتسجيل آمن للأخطاء.
- **كتالوج من 82 منتجًا بأسعار السوق اليمنية** (`app/db/seed_data.py`) مع بذرة `idempotent` تعمل تلقائيًا عند كل إقلاع.
- **واجهة تيليجرام متكاملة**:
  - 12 تبويبًا سفليًا ثابتًا (لابتوبات، شبكات، كاميرات، تجميعات، إكسسوارات، سلتي، طلباتي، الأكثر مبيعًا، الباقات، العروض، مساعدة، تحدث مع موظف) + قائمة أوامر تيليجرام الرسمية (`9` أوامر).
  - اقتراحات سياقية ذكية أسفل ردود الوكيل (الأرخص / الأقوى / قارن بينها / قطع مكمّلة حسب القسم / تتبع الطلب) وزر عودة دائم للقائمة الرئيسية.
- **سلة وطلبات وتتبع كامل**:
  - فاتورة فورية بعد الطلب، خط زمني لتتبع الحالة (`/orders`)، إشعارات تلقائية للعميل عند كل تغيير حالة، وتقييم رضا ما بعد التوصيل (`CSAT` من 1–5 نجوم).
  - **طلب سريع بضغطة واحدة** للعميل العائد باستخدام بياناته المحفوظة (الاسم، الهاتف، المدينة).
  - **عملة مزدوجة اختيارية (دولار + ريال يمني)** عبر متغير البيئة `USD_TO_YER_RATE`.
- **محرك فحص التوافق (`app/services/compatibility.py`)**: يتحقق من توافق `Socket` المعالج مع اللوحة، نوع الرام (`DDR4/DDR5`)، قدرة `PSU`، ودعم `PoE`.
- **موثوقية التشغيل وإشعارات الإدارة**:
  - منع ضياع الرسائل عند إعادة التشغيل (`drop_pending_updates=False`) ومنع تكرار معالجة `update_id`.
  - تنبيه فوري للمخزون المنخفض (`≤ 3`) أو النافد (`0`) بعد أي طلب جديد، وتحويل سلس لموظف بشري مع ملخص كامل عن العميل.
- **لوحة تحكم ويب `/admin` (`app/admin_panel.py`)**:
  - محمية بـ HTTP Basic Auth (تعطَّل تلقائيًا وتعيد `503` إن لم تُضبط كلمة السر).
  - إحصائيات عامة، إدارة الطلبات وتحديث حالتها مع إشعار العميل تلقائيًا، البحث/الفلترة/الإضافة/التفعيل والتعطيل للمنتجات، التقييمات، الطلبات الضائعة (`/admin/missed`)، والتصعيدات (`/admin/escalations`) مع زر إغلاق وإعادة تفعيل البوت للعميل.

## هيكل المشروع
```text
computer-agent-chatbot/
├── app/
│   ├── config.py                  # قراءة الإعدادات من .env وتحويل رابط PostgreSQL إلى psycopg v3
│   ├── main.py                    # خادم FastAPI + lifespan + Webhook (مع منع التكرار) + /health
│   ├── admin_panel.py             # لوحة تحكم الويب /admin
│   ├── ai/agent.py                # وكيل Gemini + الأدوات + إعادة المحاولة + الذاكرة
│   ├── bot/handlers.py            # أوامر وتبويبات وأزرار تيليجرام وإشعارات العملاء والإدارة
│   ├── db/
│   │   ├── database.py            # SQLAlchemy (SQLite محليًا / Neon PostgreSQL عبر psycopg v3)
│   │   ├── models.py              # Product, Policy, Customer, Order, OrderTrackingEvent, OrderFeedback, MissedDemand, Escalation
│   │   └── seed_data.py           # 82 منتجًا بأسعار السوق اليمنية + 5 سياسات متجر
│   └── services/
│       ├── compatibility.py       # فحص توافق قطع الكمبيوتر والشبكات
│       └── store_tools.py         # منطق المتجر: بحث، باقات، سلة، طلبات، تتبع، تقييم، إحصائيات، لوحة الإدارة
├── docs/                          # تقارير السوق اليمنية، دليل لوحة الإدارة، وتقارير التسليم
├── scripts/seed_db.py             # تعبئة قاعدة البيانات يدويًا (اختياري)
├── run_polling.py                 # تشغيل محلي سريع عبر Polling للاختبار
├── render.yaml                    # إعداد النشر على Render (Python 3.12)
├── .python-version                # تثبيت Python 3.12
├── requirements.txt
└── .env.example
```

## التشغيل المحلي السريع
```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
# أضف GEMINI_API_KEY و TELEGRAM_BOT_TOKEN داخل .env
python scripts\seed_db.py
python run_polling.py
```

## متغيرات البيئة والنشر على Render
| المتغير | الغرض |
|---|---|
| `DATABASE_URL` | رابط Neon بصيغة `postgresql://...` (يُحوَّل تلقائيًا إلى `postgresql+psycopg://`) |
| `TELEGRAM_BOT_TOKEN` | توكن البوت من BotFather |
| `GEMINI_API_KEY` | مفتاح Google Gemini |
| `GEMINI_MODEL` | افتراضيًا `gemini-2.5-flash` |
| `WEBHOOK_SECRET` | سرّية التحقق من طلبات Webhook |
| `WEBHOOK_URL` | رابط HTTPS الأساسي للخدمة (مثل `https://computer-agent-chatbot.onrender.com`) دون `/webhook`. عند ضبطه يُسجَّل Telegram على `{WEBHOOK_URL}/webhook`؛ وعند غيابه يستخدم التطبيق Polling للتطوير المحلي. |
| `PYTHON_VERSION` | `3.12.0` |
| `ADMIN_CHAT_ID` | اختياري — معرّف مجموعة الإدارة لتلقّي الطلبات والتصعيدات وتنبيهات المخزون |
| `ADMIN_PANEL_USERNAME` / `ADMIN_PANEL_PASSWORD` | لتفعيل لوحة `/admin` (تبقى معطلة إن تركت كلمة السر فارغة) |
| `USD_TO_YER_RATE` | اختياري — سعر صرف الدولار بالريال اليمني لعرض العملة المزدوجة (الافتراضي `0` = دولار فقط) |
| `STORE_NAME` | اسم المتجر (الافتراضي `عالم الحاسوب`) |

### مسارات الخدمة
- `GET /health` — فحص جاهزية الخدمة، ويرجع `{"status":"ok"}`.
- `POST /webhook` — يستقبل تحديثات Telegram ويمررها إلى البوت. عند ضبط `WEBHOOK_SECRET`، يجب أن تتضمن الطلبات ترويسة Telegram السرية الصحيحة؛ وإلا يرفض التطبيق الطلب.

> **ملاحظة:** استخدم دائمًا `psycopg[binary]` وPython 3.12، ولا ترفع ملفات `.env` أو `.env.render` أو `.venv`.
