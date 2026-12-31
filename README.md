# 🤖 Computer Agent Chatbot (`computer-agent-chatbot`)

بوت مبيعات وخدمة عملاء ذكي لمتجر أجهزة الكمبيوتر، مكونات التجميع، مستلزمات الشبكات، والشاشات والإكسسوارات.

## المميزات الأساسية
- **Gemini 2.5 Flash + Function Calling (`google-genai`)**: النموذج لا يؤلف أسعارًا أو مخزونًا؛ يستدعي قاعدة البيانات الحية مباشرة.
- **محرك فحص التوافق (`app/services/compatibility.py`)**: يتحقق من توافق `Socket` المعالج مع اللوحة، نوع الرام (`DDR4/DDR5`)، قدرة `PSU`، ودعم `PoE` بين نقاط الاتصال والسويتشات.
- **سلة وطلبات فعلية داخل قاعدة البيانات** مع أزرار Telegram تفاعلية (`Inline Keyboards`).
- **تسجيل الطلب الضائع (`missed_demand`)** لكل منتج سأل عنه عميل وكان نافدًا أو غير موجود.
- **تحويل سلس لموظف بشري (`Human Handoff`)** + إشعارات فورية لمجموعة الإدارة مع أزرار تحديث حالة الطلب.
- **جاهز للاستضافة المجانية 24/7:** `GitHub` → `Render (Free)` + `Neon PostgreSQL (Free)`.

## هيكل المشروع
```text
computer-agent-chatbot/
├── app/
│   ├── config.py                  # قراءة الإعدادات من .env
│   ├── main.py                    # خادم FastAPI + Telegram Webhook + /health
│   ├── ai/agent.py                # وكيل Gemini + الأدوات + الذاكرة + Guardrails
│   ├── bot/handlers.py            # أوامر وأزرار تليجرام وإشعارات الإدارة
│   ├── db/
│   │   ├── database.py            # SQLAlchemy (SQLite محليًا / Neon PostgreSQL سحابيًا)
│   │   ├── models.py              # جداول المنتجات والسياسات والسلة والطلبات والطلب الضائع
│   │   └── seed_data.py           # 30 منتجًا واقعيًا + 5 سياسات متجر
│   └── services/
│       ├── compatibility.py       # فحص توافق قطع الكمبيوتر والشبكات
│       └── store_tools.py         # الدوال الحتمية (بحث، بدائل، سلة، طلبات، تحويل)
├── scripts/seed_db.py             # تعبئة قاعدة البيانات الافتراضية
├── run_polling.py                 # تشغيل محلي سريع عبر Polling للاختبار
├── render.yaml                    # إعداد النشر المجاني على Render
├── requirements.txt
└── .env.example
```

## التشغيل المحلي السريع
```powershell
python -m venv venv
.\venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env
# أضف GEMINI_API_KEY و TELEGRAM_BOT_TOKEN داخل .env
python scripts\seed_db.py
python run_polling.py
```

## النشر المجاني الدائم (يعمل 24/7 حتى وجهازك مغلق)
1. أنشئ قاعدة بيانات مجانية على **Neon** وانسخ رابط الاتصال `DATABASE_URL`.
2. ارفع هذا المجلد إلى مستودع **GitHub** جديد (ملف `.env` مستثنى تلقائيًا عبر `.gitignore`).
3. أنشئ Web Service مجاني على **Render** متصل بالمستودع (يقرأ `render.yaml` تلقائيًا).
4. أضف المتغيرات السرية في Render: `GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `DATABASE_URL`, `WEBHOOK_SECRET`, `PUBLIC_WEBHOOK_URL`, واختياريًا `ADMIN_CHAT_ID`.
5. عند التشغيل سيسجل التطبيق الـ Webhook تلقائيًا على `/webhook/telegram`.
