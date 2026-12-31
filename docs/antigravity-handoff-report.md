# تقرير التسليم — تحديثات مشروع computer-agent-chatbot

هذا التقرير موجه لأي محرر أو مساعد ذكي (مثل Antigravity) سيكمل العمل على هذا المشروع. يلخص كل ما نُفّذ في جلسة العمل الأخيرة: الإصلاحات، التوسعات، الاختبارات، وحالة النشر الحالية. اقرأه كاملاً قبل تعديل أي ملف.

## معلومات المشروع الأساسية

- **اسم المشروع:** `computer-agent-chatbot` — بوت تيليجرام ذكي لمتجر «عالم الحاسوب / Computer Store».
- **المستودع:** https://github.com/abdulwahabamernew-art/computer-agent-chatbot (الفرع `main`).
- **الاستضافة:** Render Web Service مجاني: https://computer-agent-chatbot.onrender.com
- **قاعدة البيانات:** Neon PostgreSQL (منطقة Frankfurt) عبر SQLAlchemy ومتغير `DATABASE_URL`.
- **الذكاء الاصطناعي:** Google Gemini (`gemini-2.5-flash`) عبر مكتبة `google-genai` مع Function Calling.
- **التشغيل:** `uvicorn app.main:app --host 0.0.0.0 --port $PORT` (انظر `render.yaml`).

## البنية التقنية للكود

```text
app/
├── config.py                  # إعدادات Pydantic من .env + تحويل رابط قاعدة البيانات
├── main.py                    # FastAPI + lifespan (تهيئة DB + بذرة + تسجيل Webhook) + /health
├── ai/agent.py                # وكيل Gemini + الأدوات + سجل المحادثة + قواعد التنظيم
├── bot/handlers.py            # أوامر وأزرار تيليجرام: /start /help /cart /orders /clear /resume
├── db/
│   ├── database.py            # محرك SQLAlchemy + SessionLocal + init_db
│   ├── models.py              # الجداول: Product, Policy, Customer, ConversationMessage,
│   │                          # CartItem, Order, OrderItem, OrderTrackingEvent,
│   │                          # MissedDemand, Escalation
│   └── seed_data.py           # كتالوج المنتجات والسياسات (بذرة idempotent عند كل إقلاع)
└── services/
    ├── compatibility.py       # فحص توافق القطع (Socket/DDR/PSU/PoE)
    └── store_tools.py         # منطق المتجر: بحث، بدائل، سلة، طلبات، تتبع، تحويل بشري
scripts/seed_db.py             # تعبئة يدوية اختيارية
run_polling.py                 # تشغيل محلي عبر Polling للاختبار السريع
docs/yemen-market-research.md  # تقرير أسعار السوق اليمنية ومصادرها
```

## سجل التحديثات المنفذة (بالترتيب الزمني)

كل التحديثات التالية مرفوعة بالفعل إلى فرع `main` على GitHub، وآخر commit هو `8b0488b`.

### 1) إصلاح فشل النشر على Render — `dc31de8`

المشكلة الأصلية: فشل الإقلاع بخطأ `ModuleNotFoundError: No module named 'psycopg'` في `app/db/database.py`، لأن `requirements.txt` كان يحتوي `psycopg2-binary` بينما SQLAlchemy كان يهيّئ درايفر `psycopg` (v3). إضافة إلى أن Render كان يشغّل Python 3.14.10 غير المستقر مع بعض المكتبات.

- `requirements.txt`: استُبدل `psycopg2-binary>=2.9.10` بـ `psycopg[binary]>=3.2.0`.
- `app/config.py`: حُدّثت خاصية `normalized_database_url` لتحويل أي رابط `postgres://` أو `postgresql://` (كما يأتي من Neon/Render) إلى الصيغة `postgresql+psycopg://` تلقائياً. لا تغيّر هذا السلوك.
- `render.yaml`: أُضيف متغير `PYTHON_VERSION=3.12.0`.
- `.python-version`: ملف جديد بقيمة `3.12` (طبقة أمان ثانية لتثبيت الإصدار).

### 2) تفعيل Webhook تليجرام — `a12aca1`

- `render.yaml`: ثُبّت `PUBLIC_WEBHOOK_URL=https://computer-agent-chatbot.onrender.com`.
- ملاحظة مهمة: تعديل `render.yaml` وحده لا يُطبَّق تلقائياً على خدمة منشأة يدوياً في Render. لذلك سُجّل الـ Webhook مباشرة عبر Telegram API (نفس `WEBHOOK_SECRET`)، وتم التحقق منه: `https://computer-agent-chatbot.onrender.com/webhook/telegram` بحالة سليمة وبدون أخطاء تسليم.
- التطبيق نفسه يسجّل الـ Webhook عند كل إقلاع إذا وُجد `PUBLIC_WEBHOOK_URL` في بيئة Render (انظر `lifespan` في `app/main.py`).

### 3) إصلاح انهيار معالجة الرسائل — `929fde1`

اكتُشف أثناء الاختبار الحقيقي أن إرسال مؤشر «يكتب الآن» (`send_chat_action`) في `app/bot/handlers.py` كان يتم قبل استدعاء الوكيل وخارج أي حماية، فإذا فشل (مثلاً مع مستخدم لا يستقبل رسائل) انهار المعالج قبل الوصول إلى Gemini ولم تُحفظ الرسالة. أُصلح ليكون غير قاتل (`try/except: pass`) في مسارَي الرسائل النصية والصوتية. لا تعده إلى وضعه القديم.

### 4) التوسعة الكبرى: كتالوج + تتبع طلبات + تنظيم رسائل — `b8e2fcb`

#### أ) توسيع الكتالوج من 30 إلى 49 منتجاً (`app/db/seed_data.py`)

أُضيف 19 منتجاً بأسعار موثقة من السوق اليمنية (متاجر الترا تك ويمن اكس في صنعاء بالدولار، والسوق المفتوح اليمني بالريال). التفاصيل والمصادر الكاملة في `docs/yemen-market-research.md`. أبرز الإضافات:

- لابتوبات اقتصادية: ASUS Vivobook 15 بـ699$، Lenovo V15 G5 بـ770$، IdeaPad Slim 3 بـ823$.
- أعمال ووركستيشن: ThinkPad P15 Gen 2 بـ640$، HP ProBook 460 G11 بـ1045$، Dell Latitude 7430 بـ1280$.
- ألعاب: MSI Cyborg 15 بـ840$، Lenovo LOQ 15 بـ1040$، ASUS TUF A17 بـ1180$، Legion Pro 5i بـ2799$.
- شبكات الأكثر مبيعاً في اليمن: TP-Link WR840N، راوتر MR400 بشريحة SIM، أكسس بوينت WA801ND، Archer AX12 Wi-Fi 6.
- كاميرات: منظومة Dahua بأربع كاميرات بـ295$، منظومة Hikvision IP بـ340$.
- إكسسوارات: ماوس Logitech M185، طقم Anker، بطارية UPS 650VA.

البذرة `seed_database` تعمل تلقائياً عند كل إقلاع (في `app/main.py`) وهي idempotent: تضيف الناقص فقط ولا تكرر الموجود. لذا تظهر المنتجات الجديدة في قاعدة Render/Neon عند أول إقلاع بعد النشر دون أي إجراء يدوي.

#### ب) تتبع حالة الطلبات (`app/db/models.py` + `app/services/store_tools.py`)

- جدول جديد `OrderTrackingEvent`: `id, order_id (FK), status, note, created_at` — سجل تدقيق (audit trail) لكل تغيير حالة. يُنشأ تلقائياً عبر `Base.metadata.create_all` في `init_db()`، فلا توجد migrations يدوية.
- عند إنشاء أي طلب يُسجَّل حدث أولي بحالة `new` وملاحظة «تم استلام طلبك بنجاح».
- دالة `update_order_status` أصبحت تسجّل حدثاً عند كل تغيير، وتدعم حالة `delivered` الجديدة، وتتجاهل التكرار (نفس الحالة) دون حدث مكرر.
- حالات الطلب المعتمدة: `new` (جديد - بانتظار التأكيد)، `confirmed` (تم التأكيد - قيد التجهيز)، `shipped` (تم الشحن - في الطريق إليك)، `delivered` (تم التوصيل)، `cancelled` (ملغي). خريطة التسميات العربية موجودة في `ORDER_STATUS_AR` داخل `store_tools.py`.
- دالتان جديدتان: `list_customer_orders(db, customer)` لعرض طلبات العميل، و`get_order_tracking(db, order_code, customer)` للتتبع الكامل مع الخط الزمني والمنتجات والإجمالي. كلتاهما مقيدة بمالك الطلب (لا يستطيع عميل تتبع طلب غيره).

#### ج) واجهة تيليجرام (`app/bot/handlers.py`)

- أمر جديد `/orders`: بدون وسائط يعرض قائمة طلبات العميل، ومع وسيط (`/orders ORD-XXXXXX`) يعرض تتبعاً مفصلاً بالخط الزمني.
- دالتا تنسيق جديدتان: `_format_orders_text` و`_format_tracking_text` بقوالب موحدة (أيقونات + أسطر منظمة).
- أزرار إدارة الطلب أصبحت أربعة: تأكيد، تم الشحن، تم التوصيل، إلغاء.
- أُضيف سطر `/orders` إلى نص `/help`.

#### د) الوكيل الذكي (`app/ai/agent.py`)

- أداتان جديدتان للوكيل: `list_my_orders` و`track_order` (مربوطتان بدوال `store_tools` أعلاه ومقيدتان بالعميل الحالي).
- قاعدة تنسيق جديدة (بند 10 في تعليمات النظام): عنوان قصير، ثم قائمة منتجات منظمة (الاسم - أبرز مواصفة - السعر - التوفر - SKU)، ثم سؤال ختامي واحد، وبحد أقصى 3 منتجات في الرد الواحد ما لم يطلب العميل غير ذلك.

### 5) تقرير بحث السوق اليمنية — `8b0488b`

- ملف `docs/yemen-market-research.md`: توثيق أسعار المنتجات اليمنية المضافة ومصادرها (الترا تك، يمن اكس، السوق المفتوح اليمني، YemenMazad).

## الاختبارات التي تمت فعلياً (لا تعتمد على الوصف فقط)

- **إقلاع كامل على Python 3.12:** ثُبّتت المتطلبات في بيئة معزولة (عبر `uv`)، ونجح استيراد كل الوحدات: `app.main, app.bot.handlers, app.ai.agent, app.db.models, app.db.database, app.services.store_tools`.
- **اتصال Neon الحقيقي:** اتصل المحرك عبر `psycopg 3.3.11` بنجاح، ونجحت البذرة (أضافت 30 منتجاً و5 سياسات في المرة الأولى، ثم 19 منتجاً يمنياً عند التوسعة، ليصبح المجموع 49 منتجاً في القاعدة).
- **تشغيل التطبيق:** عبر `TestClient` نجح `lifespan` كاملاً (تهيئة DB + بذرة + تسجيل Webhook) وأعاد `/health` و`/` ردود 200.
- **الوكيل الذكي:** سؤال حقيقي بالعربية عن لابتوب للبرمجة وكرت RTX 4060 أعاد منتجات حقيقية من القاعدة مع الأسعار والـ SKU (Acer Aspire 5 بـ750$، HP ProBook 450 G8 بـ700$، MSI RTX 4060 بـ310$).
- **Webhook الحقيقي على Render:** أُرسل تحديث تيليجرام تجريبي إلى `/webhook/telegram` فعاد 200، وبعد إصلاح مؤشر الكتابة حُفظت الرسالة ورد الوكيل في Neon (التحقق عبر الاستعلام المباشر في القاعدة).
- **دورة حياة الطلب والتتبع:** أُنشئ طلب تجريبي `ORD-4C350F` (699$) ومرّ عبر الحالات `new → confirmed → shipped`، وعرضت دوال التنسيق الخط الزمني المنظم بنجاح.

## حالة النشر الحالية

- GitHub: فرع `main` محدّث حتى `8b0488b`، وشجرة العمل نظيفة (لا تعديلات معلّقة).
- Render: الخدمة Live على آخر commit، ونقطة `/health` تعيد `200 {"status":"healthy"}`.
- Telegram Webhook: مسجّل على `https://computer-agent-chatbot.onrender.com/webhook/telegram` وبدون أخطاء تسليم (`pending=0`).
- Neon: تحتوي 49 منتجاً وجدول `order_tracking_events` (أُنشئ تلقائياً)، إضافة إلى بيانات اختبار متبقية (عميلان تجريبيان وطلب تجريبي واحد) غير ضارة ويمكن حذفها من القاعدة عند الحاجة.

## متغيرات البيئة (Environment Variables) المطلوبة في Render

| المتغير | القيمة / الحالة |
|---|---|
| `DATABASE_URL` | رابط Neon بصيغة `postgresql://...` مع `sslmode=require` — الكود يحوّله تلقائياً إلى `postgresql+psycopg://` |
| `TELEGRAM_BOT_TOKEN` | توكن البوت من BotFather |
| `GEMINI_API_KEY` | مفتاح Google Gemini |
| `GEMINI_MODEL` | `gemini-2.5-flash` |
| `WEBHOOK_SECRET` | سرّية التحقق من Webhook (نفس المستخدمة عند التسجيل) |
| `PUBLIC_WEBHOOK_URL` | `https://computer-agent-chatbot.onrender.com` |
| `PYTHON_VERSION` | `3.12.0` |
| `ADMIN_CHAT_ID` | اختياري — فارغ حالياً؛ إشعارات الطلبات والتحويل البشري لن تصل إلا إذا ضُبط بمعرّف مجموعة الإدارة |
| `STORE_NAME` | `عالم الحاسوب` |

## قواعد صارمة لأي عمل قادم على هذا المشروع

1. لا ترفع أبداً ملفات `.env` أو `.env.render` أو أي بيئة افتراضية (`.venv`) — كلها مستثناة عبر `.gitignore`، وتأكد من بقائها كذلك قبل كل `git push`.
2. لا تعد إلى `psycopg2-binary` ولا إلى Python 3.14؛ الثبات الحالي هو `psycopg[binary]` + Python 3.12.
3. لا تغيّر تحويل `DATABASE_URL` في `app/config.py` (إلى `postgresql+psycopg://`) لأنه يحل اختلاف صيغ Neon/Render.
4. أي تغيير في `app/db/models.py` يُبنى تلقائياً عبر `create_all` عند الإقلاع للجداول الجديدة فقط؛ تغيير الأعمدة على جداول موجودة يتطلب حذراً (لا توجد migrations) — فضّل إضافة جداول/أعمدة جديدة على تعديل الموجود.
5. حافظ على جعل مؤشر الكتابة (`send_chat_action`) غير قاتل في `handlers.py`.
6. بعد أي تعديل: اختبر الاستيراد والتشغيل محلياً، ثم commit واضح، ثم push إلى `main`، ثم تحقق من `/health` على Render، ثم من Webhook عبر `getWebhookInfo`.
7. خطة Render المجانية توقف الخدمة عند الخمول؛ أول طلب بعد التوقف قد يتأخر 50 ثانية أو أكثر (cold start) — هذا طبيعي وليس عطلاً.

## خطوات يدوية متبقية على المالك (غير عاجلة)

1. في لوحة Render (تبويب Environment): التأكد أن `PUBLIC_WEBHOOK_URL` مضبوط فعلياً هناك (لأن تعديل `render.yaml` وحده قد لا ينعكس على خدمة منشأة يدوياً)، وضبط `ADMIN_CHAT_ID` إن أراد إشعارات الإدارة.
2. حذف بيانات الاختبار من Neon عند الرغبة (عميلان تجريبيان وطلب `ORD-4C350F`).

## التشغيل المحلي السريع

```powershell
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env   # ثم املأ GEMINI_API_KEY وTELEGRAM_BOT_TOKEN
python scripts\seed_db.py
python run_polling.py    # اختبار محلي عبر Polling
# أو للإنتاج محلياً: uvicorn app.main:app --host 0.0.0.0 --port 8000
```
