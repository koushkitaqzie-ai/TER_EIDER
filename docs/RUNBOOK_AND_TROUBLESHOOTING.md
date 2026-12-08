# راهنمای اجرا، تست، امنیت و عیب‌یابی CTS v4.2

## ۲۱. ترتیب اجرای نهایی

### ۲۱.۱ پیش‌نیازها

روی میزبان فقط این موارد لازم است:

| مؤلفه | حداقل |
|---|---:|
| Docker Engine | 27 |
| Docker Compose plugin | 2.30 |
| RAM | 4 GB |
| فضای آزاد | 10 GB |
| سیستم‌عامل پیشنهادی | Ubuntu Server 24.04 LTS |
| دسترسی صرافی | فقط HTTPS عمومی از سرویس `feed` |

هیچ API Key صرافی نباید تعریف شود. متغیرهایی مانند `CTS_EXCHANGE_KEY_*`، `CTS_API_KEY_*`، `VAULT_*` یا کلید برداشت نباید در محیط `feed`، `api` یا `engine` وجود داشته باشند.

### ۲۱.۲ ساخت فایل محیط

در ریشه پروژه:

```bash
cp .env.example .env
```

مقادیر زیر باید در `.env` نهایی باشند:

```bash
POSTGRES_USER=cts
POSTGRES_PASSWORD=a-long-random-database-password
POSTGRES_DB=cts

CTS_DATABASE_URL=postgresql+psycopg://cts:a-long-random-database-password@db:5432/cts
CTS_TEST_DATABASE_URL=postgresql+psycopg://cts:a-long-random-database-password@localhost:5432/cts_test

CTS_SECRET_KEY=a-random-secret-with-at-least-48-characters
CTS_ENV=development
CTS_LOG_LEVEL=INFO
CTS_SESSION_TTL_HOURS=12
CTS_CORS_ORIGINS=http://localhost:5173

CTS_SEED_EMAIL=owner@example.com
CTS_SEED_PASSWORD=a-long-owner-password

VITE_API_BASE=http://localhost:8000
```

### ۲۱.۳ اجرای پایگاه داده و Migration

```bash
docker compose up -d db
docker compose build api
docker compose run --rm -e CTS_ROLE=api api alembic upgrade head
```

کنترل نتیجه:

```bash
docker compose exec db \
  psql -U cts -d cts \
  -c "SELECT version_num FROM alembic_version;"
```

خروجی مورد انتظار:

```text
 version_num
-------------
 0001
```

### ۲۱.۴ ساخت مالک اولیه

```bash
docker compose run --rm \
  -e CTS_ROLE=api \
  api python -m app.cli seed-owner
```

خروجی مورد انتظار در اجرای اول:

```text
owner created: owner@example.com
```

اجرای دوباره باید idempotent باشد:

```text
owner already exists: owner@example.com
```

### ۲۱.۵ اجرای کل سامانه

```bash
docker compose up -d --build
docker compose ps
```

وضعیت مورد انتظار:

| سرویس | وضعیت |
|---|---|
| `db` | healthy |
| `api` | healthy |
| `feed` | running |
| `engine` | running |
| `frontend` | running |

رابط کاربری:

```text
http://localhost:5173
```

مستندات API در محیط توسعه:

```text
http://localhost:8000/docs
```

Healthcheck:

```bash
curl -s http://localhost:8000/api/health/live
```

خروجی باید شامل موارد زیر باشد:

```json
{
  "status": "ok",
  "version": "4.2.0",
  "live_trading_supported": false
}
```

### ۲۱.۶ ترتیب راه‌اندازی عملیاتی در پنل

1. ورود با مالک اولیه.
2. رفتن به بخش **صرافی‌ها** و تأیید اینکه فقط Binance، Kraken و Coinbase پیاده‌سازی شده‌اند.
3. در بخش **داده بازار**، یک Job از نوع `instrument_sync` برای صرافی مورد نظر ایجاد شود.
4. پس از تکمیل Job، Dataset با Instrument همگام‌شده ساخته شود.
5. یک Job از نوع `backfill` برای Dataset ایجاد شود.
6. بعد از تکمیل Backfill، Backtest اجرا شود.
7. Backtest قابل قبول به Calibration تبدیل شود.
8. یک Portfolio Policy ساخته شود.
9. یک PAPER Account ساخته شود.
10. یک PAPER Plan با Hypothesis صریح و یک یا چند Leg ساخته شود.
11. Plan از `draft` به `running` تغییر کند.
12. سرویس `feed` قیمت‌های عمومی را دریافت می‌کند.
13. سرویس `engine` فقط روی کندل بسته‌شده تصمیم می‌گیرد.
14. تمام Orderها داخل پایگاه داده شبیه‌سازی می‌شوند.
15. هیچ درخواست خصوصی یا سفارش واقعی به صرافی ارسال نمی‌شود.

---

## ۲۲. اجرای تست‌ها

### ۲۲.۱ ساخت پایگاه تست

چون `CTS_TEST_DATABASE_URL` به `localhost` اشاره دارد:

```bash
docker compose up -d db
docker compose exec db \
  createdb -U cts cts_test
```

اگر از قبل وجود داشت:

```text
createdb: error: database creation failed:
ERROR: database "cts_test" already exists
```

این خطا مانع اجرای تست نیست.

### ۲۲.۲ نصب وابستگی‌ها و اجرای Backend

خارج Docker:

```bash
cd backend
python3.13 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt

export CTS_ROLE=api
export CTS_SECRET_KEY=test-secret-key-that-is-longer-than-thirty-two-chars
export CTS_DATABASE_URL=postgresql+psycopg://cts:a-long-random-database-password@localhost:5432/cts_test

pytest -q
ruff check app tests
ruff format --check app tests
mypy app
```

داخل Docker:

```bash
docker compose run --rm \
  -e CTS_ROLE=api \
  -e CTS_DATABASE_URL=postgresql+psycopg://cts:a-long-random-database-password@db:5432/cts_test \
  api pytest -q
```

### ۲۲.۳ اجرای Frontend Build

```bash
cd frontend
npm install
npm run typecheck
npm run build
```

Build باید پوشه `frontend/dist` را تولید کند.

---

## ۲۳. کنترل‌های ایمنی اجباری

### ۲۳.۱ تأیید خاموش بودن Live

```bash
docker compose exec api \
  python -c \
  "from app.core.constants import LIVE_TRADING_SUPPORTED; assert LIVE_TRADING_SUPPORTED is False"
```

### ۲۳.۲ تأیید نبود فیلد environment در Bodyها

```bash
docker compose exec api python - <<'PY'
from app.schemas import base

request_models = [
    base.LoginRequest,
    base.InstrumentSyncRequest,
    base.DatasetCreate,
    base.IngestJobCreate,
    base.BacktestRequest,
    base.CalibrationCreate,
    base.PortfolioPolicyCreate,
    base.SimulationAccountCreate,
    base.ManualOrderCreate,
    base.PlanLegCreate,
    base.PaperPlanCreate,
    base.PlanStatusChange,
]

bad = [
    model.__name__
    for model in request_models
    if "environment" in model.model_fields
]
assert not bad, bad
print("OK: no request body accepts environment")
PY
```

### ۲۳.۳ تأیید نبود Credential در سرویس Feed

```bash
docker compose exec feed env | \
  grep -Ei \
  'API_KEY|EXCHANGE_KEY|SECRET_STORE|VAULT|WITHDRAW' \
  && exit 1 || true
```

توجه: `CTS_SECRET_KEY` برای نشست داخلی برنامه در Compose وجود دارد، اما Feed به آن نیاز عملی ندارد. برای سخت‌گیری بیشتر می‌توان `CTS_SECRET_KEY` را از سرویس Feed حذف کرد و یک مقدار تنظیمی غیرحساس مخصوص Validation در اختیار آن گذاشت. در نسخه فعلی، هیچ کدی در Feed از Session Secret استفاده نمی‌کند.

### ۲۳.۴ تأیید محدودیت کد شبکه

```bash
docker compose exec feed \
  python -m app.cli egress-check
```

باید `arbitrary_host_denied_by_code` برابر `true` باشد.

### ۲۳.۵ تأیید اینکه API و Engine به شبکه Egress متصل نیستند

```bash
docker inspect cts-api-1 \
  --format '{{json .NetworkSettings.Networks}}'

docker inspect cts-engine-1 \
  --format '{{json .NetworkSettings.Networks}}'

docker inspect cts-feed-1 \
  --format '{{json .NetworkSettings.Networks}}'
```

فقط `feed` باید عضو شبکه `egress` باشد.

### ۲۳.۶ جست‌وجوی Endpoint خصوصی یا Order خارجی

```bash
grep -RInE \
  '/order|private|withdraw|api.?key|signature|signed' \
  backend/app \
  --exclude='net_policy.py' \
  --exclude='security.py'
```

وجود واژه `Order` در مدل شبیه‌سازی طبیعی است، اما نباید HTTP POST به Exchange یا امضای درخواست دیده شود.

---

## ۲۴. عیب‌یابی

### API با خطای Secret Key بالا نمی‌آید

نشانه:

```text
CTS_SECRET_KEY is still the placeholder
```

راه‌حل:

```bash
python - <<'PY'
import secrets
print(secrets.token_urlsafe(48))
PY
```

خروجی را در `CTS_SECRET_KEY` قرار دهید و API را بازسازی کنید:

```bash
docker compose up -d --force-recreate api
```

### Migration جدول‌ها را نمی‌سازد

کنترل:

```bash
docker compose run --rm api \
  python -c \
  "import app.models; from app.db.base import Base; print(sorted(Base.metadata.tables))"
```

اگر فهرست خالی باشد، مسیر `backend/app/models/__init__.py` ناقص یا Import آن شکسته است.

اجرای مجدد:

```bash
docker compose run --rm api alembic downgrade base
docker compose run --rm api alembic upgrade head
```

این دستور فقط برای پایگاه تازه و بدون داده مجاز است.

### سرویس Feed پیوسته Restart می‌شود

لاگ:

```bash
docker compose logs --tail=200 feed
```

علل اصلی:

| خطا | علت | اقدام |
|---|---|---|
| `requires CTS_ROLE=feed` | متغیر نقش اشتباه | `CTS_ROLE=feed` |
| `must not receive ... credentials` | Credential ممنوع در Environment | حذف متغیر |
| `egress_policy_violation` | Host یا Path خارج Allow-list | درخواست را متوقف کنید؛ Allow-list را فقط با بازبینی امنیتی تغییر دهید |
| `exchange_unavailable` | قطع VPN، DNS یا صرافی | بررسی تونل و Circuit Breaker |
| `response exceeds byte cap` | پاسخ غیرعادی | Job را متوقف و پاسخ Venue را بررسی کنید |

### Job در `running` گیر کرده است

Worker پس از `INGEST_CLAIM_TTL_SECONDS` آن را قابل Claim مجدد می‌کند. کنترل:

```sql
SELECT
  id,
  status,
  claimed_by,
  claimed_at,
  now() - claimed_at AS claim_age
FROM ingest_jobs
WHERE status = 'running';
```

اگر Feed متوقف است:

```bash
docker compose restart feed
```

حذف دستی Claim توصیه نمی‌شود، چون Worker خودش Claim منقضی‌شده را بازیابی می‌کند.

### Dataset قرنطینه شده است

علت، عبور نسبت Missing و Mismatch از ۲٪ در Reconciliation است.

کنترل:

```sql
SELECT
  id,
  dataset_id,
  checked,
  missing,
  mismatched,
  action,
  started_at
FROM reconciliation_runs
ORDER BY started_at DESC
LIMIT 20;
```

تا زمانی که علت اختلاف روشن نشده، `status` Dataset نباید دستی به `active` برگردد.

### Calibration بلافاصله Stale می‌شود

علت‌های ممکن:

1. Dataset بعد از Backtest تغییر کرده است.
2. Candle قدیمی خارج پنجره Finality با داده متفاوت دیده شده است.
3. Checksum اجرای Backtest با Checksum فعلی Dataset برابر نیست.

## ادامه بخش ۲۴. عیب‌یابی

### Calibration بلافاصله Stale می‌شود

علت‌های ممکن:

1. Dataset بعد از Backtest تغییر کرده است.
2. Candle قدیمی خارج پنجره Finality با داده متفاوت دیده شده است.
3. Checksum اجرای Backtest با Checksum فعلی Dataset برابر نیست.

کنترل:

```sql
SELECT
  sc.id,
  sc.data_checksum AS calibration_checksum,
  md.checksum AS dataset_checksum,
  sc.is_stale,
  sc.calibrated_through,
  md.last_ts
FROM strategy_calibrations sc
JOIN market_datasets md
  ON md.id = sc.dataset_id
ORDER BY sc.created_at DESC;
```

Calibration قدیمی نباید با تغییر دستی `is_stale` دوباره فعال شود. مسیر صحیح:

1. Backfill و Reconciliation Dataset کامل شود.
2. Dataset از قرنطینه خارج باشد.
3. Backtest جدید روی Checksum فعلی اجرا شود.
4. Calibration جدید از Backtest جدید ساخته شود.
5. PAPER Plan در چرخه بعدی Calibration جدید را انتخاب کند.

### Engine با پیام Advisory Lock متوقف می‌شود

نشانه:

```text
another CTS engine worker owns the advisory lock
```

این رفتار عمدی است. تنها یک Engine Worker باید چرخه‌های PAPER را اجرا کند.

کنترل Processها:

```bash
docker compose ps engine
docker compose top engine
```

کنترل Advisory Lock در PostgreSQL:

```sql
SELECT
  locktype,
  objid,
  pid,
  granted
FROM pg_locks
WHERE locktype = 'advisory';
```

اگر Process قبلی واقعاً متوقف شده باشد، PostgreSQL قفل Session آن را خودکار آزاد می‌کند. قفل را به‌صورت دستی حذف نکنید. سرویس را یک‌بار Restart کنید:

```bash
docker compose restart engine
docker compose logs --tail=100 engine
```

### Plan در وضعیت Running است ولی Cycle ساخته نمی‌شود

موارد زیر بررسی شوند:

```sql
SELECT
  id,
  name,
  status,
  timeframe,
  account_id,
  policy_id
FROM paper_plans
WHERE status = 'running';
```

سپس Legها:

```sql
SELECT
  id,
  plan_id,
  dataset_id,
  instrument_id,
  symbol,
  strategy_code,
  strategy_version,
  horizon
FROM paper_plan_legs
ORDER BY plan_id, symbol;
```

و Dataset مرتبط:

```sql
SELECT
  id,
  name,
  symbol,
  timeframe,
  status,
  row_count,
  last_ts,
  checksum
FROM market_datasets
ORDER BY symbol, timeframe;
```

علل معمول:

| وضعیت | نتیجه |
|---|---|
| Dataset قرنطینه است | Leg با `dataset_quarantined` رد می‌شود |
| `last_ts` از آخرین کندل بسته‌شده عقب‌تر است | Leg با `bar_not_ingested` رد می‌شود |
| تاریخچه کمتر از Warmup است | Leg با `insufficient_history` رد می‌شود |
| Calibration وجود ندارد | Opportunity با `no_calibration` رد می‌شود |
| Calibration قدیمی است | Opportunity با `stale_calibration` رد می‌شود |
| Quote قدیمی است | سفارش با `stale_quote` رد می‌شود |
| Limitهای ریسک پر شده‌اند | Allocation با کد دقیق ریسک رد می‌شود |
| Signal برابر `HOLD` است | سفارش ساخته نمی‌شود، که رفتار صحیح است |

آخرین Cycleها:

```sql
SELECT
  plan_id,
  bar_ts,
  status,
  note,
  summary,
  started_at,
  finished_at
FROM plan_cycles
ORDER BY bar_ts DESC
LIMIT 50;
```

Decision Trace:

```sql
SELECT
  account_id,
  environment,
  kind,
  outcome,
  reason,
  payload,
  created_at
FROM decision_records
ORDER BY created_at DESC
LIMIT 100;
```

### Cycle در وضعیت Running باقی مانده است

Cycle براساس قید یکتای `(plan_id, bar_ts)` دوباره ساخته نمی‌شود. ابتدا مطمئن شوید Engine Process قبلی متوقف شده است:

```bash
docker compose ps engine
docker compose logs --tail=200 engine
```

Cycle نیمه‌تمام:

```sql
SELECT
  id,
  plan_id,
  bar_ts,
  status,
  started_at,
  now() - started_at AS age
FROM plan_cycles
WHERE status = 'running'
ORDER BY started_at;
```

در نسخه ۴.۲، Recovery خودکار Cycle نیمه‌تمام پیاده نشده است. برای جلوگیری از تغییر تصمیم تاریخی، Cycle نباید بدون بررسی Trace دست‌کاری شود. مسیر ایمن این است:

1. Engine متوقف شود.
2. `decision_records` همان Plan و `bar_ts` بررسی شود.
3. `orders.client_order_id` بررسی شود.
4. اگر سفارش شبیه‌سازی‌شده ساخته شده، Cycle فقط به `completed` تغییر کند.
5. اگر هیچ Decision یا Order ساخته نشده، Cycle به `failed` تغییر کند.
6. Engine دوباره اجرا شود.

کنترل سفارش همان Cycle با شناسه قطعی:

```sql
SELECT
  id,
  client_order_id,
  status,
  reject_reason,
  filled_quantity,
  avg_fill_price,
  created_at
FROM orders
ORDER BY created_at DESC
LIMIT 100;
```

### Quote قدیمی است

کنترل:

```sql
SELECT
  exchange_code,
  symbol_internal,
  bid,
  ask,
  mid,
  as_of,
  now() - as_of AS age
FROM live_quotes
ORDER BY as_of;
```

حد فعلی Quote در `app/core/constants.py` برابر ۲۰ ثانیه است. اگر Quote قدیمی است:

```bash
docker compose logs --tail=200 feed
docker compose restart feed
```

سپس وضعیت Circuit Breaker و دسترسی عمومی صرافی بررسی شود. افزایش دلخواه `MAX_QUOTE_AGE_SECONDS` توصیه نمی‌شود، چون باعث ارزش‌گذاری و اجرای شبیه‌سازی‌شده با قیمت منقضی می‌شود.

### سفارش با `below_min_qty` رد می‌شود

مقادیر Venue:

```sql
SELECT
  exchange_code,
  symbol_internal,
  tick_size,
  qty_step,
  min_qty,
  min_notional
FROM exchange_instruments
WHERE symbol_internal = 'BTC/USDT';
```

مقدار سفارش قبل از اجرا با `qty_step` رو به پایین Quantize می‌شود. اگر مقدار Quantize‌شده کمتر از `min_qty` باشد، رد سفارش صحیح است.

### سفارش با `below_min_notional` رد می‌شود

Notional محاسبه‌شده:

```text
quantized_quantity × execution_price
```

باید حداقل برابر `min_notional` باشد. سیستم برای عبور از حداقل Venue، مقدار سفارش را خودکار افزایش نمی‌دهد، چون افزایش خودکار می‌تواند Limit ریسک را نقض کند.

### سفارش با `insufficient_cash` رد می‌شود

Wallet حساب:

```sql
SELECT
  account_id,
  asset,
  available,
  locked
FROM wallets
ORDER BY account_id, asset;
```

برای سفارش BUY، هزینه کامل شامل Notional و Fee است:

```text
required_cash = quantity × price + fee
```

علاوه بر موجودی Wallet، ۲۰٪ ذخیره نقد و Limitهای Policy نیز قبل از سفارش بررسی می‌شوند.

### سفارش تکراری ساخته نمی‌شود

این رفتار عمدی است. قید زیر Idempotency را تضمین می‌کند:

```text
UNIQUE(account_id, client_order_id)
```

کنترل:

```sql
SELECT
  account_id,
  client_order_id,
  count(*)
FROM orders
GROUP BY account_id, client_order_id
HAVING count(*) > 1;
```

خروجی صحیح صفر ردیف است.

### Timeout نباید به REJECTED تبدیل شود

در این نسخه هیچ سفارش خارجی وجود ندارد، اما Enum و مدل چرخه عمر سفارش برای توسعه آینده آماده شده‌اند. هر Timeout نامشخص باید `UNKNOWN` باشد، نه `REJECTED`.

کنترل کد:

```bash
grep -RIn \
  "OrderStatus.REJECTED" \
  backend/app
```

هر استفاده باید ناشی از رد قطعی محلی مانند موجودی ناکافی، حداقل مقدار یا Risk Gate باشد. Timeout و قطع ارتباط نباید در این مسیر قرار گیرند.

### ورود موفق است ولی درخواست POST با 403 رد می‌شود

علت معمول CSRF است. مرورگر باید هر دو Cookie زیر را نگه دارد:

```text
cts_session
cts_csrf
```

و Frontend باید مقدار `cts_csrf` را در Header زیر بفرستد:

```text
X-CSRF-Token
```

کنترل در Browser DevTools:

1. Network را باز کنید.
2. درخواست POST را انتخاب کنید.
3. وجود Cookieهای Session و CSRF را بررسی کنید.
4. وجود Header `X-CSRF-Token` را بررسی کنید.
5. مطمئن شوید Frontend و API با Host سازگار اجرا می‌شوند.

مقادیر ناسازگار نمونه:

```text
Frontend: http://127.0.0.1:5173
API CORS: http://localhost:5173
```

مقادیر سازگار:

```text
Frontend: http://localhost:5173
API: http://localhost:8000
CTS_CORS_ORIGINS=http://localhost:5173
```

### CORS درخواست Frontend را مسدود می‌کند

کنترل `.env`:

```bash
grep CTS_CORS_ORIGINS .env
```

برای توسعه محلی:

```text
CTS_CORS_ORIGINS=http://localhost:5173
```

بعد از تغییر:

```bash
docker compose up -d --force-recreate api frontend
```

در Production فقط Origin دقیق پنل مجاز باشد. استفاده از `*` همراه Credential ممنوع است.

### Frontend به API متصل نمی‌شود

کنترل مقدار Build:

```bash
docker compose exec frontend \
  printenv VITE_API_BASE
```

مقدار توسعه محلی:

```text
http://localhost:8000
```

Healthcheck مستقیم:

```bash
curl -sS http://localhost:8000/api/health/live
```

لاگ Frontend:

```bash
docker compose logs --tail=100 frontend
```

### Frontend Build با TypeScript شکست می‌خورد

پاک‌سازی و Build قطعی:

```bash
cd frontend
rm -rf node_modules dist
npm install
npm run typecheck
npm run build
```

نسخه‌ها:

```bash
node --version
npm --version
npm list react react-dom vite typescript
```

Node باید از Image `node:24-alpine` یا نسخه سازگار با Vite 8 استفاده کند.

### تست‌ها به پایگاه Production متصل می‌شوند

تست‌ها فقط باید روی `cts_test` اجرا شوند. قبل از اجرا:

```bash
export CTS_DATABASE_URL="$CTS_TEST_DATABASE_URL"
```

کنترل نام پایگاه:

```bash
python - <<'PY'
import os
from sqlalchemy.engine import make_url

url = make_url(os.environ["CTS_DATABASE_URL"])
assert url.database == "cts_test", url.database
print("OK:", url.database)
PY
```

اگر نام پایگاه `cts` است، تست اجرا نشود، چون Fixture تست جدول‌ها را Drop و Create می‌کند.

### خطای Duplicate Email بین تست‌ها

پایگاه تست باید قبل از Suite خالی باشد. روش قطعی:

```bash
docker compose exec db \
  dropdb -U cts --if-exists cts_test

docker compose exec db \
  createdb -U cts cts_test
```

سپس:

```bash
cd backend
pytest -q
```

### خطای `asyncpg` یا Driver اشتباه

این پروژه از `psycopg` نسخه ۳ استفاده می‌کند. URL صحیح:

```text
postgresql+psycopg://user:password@host:5432/database
```

URL زیر برای این مخزن نادرست است:

```text
postgresql+asyncpg://...
```

### PostgreSQL NUMERIC مقدار را Round می‌کند

ستون‌های قیمت و مقدار `NUMERIC(38,18)` هستند. اگر داده ورودی بیش از ۱۸ رقم اعشار داشته باشد، PostgreSQL آن را به Scale ستون تبدیل می‌کند. Adapter باید Tick Size و Qty Step را رعایت کند. هیچ Float نباید قبل از ذخیره وارد مسیر شود.

جست‌وجوی Float در Backend:

```bash
grep -RInE \
  '\bfloat\(|Mapped\[float\]|: float\b' \
  backend/app
```

تنها Floatهای مجاز مربوط به زمان انتظار شبکه و Rate Limiter هستند، نه قیمت، مقدار، موجودی، بازده یا ریسک.

### Alembic Autogenerate اختلاف غیرمنتظره نشان می‌دهد

کنترل Metadata:

```bash
docker compose run --rm api \
  alembic check
```

اگر اختلاف وجود دارد:

1. همه مدل‌ها در `app/models/__init__.py` Import شده باشند.
2. `migrations/env.py` عبارت `import app.models` داشته باشد.
3. Database روی Revision `0001` باشد.
4. نوع ستون‌های Decimal با `NUMERIC` مدل برابر باشد.

برای نسخه پایه تازه، Migration جدید فقط بعد از تثبیت Schema ساخته شود. فایل `0001_baseline.py` برای Database موجود نباید بازنویسی شود.

### VPN قطع شده است

در میزبان:

```bash
sudo wg show
ip route show table 51820
ip rule show
```

کنترل Endpoint:

```bash
sudo wg show wg0 latest-handshakes
```

اگر Handshake قدیمی است:

```bash
sudo systemctl restart wg-quick@wg0
sudo wg show
```

سرویس Feed در زمان قطع VPN باید Fail Closed باشد. مسیر مستقیم اینترنت برای Feed نباید ایجاد شود.

### Allow-list Firewall خالی است

اجرای Resolver:

```bash
sudo bash infra/resolve_allowlist.sh
```

کنترل Set:

```bash
sudo nft list set inet cts_egress allowed_v4
```

اگر DNS شکست بخورد، Script Set قبلی را نگه می‌دارد و با خطا خارج می‌شود. Set نباید با IPهای دستی و دائمی پر شود، چون IPهای Endpoint عمومی صرافی ممکن است تغییر کنند.

### نام Bridgeهای Docker با فایل nftables متفاوت است

Compose ممکن است نام Bridge را به‌صورت خودکار بسازد. کنترل:

```bash
docker network inspect cts_internal \
  --format '{{.Options.com.docker.network.bridge.name}}'

docker network inspect cts_egress \
  --format '{{.Options.com.docker.network.bridge.name}}'
```

اگر نام‌ها خالی یا متفاوت‌اند، باید در Compose نام Bridge صریح تعیین شود:

```yaml
networks:
  internal:
    internal: true
    driver_opts:
      com.docker.network.bridge.name: br-cts-internal
  egress:
    driver: bridge
    driver_opts:
      com.docker.network.bridge.name: br-cts-egress
```

سپس شبکه‌ها بازسازی شوند:

```bash
docker compose down
docker network rm cts_internal cts_egress 2>/dev/null || true
docker compose up -d
```

این تغییر برای اعمال صحیح `infra/nftables-egress.conf` ضروری است.

---

## ۲۵. کنترل یکپارچگی مخزن

### ۲۵.۱ بررسی Syntax تمام فایل‌های Python

```bash
cd backend
python -m compileall -q app migrations tests
```

خروجی صحیح هیچ متن و Exit Code صفر است.

### ۲۵.۲ بررسی Import برنامه

```bash
cd backend

export CTS_ROLE=api
export CTS_SECRET_KEY=test-secret-key-that-is-longer-than-thirty-two-chars
export CTS_DATABASE_URL=postgresql+psycopg://cts:password@localhost:5432/cts_test

python - <<'PY'
import app.models
from app.db.base import Base
from app.main import app

assert app.title == "CTS"
assert len(Base.metadata.tables) > 0
print("tables:", len(Base.metadata.tables))
print("routes:", len(app.routes))
PY
```

### ۲۵.۳ بررسی Model و Migration

```bash
cd backend
alembic upgrade head
alembic check
```

خروجی مورد انتظار `alembic check`:

```text
No new upgrade operations detected.
```

### ۲۵.۴ بررسی ممنوعیت Float در مدل‌های مالی

```bash
grep -RInE \
  'Mapped\[float\]|Column\(Float|mapped_column\(Float' \
  backend/app \
  && exit 1 || true
```

### ۲۵.۵ بررسی نبود Live Route

```bash
grep -RInE \
  'prefix="/live"|/api/live|place_live|live_order|signed_request' \
  backend/app \
  && exit 1 || true
```

نام `live_loop.py` در این مخزن به حلقه PAPER اشاره دارد و سفارش واقعی ارسال نمی‌کند. هیچ Router با Environment `live` وجود ندارد.

### ۲۵.۶ بررسی نبود Environment در Body

```bash
cd backend
python - <<'PY'
from app.schemas import base

models = [
    value
    for value in vars(base).values()
    if isinstance(value, type)
    and hasattr(value, "model_fields")
    and value.__module__ == base.__name__
]

request_names = {
    "LoginRequest",
    "InstrumentSyncRequest",
    "DatasetCreate",
    "IngestJobCreate",
    "BacktestRequest",
    "CalibrationCreate",
    "PortfolioPolicyCreate",
    "SimulationAccountCreate",
    "ManualOrderCreate",
    "PlanLegCreate",
    "PaperPlanCreate",
    "PlanStatusChange",
}

bad = sorted(
    model.__name__
    for model in models
    if model.__name__ in request_names
    and "environment" in model.model_fields
)
assert not bad, bad
print("OK: environment is server-owned")
PY
```

### ۲۵.۷ بررسی Client Order ID

```sql
SELECT
  account_id,
  client_order_id,
  count(*)
FROM orders
GROUP BY account_id, client_order_id
HAVING count(*) <> 1;
```

خروجی صحیح صفر ردیف است.

### ۲۵.۸ بررسی ذخیره نقد

```sql
SELECT
  id,
  name,
  horizon_share_pct,
  cash_reserve_pct
FROM portfolio_policies;
```

برای Policy پیش‌فرض:

```text
long          20
mid           10
short         30
ultra_short   20
cash reserve  20
```

جمع سهم افق‌ها و ذخیره نقد نباید بیشتر از ۱۰۰٪ باشد.

### ۲۵.۹ بررسی Trace کامل

```sql
SELECT
  pp.name AS plan_name,
  pc.bar_ts,
  pc.status AS cycle_status,
  dr.kind,
  dr.outcome,
  dr.reason,
  dr.payload,
  dr.created_at
FROM paper_plans pp
JOIN plan_cycles pc
  ON pc.plan_id = pp.id
LEFT JOIN decision_records dr
  ON dr.account_id = pp.account_id
 AND dr.created_at >= pc.started_at
 AND (
   pc.finished_at IS NULL
   OR dr.created_at <= pc.finished_at
 )
ORDER BY pc.bar_ts DESC, dr.created_at;
```

برای هر Cycle باید بتوان مسیر زیر را بازسازی کرد:

```text
Dataset
→ Candle بسته‌شده
→ Regime
→ Strategy Signal
→ Calibration
→ Net Edge Score
→ Ranking
→ Risk Decision
→ Allocation
→ Simulated Order
→ Fill
→ Wallet
→ Equity Mark
```

---

## ۲۶. معیار پذیرش نسخه ۴.۲

| شناسه | معیار | روش کنترل | نتیجه لازم |
|---|---|---|---|
| A-01 | Live Trading خاموش است | Healthcheck و Constant | `false` |
| A-02 | Environment در Body نیست | Schema Inspection | صفر مورد |
| A-03 | فقط Decimal برای مالی | Grep و تست | بدون Float مالی |
| A-04 | `client_order_id` یکتا است | Constraint و SQL | صفر Duplicate |
| A-05 | Timeout برابر UNKNOWN است | Code Review | بدون تبدیل به REJECTED |
| A-06 | Feed تنها نقش دارای Egress است | Docker Inspect | فقط Feed |
| A-07 | HTTP فقط GET عمومی است | `test_net_policy.py` | Pass |
| A-08 | Credential صرافی وجود ندارد | Environment و Grep | صفر Credential |
| A-09 | Candle در حال تشکیل ذخیره نمی‌شود | Adapter Test | Pass |
| A-10 | Duplicate Candle متعارض ثبت می‌شود | Ingest Test | Conflict Trace |
| A-11 | Reconciliation اجباری قابل صف‌بندی است | API و Worker | Job فعال |
| A-12 | Dataset ناسالم قرنطینه می‌شود | Reconciliation | `quarantined` |
| A-13 | Calibration با تغییر داده Stale می‌شود | Checksum | `is_stale=true` |
| A-14 | Backtest قطعی است | Determinism Test | Checksum برابر |
| A-15 | هزینه‌ها از Edge کم می‌شوند | Scoring Test | Pass |
| A-16 | ذخیره نقد تخصیص نمی‌یابد | Allocator Test | Pass |
| A-17 | Drawdown ورودی جدید را متوقف می‌کند | Risk Test | `drawdown_halt` |
| A-18 | Quote قدیمی رد می‌شود | Quote Test | `stale_quote` |
| A-19 | سفارش PAPER موجودی واقعی ندارد | Environment Check | `paper` |
| A-20 | سفارش تکراری Idempotent است | Broker Test | ID برابر |
| A-21 | Engine هم‌زمان دو نسخه ندارد | Advisory Lock | یک Owner |
| A-22 | هر Bar فقط یک Cycle دارد | Unique Constraint | صفر Duplicate |
| A-23 | Frontend Build می‌شود | `npm run build` | Exit Code صفر |
| A-24 | Migration با مدل برابر است | `alembic check` | بدون اختلاف |
| A-25 | همه تست‌ها موفق‌اند | `pytest -q` | صفر Failure |

نسخه فقط زمانی قابل پذیرش است که هر ۲۵ معیار هم‌زمان موفق باشند.

---

## ۲۷. محدودیت‌های صریح نسخه ۴.۲

موارد زیر عمداً در نسخه ۴.۲ وجود ندارند:

1. معامله واقعی Spot.
2. API Key خصوصی صرافی.
3. امضای درخواست صرافی.
4. برداشت دارایی.
5. Margin.
6. Futures.
7. Perpetual.
8. Short Selling.
9. Testnet واقعی صرافی.
10. Redis.
11. TimescaleDB.
12. Vault.
13. NumPy.
14. pandas.
15. مدل ML در Runtime.
16. Scalping فعال.
17. Recovery خودکار Cycle نیمه‌تمام.
18. High Availability چند Engine.
19. WebSocket بازار.
20. ارسال Notification خارجی.

این موارد نقص پنهان نیستند. خارج از محدوده نسخه ۴.۲ هستند و اضافه‌کردن آن‌ها نیازمند نسخه، Migration، تست و بازبینی ایمنی مستقل است.

---

## ۲۸. توالی خاموش‌سازی ایمن

برای توقف برنامه:

```bash
docker compose stop engine
docker compose stop feed
docker compose stop api frontend
docker compose stop db
```

ترتیب مهم است:

1. ابتدا Engine متوقف می‌شود تا Cycle جدید شروع نشود.
2. سپس Feed متوقف می‌شود تا Dataset و Quote تغییر نکنند.
3. سپس API و Frontend متوقف می‌شوند.
4. در پایان Database متوقف می‌شود.

توقف کامل:

```bash
docker compose down
```

توقف کامل همراه حذف داده‌ها فقط برای محیط توسعه تازه:

```bash
docker compose down -v
```

گزینه `-v` همه داده‌های PostgreSQL را حذف می‌کند و در محیط دارای داده نباید استفاده شود.

---

## ۲۹. پشتیبان‌گیری و بازیابی

### پشتیبان‌گیری

```bash
mkdir -p backups

docker compose exec -T db \
  pg_dump \
  -U cts \
  -d cts \
  --format=custom \
  --no-owner \
  --no-privileges \
  > "backups/cts-$(date -u +%Y%m%dT%H%M%SZ).dump"
```

کنترل فایل:

```bash
pg_restore --list backups/cts-*.dump | head
```

### بازیابی در پایگاه جداگانه

```bash
docker compose exec db \
  createdb -U cts cts_restore_check

cat backups/cts-YYYYMMDDTHHMMSSZ.dump | \
  docker compose exec -T db \
  pg_restore \
  -U cts \
  -d cts_restore_check \
  --no-owner \
  --no-privileges
```

کنترل:

```bash
docker compose exec db \
  psql -U cts -d cts_restore_check \
  -c "SELECT count(*) FROM market_datasets;"
```

بازیابی آزمایشی باید دوره‌ای انجام شود. وجود فایل Backup بدون Restore Test برای پذیرش عملیاتی کافی نیست.

---

## ۳۰. Next steps

1. تمام فایل‌های سند اصلی و ادامه آن در مسیرهای مشخص‌شده نوشته شوند.
2. `.env` با Secretهای تصادفی و بدون هیچ Credential صرافی ساخته شود.
3. `python -m compileall -q app migrations tests` اجرا شود.
4. PostgreSQL و پایگاه `cts_test` ساخته شوند.
5. `alembic upgrade head` و سپس `alembic check` اجرا شوند.
6. Suite کامل `pytest -q` اجرا شود.
7. `ruff check`، `ruff format --check` و `mypy app` اجرا شوند.
8. `npm run typecheck` و `npm run build` اجرا شوند.
9. کنترل‌های ایمنی بخش ۲۳ اجرا شوند.
10. معیارهای پذیرش بخش ۲۶ یکی‌یکی ثبت شوند.
11. فقط پس از موفقیت همه معیارها، نسخه ۴.۲ در محیط DEMO، BACKTEST و PAPER فعال شود.
12. `LIVE_TRADING_SUPPORTED` در تمام مراحل `False` باقی بماند.