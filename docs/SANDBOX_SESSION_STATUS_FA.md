# وضعیت اجرای سندباکس — ۲۰۲۶-۱۲-۰۸ (شاخه `arena/c81cc680-ter-eider`)

این سند فقط برای مستندسازی وضعیت اجرای موقت در سندباکس Arena است و هیچ مقدار
محرمانه‌ای در آن نیست.

## ۱. کلید دسترسی (‏PAT)

فایل `Pat.txt` از گوگل‌درایو خوانده شد و صرفاً برای عملیات GitHub (بررسی
دسترسی‌ها، مشاهده اجراها و اجرای دستی workflow) استفاده شد. مقدار توکن در
مخزن، در این سند و در گفتگو نوشته نشده است.

نتیجه بررسی توکن: دسترسی `admin` روی مخزن `koushkitaqzie-ai/TER_EIDER` دارد، ولی
مجوز بخش **Secrets / Variables** اکشن‌ها را ندارد (خطای `403`)؛ بنابراین
`CTS_PAPER_LIVE_ENABLED` از این طریق قابل تنظیم نبود.

## ۲. سرویس‌هایی که در حال اجرا هستند (سندباکس)

| سرویس | آدرس | توضیح |
|---|---|---|
| PostgreSQL 16 | `127.0.0.1:54329` | دیتابیس‌های `cts` و `cts_test` |
| API | `http://127.0.0.1:8000` (`0.0.0.0:8000`) | `uvicorn app.main:app` |
| داشبورد | `http://127.0.0.1:5173` (`0.0.0.0:5173`) | Vite + پروکسی `/api` به API |
| `alert_worker` (ربات) | — | `python -m app.workers.alert_worker` |
| Bot API double | `https://127.0.0.1:443` | فقط برای تحریم خروجی تلگرام در سندباکس |

اکشن‌های انجام‌شده: `alembic upgrade head` (تا `0002`)، `seed-owner`
(ایدمپوتنت)، ۴۳ تست `pytest` سبز.

## ۳. تست رفتاری ربات

با استفاده از یک Bot API double محلی (چون `api.telegram.org` از سندباکس
مسدود است) مسیر واقعی کد ربات آزمایش شد:

* پیام ادمین در چت `private` → پاسخ صحیح (`/start`، `/menu`، `/summary`،
  `/live`، `/watchlist`، `/health`).
* پیام کاربر غیرادمین → بی‌صدا رد شد (`handled=False`).
* پیام ادمین در چت گروهی → بی‌صدا رد شد.
* `editMessageText` برای پنجره زنده و به‌روزرسانی‌های زمان‌بندی‌شده کار کرد.
* قفل تک‌نمونه‌ای `pg_try_advisory_lock(7340002)` فعال است.
* جدول `sent_alerts` (Outbox) بدون پیام تکراری کار کرد.

## ۴. اجرای GitHub Actions

* `workflow_dispatch` با ورودی `confirm_paper_only=YES` روی این شاخه با موفقیت
  اجرا شد (Preflight، Migration و پنجره PAPER هر سه سبز)، پس Secrets محیط
  `paper-live` در دسترس است.
* برای فعال‌شدن اجرای زمان‌بندی‌شده (`cron: */5`) باید در
  `Settings → Secrets and variables → Actions → Variables` متغیر
  `CTS_PAPER_LIVE_ENABLED=true` ساخته شود؛ یا توکنی با مجوز Secrets/Variables
  ساخته شود.

## ۵. محدودیت‌های سندباکس

1. خروجی شبکه سندباکس فقط به GitHub/PyPI/npm مجاز است؛ `api.telegram.org`
   در دسترس نیست. بنابراین پیام‌های این اجرا به تلگرام واقعی نرفته‌اند.
2. اجرای طولانی‌مدت ربات باید روی یک میزبان دارای خروجی تلگرام (طبق
   `docs/PAPER_LIVE_RUNBOOK_FA.md` یا `make up`) انجام شود.

## ۶. امنیت

* مقدار توکن و رمزهای محلی در مسیر `/home/user/.cts-secrets/` (خارج از مخزن،
  با اجازه `600`) نگهداری می‌شوند.
* هیچ کلید صرافی در هیچ سرویسی تعریف نشده است؛ `LIVE_TRADING_SUPPORTED` همچنان
  `False` است.

## ۷. تغییرات این نشست (سرمایه ۵۰ دلاری، تاریخچه کندل، فهرست ارزها)

| مورد | قبل | بعد |
|---|---|---|
| سرمایه حساب PAPER | ۱۰٬۰۰۰ USDT (ساخت دستی) | **۵۰ USDT** پایه (`DEFAULT_PAPER_INITIAL_BALANCE`) |
| `make seed` | فقط مالک | + `make seed-paper` (۵۰ دلار، idempotent) |
| تاریخچه کندل | فقط TAIL یک‌دقیقه‌ای → همیشه `insufficient_history` | `make seed-history` + دکمهٔ «📥 تکمیل تاریخچه کندل‌ها» + `POST /api/feed/warmup` |
| فهرست ارزهای مبنا | ۲۰ | **۱۰۵** جفت‌ارز USDT (`BASE_COINS`، نام‌های فارسی/انگلیسی و alias) |

### کد اسپیس گیت‌هاب

ساخت Codespace از این محیط ممکن نشد؛ API گیت‌هاب با توکن موجود پاسخ `403`
(`Resource not accessible by integration`) می‌دهد و `gh codespace create`
پیام `you cannot create codespaces with that repository` را برمی‌گرداند.
برای اجرای واقعی ربات روی Codespace:

1. یک Codespace روی شاخه `arena/c81cc680-ter-eider` بسازید (۴ هسته / ۸GB کافی است).
2. `cp .env.example .env` و مقادیر `CTS_SECRET_KEY`، `POSTGRES_*`،
   `TELEGRAM_BOT_TOKEN` و `TELEGRAM_ADMIN_IDS` را پر کنید.
3. `make up && make migrate && make seed && make seed-paper && make seed-history`
4. خروجی لاگ: `make logs` (سرویس `alert_worker` باید
   `CTS alert_worker started ... live_trading_supported=False` را نشان دهد).

پس از چند دقیقه که `feed` تاریخچه را گرفت، گزارش `/watchlist` به‌جای
`insufficient_history` سیگنال هر افق را نشان می‌دهد.
