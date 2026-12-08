# اجرای ربات روی Codespace موجود شما (چند دستور)

این سند فرض می‌کند Codespace روی مخزن `koushkitaqzie-ai/TER_EIDER` از قبل
ساخته شده و باز است. فقط دستورها را در ترمینال Codespace بزنید.

## ۰. چرا من نمی‌توانم روی Codespace شما دستور بزنم (و چه چیزی لازم است)

با هر سه توکن موجود (fine-grained فعلی، کلاسیک جدید، و توکن خود Arena) یک نتیجه
گرفتیم:

| بررسی | نتیجه |
|---|---|
| `GET /user/codespaces` | `total_count: 0` (هیچ Codespaceای دیده نمی‌شود) |
| `GET /repos/koushkitaqzie-ai/TER_EIDER/codespaces` | `403 Resource not accessible by integration` |
| `POST /repos/.../codespaces` | `403` |
| دسترسی SSH به `app.github.dev` از این سندباکس | بسته است (`000`) |

یعنی مشکل فقط «مجوز توکن» نیست؛ حتی با مجوز، مسیر SSH به Codespace از این محیط
باز نیست. برای اینکه بتوانم بدون SSH روی Codespace شما دستور اجرا کنم، دسترسی
**Actions** لازم است (اجرای workflow روی همان Codespace یا runner):

| چیزی که لازم است | از کجا |
|---|---|
| Fine-grained → **Permissions → Account → Codespaces: Read and write** | GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens → (توکن) → Generate |
| Fine-grained → **Permissions → Repository → Actions: Read and write** | همان صفحه، بخش Repository permissions |
| یا کلاسیک با scopeهای `codespace`, `workflow`, `repo` | Settings → Developer settings → Personal access tokens → Tokens (classic) |

نکته: وقتی مجوز Codespaces اضافه شود، `GET /user/codespaces` باید
`total_count ≥ 1` برگرداند؛ تا وقتی `0` است یعنی یا مجوز نیست یا Codespace با
حساب دیگری ساخته شده یا متوقف/حذف شده است. توکن را در چت نفرستید؛ فقط مجوز را
اضافه کنید و بگویید «اضافه شد» (فایل `Pat.txt` در درایو هم به‌روز شد).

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
