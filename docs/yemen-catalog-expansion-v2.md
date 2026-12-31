# توسعة الكتالوج اليمني (المرحلة الثانية) — من 49 إلى 82 منتجاً

**التاريخ:** يناير 2027 (أسعار تم التحقق منها حيّاً من المتاجر اليمنية عند الإضافة)
**الملف المعدّل:** `app/db/seed_data.py` (+ `app/services/store_tools.py` للباقات والأكثر مبيعاً، `app/bot/handlers.py` لقسمي الكاميرات والكابلات)

## مصادر الأسعار الموثقة

| المصدر | الرابط | ما أُخذ منه |
|---|---|---|
| المخزن أونلاين (صنعاء) | almazenonline.com | ThinkPad T490 بـ300$، T14 G2 بـ356$، E14 G2 بـ367$ (مستعمل، حالة ممتازة) |
| السوق المفتوح اليمني | ye.opensooq.com | ThinkPad T480 ~270$، X1 Carbon G9 بـ399$، كيبل FTP بـ34,000 ريال |
| داتا لينك اليمن | datalinkye.com | مودم KT GiGA بـ33$، كيبل D-Link Cat6A بـ125$، PowerBeam بـ116$، ستارلينك (مرجع سوق) |
| SCIT صنعاء للكمبيوتر | sanaacit.com | كاميرات: Dahua Bullet بـ35.50$، Hikvision بـ30$، UNV PoE بـ67$، IP خارجية 5MP بـ93$ |
| الجيل العربي الرقمي (صنعاء) | alarabiye.com | مسجل Dahua XVR بـ113$ |
| أوسكران اليمن | oskran.com | مسجل Hikvision بـ80$، طقم لاسلكي بـ320$، كيبل Cat6 بـ38$ |
| Q-Tech Store | q-tech-store.com | كيبل Cat6 UTP بـ40$ |

ملاحظة منهجية: أسعار «السوق اليمني ~X$» للمنتجات غير المثبتة من صفحة منتج مباشرة تقديرية قريبة من نطاق السوق الموثق (متوسط عروض المتاجر نفسها)، ومذكورة كتقدير في وصف المنتج نفسه.

## المنتجات المضافة (33 منتجاً)

### لابتوبات مستعملة — ثينك باد وديل وإتش بي (8)
| SKU | المنتج | السعر |
|---|---|---|
| LAP-LEN-T490 | Lenovo ThinkPad T490 (Used) | 300$ |
| LAP-LEN-T14G2 | Lenovo ThinkPad T14 Gen 2 (Used) | 356$ |
| LAP-LEN-T480 | Lenovo ThinkPad T480 (Used) | 270$ |
| LAP-LEN-E14G2 | Lenovo ThinkPad E14 Gen 2 (Used) | 367$ |
| LAP-LEN-T14S | Lenovo ThinkPad T14s Gen 1 (Used) | 420$ |
| LAP-LEN-X1C-G9 | Lenovo ThinkPad X1 Carbon Gen 9 (Used) | 399$ |
| LAP-DEL-7420 | Dell Latitude 7420 (Used) | 385$ |
| LAP-HP-840G8 | HP EliteBook 840 G8 (Used) | 410$ |

### مودمات 4G وراوترات (4)
| SKU | المنتج | السعر |
|---|---|---|
| NET-KT-GIGA | KT GiGA WiFi Home (مودم KT الكوري المعدّل) | 33$ |
| NET-TPL-MR100 | TP-Link TL-MR100 4G | 45$ |
| NET-TPL-MR600 | TP-Link Archer MR600 4G+ Cat6 | 95$ |
| NET-TPL-MR6400 | TP-Link TL-MR6400 4G | 55$ |

### أجهزة شبكات احترافية (4)
| SKU | المنتج | السعر |
|---|---|---|
| NET-UBQ-PBE5AC | Ubiquiti PowerBeam 5AC Gen2 | 116$ |
| NET-UBQ-U6PRO | Ubiquiti UniFi U6 Pro Wi-Fi 6 | 145$ |
| NET-TPL-CPE510 | TP-Link CPE510 Outdoor | 65$ |
| NET-TPL-EAP225 | TP-Link EAP225 Ceiling AP | 55$ |

### سويتشات (3)
| SKU | المنتج | السعر |
|---|---|---|
| NET-TPL-SG105 | TP-Link SG105 5-Port Gigabit | 18$ |
| NET-TPL-SG108PE | TP-Link SG108PE 8-Port PoE | 45$ |
| NET-TPL-SG2428P | TP-Link SG2428P 24-Port PoE Managed | 220$ |

### كابلات وملحقات شبكة (5)
| SKU | المنتج | السعر |
|---|---|---|
| NET-CAB-CAT6A-305 | D-Link CAT6A UTP 305m | 125$ |
| NET-CAB-CAT6-Q | Q-Tech CAT6 UTP 305m | 40$ |
| NET-CAB-FTP-CAT6 | FTP CAT6 Shielded 305m | 64$ |
| NET-ACC-RJ45 | RJ45 Connector Pack ×100 | 8$ |
| NET-ACC-PATCH5M | Patch Cord Cat6 5m | 5$ |

### كاميرات ومسجلات (7)
| SKU | المنتج | السعر |
|---|---|---|
| CAM-DAH-BUL2MP | Dahua HAC-HFW1239TM-IL-A 2MP | 35.50$ |
| CAM-HIK-BUL2MP | Hikvision DS-2CE16D0T-IRF 2MP | 30$ |
| CAM-UNV-IP2MP | UNV IPC2122LB 2MP PoE | 67$ |
| CAM-IP-5MP | Outdoor IP Camera 5MP | 93$ |
| CAM-DAH-XVR8CH | Dahua XVR5108HS-I3 DVR 8CH | 113$ |
| CAM-HIK-DVR4 | Hikvision 4CH DVR | 80$ |
| CAM-WIRELESS-KIT | Wireless NVR Kit 4CH | 320$ |

### حماية كهرباء (2)
| SKU | المنتج | السعر |
|---|---|---|
| ACC-UPS-1200VA | UPS 1200VA | 85$ |
| ACC-STAB-2000VA | Voltage Stabilizer 2000VA | 45$ |

## تحديثات مرافقة

- **الأكثر مبيعاً:** أُضيف T490 وKT وMR100 وكاميرا Dahua المفردة وسويتش SG105 وT480 (16 منتجاً الآن).
- **الباقات (7):** باقة الإنترنت الاقتصادي 118$ (KT + UPS + كيبل Q-Tech)، باقة كاميرا واحدة للمحل 148.50$، باقة المكتب الاقتصادي 319$ (T490 + ماوس + وصلة) — كلها مكتملة ومحسوبة من القاعدة.
- **الواجهة:** زران جديدان في القائمة الرئيسية: 📹 كاميرات مراقبة و🔌 كابلات وسويتشات.
- **البذر:** `seed_database` idempotent — أُضيف 33 منتجاً فعلياً إلى Neon عند أول إقلاع، والمجموع 82 منتجاً نشطاً.

## نتائج الاختبار الفعلي

- استيرادات ناجحة على Python 3.12، و`SEED_PRODUCTS` = 82 منتجاً.
- بذر على Neon الحقيقي: أُضيف 33، المجموع النشط 82.
- بحث: ThinkPad T490 وKT وDahua وCat6 وPowerBeam وMR600 كلها تعيد المنتجات الصحيحة بالأسعار الموثقة.
- الباقات السبع كلها `complete=True` بإجماليات محسوبة من القاعدة.
