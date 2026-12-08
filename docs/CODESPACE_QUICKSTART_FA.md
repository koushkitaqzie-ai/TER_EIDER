# اجرای ربات روی Codespace موجود شما (چند دستور)

این سند فرض می‌کند Codespace روی مخزن `koushkitaqzie-ai/TER_EIDER` از قبل
ساخته شده و باز است. فقط دستورها را در ترمینال Codespace بزنید.

## ۰. دسترسی‌هایی که برای من (ایجنت) لازم است

اگر می‌خواهید من خودم روی Codespace دستور بزنم، دسترسی زیر لازم است؛ چون
توکن `Pat.txt` فقط به «مخزن» دسترسی دارد و Codespaces جزو این دسترسی نیست:

| چیزی که لازم است | از کجا |
|---|---|
| `Codespaces: Read and write` (fine-grained) | GitHub → Settings → Developer settings → **Personal access tokens → Fine-grained tokens** → توکن (یا توکن جدید) → **Permissions → Account permissions → Codespaces** = Read and write، سپس **Generate** |
| یا کلاسیک با scope `codespace` | GitHub → Settings → Developer settings → **Personal access tokens → Tokens (classic)** → Generate new token → تیک `codespace` |
| و اگر Codespace روی مخزن دیگری است | همان توکن → **Repository access** باید آن مخزن را هم شامل شود |

نکته‌های مهم:

1. `gh codespace list` با توکن فعلی **خالی** برمی‌گردد (`total_count: 0`) و
   `GET /repos/.../codespaces` خطای `403` می‌دهد؛ یعنی این توکن اصلاً مجاز به
   دیدن یا SSH شدن به Codespaceها نیست — وگرنه Codespace شما در فهرست دیده
   می‌شد.
2. حتی با دسترسی درست، SSH از این سندباکس به `app.github.dev` بسته است
   (فقط `api.github.com` باز است). پس عملاً دو راه می‌ماند:
   * **شما** دستور زیر را در Codespace بزنید (ساده‌ترین راه، همین پایین)، یا
   * توکن با دسترسی Actions بسازید تا من اجرا را همان‌جا dispatch/کنترل کنم.
3. توکن را در چت نفرستید؛ فقط دسترسی را اضافه کنید و بگویید «اضافه شد».

## ۱. دستورها در Codespace (۳ خط)

```bash
git fetch origin && git switch arena/c81cc680-ter-eider

export TG_TOKEN='<bot token از BotFather>'
export TG_ADMIN='<numeric telegram id شما>'
bash scripts/codespace_bootstrap.sh
```

اسکریپت این کارها را انجام می‌دهد:

1. اگر `.env` نبود، از `.env.example` می‌سازد و `POSTGRES_PASSWORD`،
   `CTS_SECRET_KEY`، `CTS_SEED_EMAIL` و `CTS_SEED_PASSWORD` را با مقدار تصادفی
   پر می‌کند (و ایمیل/رمز مالک را چاپ می‌کند)؛
2. `TELEGRAM_BOT_TOKEN` و `TELEGRAM_ADMIN_IDS` را از همان دو متغیر محیطی
   می‌نویسد؛
3. `docker compose up -d --build` و صبر برای healthcheck؛
4. `alembic upgrade head` + `seed-owner` + **`seed-paper` (حساب PAPER با ۵۰
   USDT)**؛
5. یک job همگام‌سازی نمادها می‌سازد و صبر می‌کند تا `feed` فهرست صرافی را
   بگیرد؛
6. **`seed-history`** را اجرا می‌کند (۱۵۰۰ کندل ۵ دقیقه‌ای برای ارزهای
   دیده‌بان، صف `BACKFILL` + `TAIL`).

## ۲. بعد از اجرا

```bash
docker compose logs -f alert_worker feed     # لاگ زنده
docker compose exec db psql -U cts -d cts \
  -c "select name, initial_balance from simulation_accounts;" \
  -c "select kind, status, count(*) from ingest_jobs group by 1,2;" \
  -c "select symbol, row_count, last_ts from market_datasets order by symbol;"
```

* در تلگرام (چت خصوصی و از همان `TELEGRAM_ADMIN_IDS`) بزنید: `/start`
* بعد از چند دقیقه که `feed` کندل‌ها را گرفت: `/watchlist` باید به‌جای
  `insufficient_history` سیگنال `ultra_short` / `short` / `mid` / `long` نشان
  دهد.
* اگر دیده‌بان خالی بود، اول در ربات `/start` بزنید و بعد
  `docker compose run --rm -e CTS_ROLE=api api python -m app.cli seed-history`.

## ۳. اگر Codespace از قبل بالا آمده و فقط می‌خواهید کد جدید بیاید

```bash
git fetch origin && git switch arena/c81cc680-ter-eider && git pull --ff-only
docker compose up -d --build api feed engine alert_worker frontend
docker compose run --rm -e CTS_ROLE=api api alembic upgrade head
docker compose run --rm -e CTS_ROLE=api api python -m app.cli seed-paper
docker compose run --rm -e CTS_ROLE=api api python -m app.cli seed-history
```

## ۴. عیب‌یابی سریع

| نشانه | علت رایج | کار |
|---|---|---|
| `alert_worker` بلافاصله می‌میرد | `TELEGRAM_BOT_TOKEN` جای‌نگهدار است یا `TELEGRAM_ADMIN_IDS` عددی نیست | مقدارها را در `.env` درست کنید |
| `/watchlist` هنوز `insufficient_history` | jobهای backfill هنوز تمام نشده‌اند | `docker compose logs -f feed` و صبر؛ سپس `/watchlist` |
| `صف دریافت: 0` و `بدون نماد همگام‌شده` | `exchange_instruments` خالی است | `docker compose exec db psql -U cts -d cts -c "select count(*) from exchange_instruments;"` و اسکریپت را دوباره اجرا کنید |
| `db` unhealthy | رمز `POSTGRES_PASSWORD` با `CTS_DATABASE_URL` هم‌خوان نیست | `.env` را پاک کنید و اسکریپت را دوباره اجرا کنید |
