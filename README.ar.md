# أداة النسخ الاحتياطي والاسترجاع لـ Antigravity

[English](README.md) | العربية

مجموعة أدوات Python مستقلة (بدون أي مكتبات خارجية) لـ **نسخ احتياطي، تحقق، استرجاع، ودمج آمن** لمحادثات **Google Antigravity** المحلية وربط المشاريع والمهارات وبروفايلات Multigravity على Windows.

> **الإصدار المُتحقَّق منه حالياً:** **Google Antigravity `v2.43.0`** (تخطيط التخزين المحلي G3 — ديسمبر 2026، Windows).

> [!IMPORTANT]
> **إذا كان إصدار Antigravity المثبت أحدث من `v2.43.0`:**
> لا تنفّذ أي استرجاع أو دمج بشكل أعمى. افحص رقم الإصدار المثبت (`Antigravity.exe`) وتأكد من ملاحظات التحديث وتخطيط المجلدات وقواعد البيانات مقارنة بـ `manifest.json`، واحتفظ بنسخة الأمان التلقائية حتى تتأكد أن كل شيء يعمل.

---

## أبرز المميزات

- **واجهة رسومية عصرية بخط كبير وواضح + وضع أوامر ملوّن:** عند النقر المزدوج على `Run-Backup.bat` أو `Run-Restore.bat` تفتح واجهة داكنة مريحة للعين (`tkinter`) بخط كبير وواضح، مع شريط تقدم، متصفح مجلدات، وفحص فوري لحالة التطبيق.
- **بدون أي مكتبات خارجية (`pip`):** تعتمد كلياً على مكتبات Python 3 القياسية فقط.
- **تعمل على أي جهاز Windows:** تكتشف المسارات تلقائياً (`%USERPROFILE%`, `%APPDATA%`, `%LOCALAPPDATA%` ومجلد سطح المكتب حتى مع OneDrive) بدون أي مسارات شخصية ثابتة.
- **نسخ آمن لقواعد SQLite مع تحقق كامل:** تستخدم SQLite Online Backup API، وتفحص كل قاعدة بـ `PRAGMA quick_check`، وتسجّل بصمات SHA-256 في `manifest.json`.
- **فحص صارم لإغلاق التطبيق:** تمنع الاسترجاع تماماً إذا كان `Antigravity.exe` أو `language_server` أو `agy` قيد التشغيل (بدون أي خيار تجاوز في الاسترجاع).
- **نسخة أمان تلقائية للرجوع (Rollback):** **لا تحتاج لأخذ Backup يدوياً من التثبيت الجديد قبل الاسترجاع!** أداة الاسترجاع تحفظ تلقائياً نسخة أمان (`pre-restore-safety-YYYYMMDD-HHMMSS`) من التثبيت الجديد قبل تعديل أي ملف، وتُبقي ملفات تسجيل الدخول الجديدة كما هي.
- **وضعان للاسترجاع:**
  - **`replace` (استبدال نظيف):** الأفضل بعد الفورمات مباشرة أو الانتقال لجهاز جديد.
  - **`merge` (دمج آمن):** يُبقي محادثاتك الجديدة ويضيف المحادثات القديمة فوقها (بدمج ديناميكي للأعمدة + `conversation_parents` + `conversations_fts` + دمج آمن لحقول `agyhub_summaries_proto.pb`).
- **تحديث تلقائي لاسم المستخدم في المشاريع:** يعدّل مسارات `folderUri` داخل `config/projects/*.json` عند تغيّر اسم مستخدم Windows.
- **حماية الخصوصية:** تستبعد ملفات تسجيل الدخول والكوكيز والكاش (`oauth_creds.json`, `google_accounts.json`, `Cookies`, `Network/`).

---

## طريقة الاستخدام

### أولاً: أخذ نسخة احتياطية (قبل الفورمات أو نقل الجهاز)

1. أغلق Antigravity وجميع نوافذ Multigravity بالكامل (`File -> Exit` + الخروج من أيقونة System Tray بجانب الساعة).
2. شغّل **`Run-Backup.bat`** بنقرة مزدوجة.
3. اختر مجلداً **خارج قرص `C:`** إذا كنت ستفرمت الجهاز (مثلاً `D:\Antigravity-Backups` أو فلاشة خارجية).
4. اضغط **Start Backup** وانتظر انتهاء النسخ والتحقق.

### ثانياً: الاسترجاع أو الدمج (بعد التثبيت الجديد)

1. ثبّت Antigravity وسجّل دخولك مرة واحدة (لإنشاء ملفات الدخول الجديدة)، ثم **أغلقه بالكامل**.
2. شغّل **`Run-Restore.bat`** بنقرة مزدوجة.
3. اختر مجلد النسخة (`backup-YYYYMMDD-HHMMSS`) — ستتحقق الأداة من البصمات وقاعدة البيانات.
4. اختر **`Clean Replace`** أو **`Safe Merge / Inject`**، وحدد الخيارات الإضافية إن وُجدت.
5. اضغط **Start Restore** واكتب `RESTORE` للتأكيد.
6. افتح Antigravity وتأكد من ظهور المحادثات والمشاريع، وأعد الوثوق بمجلدات مشاريعك (**Workspace Trust**). لا تحذف مجلد النسخة ولا مجلد `pre-restore-safety-*` قبل التأكد بعد إعادة التشغيل.

---

## أوامر CLI اختيارية

```powershell
python backup_antigravity.py --dry-run
python backup_antigravity.py --dest "D:\Antigravity-Backups" --no-prompt --require-closed
python backup_antigravity.py --verify "D:\Antigravity-Backups\backup-YYYYMMDD-HHMMSS"
python restore_antigravity.py --from "D:\Antigravity-Backups\backup-YYYYMMDD-HHMMSS" --mode replace --dry-run
python restore_antigravity.py --from "D:\Antigravity-Backups\backup-YYYYMMDD-HHMMSS" --mode merge --dry-run
```

---

## الرخصة وحقوق الملكية

هذا المشروع مرخص بموجب **[PolyForm Noncommercial License 1.0.0](LICENSE)** (متاح المصدر، للاستخدام غير التجاري).

- **المسموح:** عرض، استخدام، نسخ، تعديل، ومشاركة البرنامج للأغراض **الشخصية وغير التجارية** مع إبقاء نص الرخصة والإشعار أدناه.
- **غير المسموح:** **الاستخدام التجاري أو إعادة البيع أو التربح ممنوع** بدون إذن خطي مسبق من المطور الأصلي.

```text
Required Notice: Copyright (c) 2026 Sizar-Dev (https://github.com/Sizar-Dev)
```
