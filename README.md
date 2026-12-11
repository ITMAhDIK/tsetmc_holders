# tsetmc-holdings — Phase 1: تاریخچه‌ی مالکیت سهامداران TSETMC

یک Data Pipeline دقیق برای:

`Company → Shareholders → Shareholder ID → Historical Holdings → Daily Price → Market Value → Daily Change → Corporate Actions`

بدون سیگنال، امتیاز، پیش‌بینی یا رتبه‌بندی. اصل حاکم: **داده‌ی سهامدار حدس زده نمی‌شود؛ از منبع واقعی خوانده و قابل ردیابی ذخیره می‌شود.**

---

## ۰) وضعیت راستی‌آزمایی (لطفاً اول این بخش را بخوانید)

محیطی که این پروژه در آن ساخته شد **به TSETMC دسترسی نداشت**؛ بنابراین هیچ درخواست زنده‌ای زده نشده. ساختار endpointها از دو منبع استخراج شد:

1. **نمونه پاسخ‌های واقعی ضبط‌شده** در تست‌های کتابخانه‌ی متن‌باز `5j9/tsetmc` (برچسب `recorded_sample`)؛ parser دقیقاً روی همین ساختار نوشته شده.
2. فهرست‌های مستند جامعه/کتابخانه‌ها بدون نمونه پاسخ (برچسب `documented`).

تست‌های این پروژه با یک **سرور جعلی داخل پروسه** (داده‌ی ساختگی، با همان شکل پاسخ‌ها) منطق کد را ثابت می‌کنند؛ **ثابت نمی‌کنند** که سایت زنده هنوز همین‌طور جواب می‌دهد. قبل از اجرای انبوه:

```bash
python tools/discover.py <نماد>                       # ساختار واقعی را چاپ و پاسخ خام را ذخیره می‌کند
python tools/discover.py <نماد> --check-url "https://old.tsetmc.com/Loader.aspx?ParTree=151311&i=30714151942396396"
```

اگر ساختار عوض شده باشد، parser با `ParseError` **بلند** خطا می‌دهد و به‌جای «صفر ردیف» چیزی بی‌صدا از دست نمی‌رود.

> اگر خارج از ایران هستید ممکن است `cdn.tsetmc.com` درخواست را رد کند (گزارش کتابخانه‌های ثالث). گزینه‌ی `--proxy` وجود دارد. رعایت قوانین/robots سایت با شماست؛ pipeline با throttle و cache فشار را کم نگه می‌دارد.

---

## ۱) داده از کجا می‌آید (Endpointها)

پایه: `https://cdn.tsetmc.com/api/` (و برای تاریخچه‌ی قدیمی `https://old.tsetmc.com/tsev2/data/`)

| نقش | مسیر | وضعیت |
|---|---|---|
| جست‌وجوی نماد | `Instrument/GetInstrumentSearch/{text}` | documented |
| لیست همه‌ی نمادها (`--all`) | `ClosingPrice/GetMarketWatch?...` | recorded_sample |
| هویت نماد (cIsin، تعداد سهام فعلی) | `Instrument/GetInstrumentIdentity/{insCode}` | documented |
| قیمت‌های روزانه = تقویم روز معاملاتی | `ClosingPrice/GetClosingPriceDailyList/{insCode}/0` | recorded_sample |
| تعدیل قیمت | `ClosingPrice/GetPriceAdjustList/{insCode}` | recorded_sample |
| تغییر تعداد سهام شرکت (افزایش سرمایه) | `Instrument/GetInstrumentShareChange/{insCode}` | documented (کلید wrapper دیده نشده) |
| سهامداران فعلی | `Shareholder/GetInstrumentShareHolderLast/{insCode}` | recorded_sample |
| سهامداران در یک روز | `Shareholder/{insCode}/{YYYYMMDD}` | recorded_sample |
| تاریخچه‌ی یک سهامدار | `Shareholder/GetShareHolderHistory/{insCode}/{shareHolderShareID}/{days}` | recorded_sample |
| سایر سهم‌های سهامدار | `Shareholder/GetShareHolderCompanyList/{shareHolderShareID}` | recorded_sample |
| تاریخچه‌ی قدیمی | `ShareHolder.aspx?i={holderCode},{cIsin}` | recorded_sample |

نکات مهم دیده‌شده در نمونه‌ها:

* پاسخ `Shareholder/{insCode}/{D}` در نمونه‌ی ضبط‌شده **دو تاریخ** داشت (D و روز بعد). pipeline هر ردیف را با `dEven` خودش ثبت می‌کند و ردیف‌های تکراری را ادغام می‌کند.
* ردیف‌های `GetShareHolderHistory` **هیچ هویتی ندارند** (`shareHolderID=0`، نام `null`)؛ هویت از پارامتر درخواست می‌آید.
* مستندات جامعه پارامتر سوم تاریخچه را `:DEven/:Top` می‌نویسد، اما کتابخانه و تستش آن را «تعداد روز» استفاده می‌کنند. ما `days` را (`--history-days`، پیش‌فرض 100000) می‌فرستیم. **عمق واقعی تاریخچه را `discover.py` چاپ می‌کند** (`history depth ...`).

---

## ۲) `shareholder_id` دقیقاً چیست؟

TSETMC در ردیف سهامداران **دو شناسه‌ی عددی متفاوت** می‌دهد و هرگز از روی نام ساخته نمی‌شوند:

| ستون `id_scheme` | فیلد TSETMC | کجا پر است |
|---|---|---|
| `holder_id` | `shareHolderID` | `Shareholder/{insCode}/{date}` (در نمونه‌ی صندوق‌ها در لیست «آخرین» صفر بود) |
| `share_id` | `shareHolderShareID` | `GetInstrumentShareHolderLast`؛ کلید endpointهای تاریخچه و سایر سهم‌ها (یک تست ثالث یادداشت کرده «ممکن است گاهی عوض شود») |

* هر دو **verbatim** ذخیره می‌شوند؛ کلید هویت `(id_scheme, shareholder_id)` است. اگر `shareHolderID>0` همان، وگرنه `shareHolderShareID`.
* دو شناسه فقط وقتی به هم وصل می‌شوند که **خود منبع هر دو را در یک ردیف** بدهد (`shareholder_id_links`, basis `same_source_row`).
* ردیف بدون هیچ شناسه‌ی معتبر ذخیره **نمی‌شود** و در `validation_issues` (`missing_shareholder_id`) ثبت می‌شود.

**لینک نمونه‌ی شما** (`ParTree=151311&i=30714151942396396`): سایت را نتوانستم باز کنم (robots)، پس تأیید قطعی ندارم؛ اما در همه‌ی نمونه‌های دیده‌شده `i=` در `Loader.aspx` **کد نماد (insCode)** است (۱۴ تا ۱۷ رقم) و شناسه‌ی سهامدار عددی کوچک‌تر (حداکثر حدود ۹ رقم) است. این مقدار را به‌عنوان `shareholder_id` ذخیره نکنید؛ با `--check-url` در یک درخواست راستی‌آزمایی می‌شود.

**نوع سهامدار**: TSETMC در این endpointها فیلد حقیقی/حقوقی نمی‌دهد. اسم افراد حقیقی با برچسب «شخص حقیقی» ماسک می‌شود؛ پس `individual` فقط وقتی که نام همین برچسب است، وگرنه `legal`، و `unknown` وقتی نام نیست (`shareholder_type_source` ثبت می‌شود). این یک ویژگی **استنتاجی مستند** است، نه کلید هویت.

## ۳) Identity Resolution

1. `shareholder_id` از منبع → 2. شناسه‌ی غیرقابل‌تغییر خاص منبع → 3. (فقط اگر شناسه‌ای نباشد) هیچ تطبیق خودکاری انجام نمی‌شود؛ ردیف قرنطینه می‌شود.

* نام‌های «بانك صادرات ايران» / «بانک صادرات ایران» / «بانک صادرات» با یک شناسه → **یک** هویت؛ نام‌ها در `shareholder_names` با تاریخ اولین/آخرین مشاهده ثبت می‌شوند و تغییر نام در `validation_issues` (info) می‌آید.
* همان نام با شناسه‌های متفاوت → **جدا** می‌مانند.
* مورد مشکوک (نام نرمال‌شده یکسان + سهام دقیقاً برابر در ≥۲ تاریخ، بین دو `id_scheme`) فقط در `identity_link_candidates` با وضعیت `unconfirmed` ثبت می‌شود؛ **هرگز خودکار ادغام نمی‌شود**. افراد ماسک‌شده هرگز کاندید نمی‌شوند.
* بررسی‌های کمکی: جمع درصدها >۱۰۰ (نشانه‌ی شمارش دوباره).

## ۴) تاریخچه چگونه ساخته می‌شود

1. نماد → `insCode`/`cIsin` (تطبیق دقیق نماد؛ چند نتیجه = خطا، نه حدس).
2. **روز معاملاتی واقعی** = روزی که در لیست قیمت‌ها رکورد دارد و حداقل یک معامله (`zTotTran>0`) دارد. هیچ روزی مصنوعی ساخته نمی‌شود.
3. کشف سهامداران: «سهامداران فعلی» + عکس‌های تاریخی `Shareholder/{insCode}/{date}` طبق `--snapshot-mode`:
   * `none` فقط فعلی‌ها؛ `sparse` (پیش‌فرض) روز اول/آخر + هر `--snapshot-step` روز + دو طرف هر رویداد سرمایه‌ای؛ `full` هر روز معاملاتی (سنگین).
   * **محدودیت**: سهامداری که فقط بین دو تاریخ نمونه‌برداری‌شده در لیست بوده، کشف نمی‌شود. این در `metadata` ثبت می‌شود و ادعای کامل‌بودن نمی‌کند.
4. تاریخچه‌ی هر سهامدار: `api` (با `shareHolderShareID`) و در صورت نبود، `legacy` (با `shareHolderID` + `cIsin`؛ **این تناظر کد قدیمی تأییدنشده است**). شکست = `data_gaps` با علت، نه داده‌ی ساختگی.
5. اگر منابع روی یک تاریخ اختلاف داشتند: اولویت `api_history > legacy_history > snapshot` و `source_conflict`.

### تغییر تعداد سهام
`shares_change = shares − previous_shares`؛ `shares_change_percent = (…)/previous×100` و اگر `previous=0` → `NULL` (بدون تقسیم بر صفر).
`change_type`: `new | increase | decrease | unchanged | removed`.

* `previous` = آخرین مشاهده‌ی **همان سهامدار**. اگر بین دو مشاهده روز معاملاتیِ بدون مشاهده بود، فاصله در `gap_trading_days` و `note` گزارش می‌شود (پر نمی‌شود).
* **`missing != zero`**: وقتی سهامدار از عکسِ بعدیِ لیست غایب است و هیچ منبع دیگری برای آن روز ندارد، ردیف `removed` با `shares = NULL`, `data_available = 0` ساخته می‌شود؛ هرگز 0. بازگشتِ بعدی `new` است با `previous = NULL` (وضعیت قبلی نامعلوم، نه صفر).
* اولین مشاهده `new` است؛ اگر تاریخچه‌ی TSETMC کوتاه‌تر از عمر شرکت باشد، یعنی «اولین داده‌ی موجود» (در `note`).

## ۵) قیمت و ارزش روز

`market_value = shares × price` با `Decimal` (بدون خطای float). قیمت پیش‌فرض **قیمت پایانی رسمی همان روز** (`pClosing`)، خام و تعدیل‌نشده؛ گزینه‌ی `--price-field pDrCotVal` = آخرین معامله. اگر آن روز قیمت قابل‌استفاده نباشد، `price`/`market_value` = `NULL` و علت در `note` (carry-forward یا interpolation نداریم).

> تطبیق تاریخ: ردیف سهامدار با برچسب `dEven` خود TSETMC به قیمتِ همان برچسب وصل می‌شود. اینکه برچسب دارایی با روز معامله‌ی مربوط یکی است **تأیید نشده** و در `metadata` Excel هم آمده.

## ۶) درصد مالکیت

* `ownership_percent` = مقدار خود TSETMC (`perOfShares`) — اصلی.
* `ownership_percent_calc = shares / total_company_shares × 100` و `ownership_diff`. کل سهام روز از رویدادهای `GetInstrumentShareChange` ساخته می‌شود (فرض مستند: رویداد با تاریخ D از D به بعد اعمال می‌شود) و `total_shares_basis` منبع را می‌گوید. اگر feed رویداد خراب بود → `unavailable`، نه حدس.
* اختلاف بیش از `percent_tolerance` (۰٫۰۵ واحد درصد) → `ownership_mismatch`.

## ۷) رویدادهای سرمایه‌ای

* `capital_increase` / `capital_decrease` از تغییر تعداد کل سهام شرکت. فید TSETMC نمی‌گوید افزایش سرمایه است یا سهام جایزه یا تجزیه (در `detail` نوشته شده).
* هر ردیفی که پنجره‌ی تغییرش (`previous_date < event ≤ date`) رویداد را دربرگیرد: `corporate_action`, `corporate_action_date`, `corporate_action_ratio` می‌گیرد. **خود تغییر دست‌نخورده می‌ماند** (نمی‌دانیم چه بخشی «واقعی» بوده؛ در افزایش سرمایه‌ی حق‌تقدمی هر سهامدار متناسب نمی‌شود).
* `price_adjustment` (تعدیل قیمت؛ شامل سود نقدی/حق‌تقدم) جدا ثبت می‌شود و شمار سهام سهامداران را تغییر نمی‌دهد.
* تطبیق: اگر سهم/درصد، کل سهام ضمنی را >۲٪ جابه‌جا کند ولی رویدادی در feed نباشد → `unexplained_total_shares_change`.
* جهش ≥ `--anomaly-ratio` (پیش‌فرض ۱۰ برابر) بدون رویداد → `anomaly_flags=suspicious_jump` + issue.

## ۸) Threshold

TSETMC فقط سهامداران عمده را نشان می‌دهد. **آستانه‌ی دقیق را من تأیید نکردم** (یک کتابخانه‌ی ثالث «بالای ۱٪» می‌نویسد). نبودن در لیست ≠ صفر. اگر تاریخچه‌ی کامل برای همه در دسترس نباشد، چیزی extrapolate نمی‌شود.

## ۹) نصب و اجرا

```bash
python -m venv .venv && source .venv/bin/activate      # ویندوز: .venv\Scripts\activate
pip install -r requirements.txt

python main.py --symbol فملی                            # یک نماد
python main.py --symbol فملی --from-date 1398-01-01
python main.py --symbol فملی --to-date 1405-07-05
python main.py --symbol فملی --force-refresh            # نادیده‌گرفتن cache و checkpoint
python main.py --symbol فملی --update                   # آپدیت افزایشی: نماد کامل دوباره وارد می‌شود و فقط تاریخ‌های بدون پوشش و اخیر درخواست می‌شوند (نه کل تاریخچه)
python main.py --all [--limit 50]                       # همه‌ی نمادها (resume خودکار)؛ دانلود تک‌پروسه است (موازی حذف شد ۲۰۲۶-۱۱-۱۱)
python main.py --symbol فملی --export-only              # فقط Excel از دیتابیس، بدون شبکه
python main.py --discover-equities                      # طبقه‌بندی بورس/فرابورس و ذخیره‌ی universe (بدون دانلود)
python main.py --download-equities [--limit 50]         # دانلود universe واجدشرایط + Excel فوری هر نماد
python main.py --resume-equities                        # ادامه‌ی دانلود؛ نماد کامل رد می‌شود، Excel گمشده ساخته می‌شود
python main.py --export-pending                         # فقط Excel نمادهای کاملِ بدون Excel، بدون شبکه
python main.py --symbol فملی --snapshot-mode full --proxy http://host:port
```

* **Cache**: همه‌ی پاسخ‌ها (zlib) در `http_cache`؛ تاریخ‌های گذشته برای همیشه، داده‌ی «آخرین» ۱۲ ساعت.
* **Rate limit**: فاصله‌ی `--min-interval` (۰٫۳ث) با jitter، timeout، retry با exponential backoff، احترام به `Retry-After`، session مشترک، User-Agent، لاگ هر درخواست در `fetch_log`.
* **Resume**: `symbol_progress` + cache. نمادهای کامل‌شده با پارامتر یکسان رد می‌شوند (بدون هیچ درخواست)، مگر `--force-refresh`. قطع وسط نماد → اجرای دوباره از cache ادامه می‌دهد.
* **آپدیت افزایشی (`--update`)**: نماد کامل‌شده به‌جای رد شدن، دوباره وارد می‌شود ولی همه‌ی قوانین پوشش سر جایشان می‌مانند: تاریخ‌های قدیمیِ پوشش‌دار (اسنپ‌شات قدیمی‌تر از ۵ روز و History قدیمی‌تر از ۲ روز، با وضعیت ok/empty) بدون درخواست رد می‌شوند و فقط تاریخ‌های بدون پوشش، ناموفق، منقضی‌شده از cooldown و غیرنهایی درخواست می‌شوند. این پرچم جزو `params_hash` نیست، پس اجرای عادی بعدی هنوز نماد را رد می‌کند. دو محدودیت ساختاری هست و عمداً عوض نشده‌اند: قیمت‌ها با یک اندپوینت لیست کامل می‌آیند (پارامتر بازه ندارد) و تاریخچه‌ی سهامداران برای هر سهامدار فعلی دوباره درخواست می‌شود (چون سری کامل برمی‌گرداند و تنها راه رسیدن ردیف‌های جدید همان سهامدار است)؛ ساخت خروجی و فایل اکسل هم همچنان کامل است. `--update` با `--force-refresh` (نقطه‌ی مقابل آن)، `--recover-history` و `--export-only` قابل ترکیب نیست.
* **دانلود موازی حذف شد (۲۰۲۶-۱۱-۱۱، به درخواست کاربر)**: `--workers N` قبلاً `--all` را بین چند پروسه‌ی worker تقسیم می‌کرد، ولی نوشتن هم‌زمان چند پروسه روی یک دیتابیس SQLite مدام با خطای «database is locked» می‌مرد (یک پروسه قفل نوشتن را در یک تراکنش چند هزار ردیفی نگه می‌داشت و ۳۰ ثانیه‌ی busy timeout تمام می‌شد)، پس دانلود دوباره تک‌پروسه شد. `--workers` بزرگ‌تر از ۱ رد می‌شود (خطا با پیام روشن) و `--shard-file` دیگر وجود ندارد. فهرست نمادها هنوز قبل از پردازش از گیت واجد شرایط بودن عبور می‌کند، پس عدد «N نماد» فقط سهام عادی واجد شرایط را می‌شمرد — آپشن‌ها، صندوق‌ها و بقیه‌ی ابزارهای غیرسهمی اصلاً وارد ران یا شمارش نمی‌شوند (نماد تازه‌لیست‌شده اول از روی متادیتا طبقه‌بندی و بعد نگه داشته یا حذف می‌شود). خط‌های `[i/N]` در همان یک لاگ، نمایش پیشرفت هستند.
* **نوشتن دسته‌ای به‌صورت تکه‌تکه (۲۰۲۶-۱۱-۱۱، رفع «database is locked»)**: نوشتن‌های حجیم در `database/repository.py` (سهام‌های تاریخی، داده‌ی روزانه، روزهای معاملاتی، هلدینگ‌ها) به‌جای یک تراکنش برای کل دسته، هر ۵۰۰ ردیف یک بار commit می‌شوند؛ پس هیچ نوشتی قفل را بیشتر از چند ثانیه نگه نمی‌دارد و یک پروسه‌ی دیگر (دانلود هم‌زمان، یا نوشتن کش یک پاسخ) همیشه سر وقت وارد می‌شود. اگر یک دسته وسط کار خطا بدهد، تکه‌های قبلی ذخیره می‌مانند و اجرای دوباره‌ی مرحله ردیف‌های جاافتاده را کامل می‌کند (همه‌ی این نوشتن‌ها idempotent هستند) و هیچ ورک‌بوکی تا کامل‌شدن build صادر نمی‌شود، پس جدول ناقص هرگز به خروجی نمی‌رسد. اتصال دیتابیس هنوز ۳۰ ثانیه برای قفل صبر می‌کند (پایلوت B در ۲۰۲۶-۱۱-۰۷ نشان داد ۵ ثانیه‌ی پیش‌فرض SQLite وقتی پروسه‌ی دیگر یک تراکنش چند هزار ردیفی را نگه می‌دارد، نویسنده را با خطای «database is locked» می‌کشد).
* **لاگ**: کنسول + `data/logs/pipeline.log`. خطاها (`symbol`, `shareholder`, `endpoint`, `date`, `error`, `retry_count`) در `fetch_log` / `validation_issues` / `data_gaps` و شیت `errors`.

## ۱۰) خروجی Excel

`output/<نماد>_<insCode>.xlsx` با شیت‌های: `shareholders`, `holdings_history`, `corporate_actions`, `errors`, `metadata` (+ `identity_candidates`, `other_holdings` در صورت وجود).

* ۱۸ ستون اول `holdings_history` همان ستون‌های درخواستی شماست؛ ستون‌های اضافه (`id_scheme`, `date_gregorian`, `previous_date`, `gap_trading_days`, `ownership_percent_calc`, `total_shares_basis`, `anomaly_flags`, `data_available`, `note`, …) بعد از آن‌اند.
* تعداد سهام/ارزش: عدد صحیح کامل با فرمت `#,##0` (نه `241.481 B`). تاریخ نمایشی شمسی (`1398/08/14`)، تاریخ میلادی کنارش. شناسه‌های ≥۱۰^۱۵ به‌صورت متن نوشته می‌شوند تا رقمی گم نشود.
* بیش از ۱ میلیون ردیف → شیت ادامه (`holdings_history_2`).

نمونه (داده‌ی تست، نه بازار واقعی):

| date | shareholder_id | shares | price | market_value | previous_shares | shares_change | change_type |
|---|---|---|---|---|---|---|---|
| 1398/08/14 | 27549509 | 140000 | 245 | 34,300,000 | | | new |
| 1398/08/15 | 27549509 | 140000 | 250 | 35,000,000 | 140000 | 0 | unchanged |

## ۱۰-الف) سهام بورس و فرابورس (Equities workflow)

فقط سهام پذیرفته‌شده‌ی بورس تهران (TSE) و فرابورس ایران (IFB) دانلود می‌شوند؛ صندوق‌ها، اوراق بدهی، اختیار، آتی و سایر ابزارها کنار گذاشته می‌شوند.

* **شناسایی**: ردیف‌های market watch بازار/نوع ندارند. طبقه‌بندی فقط از شواهد واقعی استفاده می‌کند: سیگنال ETF در `GetInstrumentInfo` (`etfIssuedUnit`/`nav`) → صندوق و حذف؛ و `flowTitle` (برچسب تابلو) فقط وقتی TSE/IFB محسوب می‌شود که عملگر آن را در فایل `equity_markets.json` (کنار `main.py`) به‌صورت `{"flow_title_markets": {"<برچسب>": "TSE"|"IFB"|"IFB_BASE"|"OTHER"}}` تأیید و ثبت کرده باشد. برچسب ثبت‌نشده یا غایب → `review` و حذف از universe، نه شمول خاموش؛ تنها استثنا نمادی است که هیچ برچسبی ندارد و از روی `flow` بازار به TSE/IFB/پایه نگاشت می‌شود. نوع ابزار (اختیار، صندوق، اوراق بدهی، حق تقدم، آتی، کالا) همیشه بر بازار غلبه می‌کند. گزارش کشف، همه‌ی مقادیر `flowTitle` مشاهده‌شده را چاپ می‌کند تا عملگر آن‌ها را راستی‌آزمایی کند.
* **محدودیت شناخته‌شده**: با فیلدهای فعلی، حق‌تقدم روی تابلوی سهامی از سهم عادی قابل‌تفکیک نیست، مگر اینکه `flowTitle` متفاوتی داشته باشد و به OTHER نگاشت شود.
* **خروجی**: `output/TSE/<نماد>_<insCode>.xlsx` و `output/IFB/<نماد>_<insCode>.xlsx`؛ هر نماد بلافاصله پس از تکمیل دانلودش صادر می‌شود (نه در پایان کل batch). نام فایل `insCode` دارد، پس نمادهای تکراری روی هم نمی‌افتند. نوشتن اتمی (فایل موقت + `os.replace`) و اعتبارسنجی (وجود، حجم، هشت شیت) قبل از ثبت وضعیت `exported` انجام می‌شود؛ خطای Excel دانلود را باطل نمی‌کند و با `--export-pending` بدون شبکه قابل‌تکرار است.
* **وضعیت**: جدول‌های `equity_universe` (طبقه‌بندی و شواهد هر نماد) و `equity_exports` (وضعیت و مسیر Excel) — افزایشی، بدون تغییر جدول‌های موجود و بدون تغییر `user_version`.
* **دروازه‌ی دانلود (gate)**: پیش از هر درخواست تاریخی، همه‌ی مسیرهای جمع‌آوری (`--all`، `--symbol`، `--recover-history`، `--download-equities`/`--resume-equities`) از یک بررسی مرکزی در `services/eligibility.py` می‌گذرند: فقط وقتی بازار TSE/IFB/پایه‌ی فرابورس باشد و نوع ابزار `ordinary_equity`، دانلود مجاز است؛ در غیر این صورت نماد با خط `SKIPPED` ثبت و پیش از هر درخواستی کنار گذاشته می‌شود و workbook هم برایش ساخته نمی‌شود. اگر فایل `equity_markets.json` غایب، خالی یا نامعتبر باشد، جمع‌آوری به‌جای بازگشت به فهرست نامحدود، اصلاً شروع نمی‌شود. `‎--discover-equities` (سرشماری فراداده) و خروجی‌های بدون شبکه از این دروازه معاف‌اند.

## ۱۱) دیتابیس (SQLite)

`companies`, `trading_days`, `shareholders` (+`shareholder_names`, `shareholder_company`, `shareholder_id_links`, `identity_link_candidates`), `shareholder_holdings` (جدول `shareholder_holdings_history` شما), `corporate_actions`, `other_holdings`, `fetch_log`, `symbol_progress`, `data_gaps`, `validation_issues`, `http_cache`, `equity_universe`, `equity_exports`.

## ۱۲) معماری Phase 2 (پیاده‌سازی نشده)

«برآیند همه‌ی سهامداران» صرفاً یک لایه‌ی مشتق روی `shareholder_holdings` است، بدون بازنویسی Phase 1:

* جدول `daily_net_flow(ins_code, date, buyers_shares, sellers_shares, net_change, n_new, n_removed, real_net, legal_net, …)` از `GROUP BY (ins_code, date)` روی `shares_change` با شرط `data_available=1` و `corporate_action IS NULL`؛ ردیف‌های `removed/new` جدا شمرده می‌شوند، نه به‌صورت صفر.
* `top_buyers/top_sellers` و تمرکز مالکیت از همان جدول و `ownership_percent`؛ تفکیک حقیقی/حقوقی با `shareholder_type`.
* **هشدار طراحی**: چون فقط سهامداران عمده دیده می‌شوند، «خالص تغییر» فقط برای سهامداران قابل‌مشاهده است، نه کل بازار؛ و هر شناسه‌ی `unconfirmed` در `identity_link_candidates` قبل از Phase 2 باید بازبینی شود تا دو بار شمرده نشود.

## ۱۳) ساختار پروژه و تست

```
main.py  config.py
providers/tsetmc/{endpoints,client,parser,models}.py
database/{sqlite,repository}.py
collectors/{companies,prices,corporate_actions,shareholders,shareholder_history,pipeline}.py
services/{identity,history,valuation,reconciliation,validation}.py
exporters/excel.py    utils/{dates,numbers,text,logging_setup}.py
tools/discover.py     tests/
```

```bash
python -m pytest tests -q        # ۶۴ تست: ارزش روز، تغییر سهام، هویت، تکراری‌ها، missing≠zero، افزایش سرمایه، مرتب‌سازی تاریخ، درصد مالکیت، Excel، retry/cache/resume
```

## ۱۴) خطاهای محتمل

| علامت | معنی / اقدام |
|---|---|
| `HttpError ... 403` پس از چند retry | IP/CDN رد می‌کند → `--proxy` یا IP ایران، `--min-interval` بیشتر |
| `ParseError: expected key ...` | ساختار پاسخ عوض شده → `tools/discover.py` و به‌روزرسانی `parser.py` |
| `SymbolNotFound / AmbiguousSymbol` | نماد دقیق نیست / چند نتیجه → `insCode` را بدهید |
| `data_gaps` با «no per-holder history available» | منبع تاریخچه برای آن سهامدار داده نداد؛ داده ساخته نشد |
| `possible_duplicate_identity` | دو شناسه شبیه یک سهامدار؛ بازبینی دستی |

---

## v2 — تغییرات پس از ممیزی (نماد زرگر)

جزئیات علت‌ها، شواهد و محدودیت‌ها: `docs/AUDIT_AND_FIXES.md`.

* **پیش‌فرض‌ها عوض شد**: `--snapshot-mode` از `sparse` به `full` (هر روز بورسی، با resume)، کل سهام هر روز از `GetInstrumentHistory`، cross-check عمق قیمت.
* **شناسه‌ها**: `shareHolderShareID` در `Shareholder/{insCode}/{dEven}` شناسه‌ی رکوردیِ متغیر است (`ondate_share_id`)، نه شناسه‌ی پایدار؛ با شواهد دقیق (همان تاریخ + همان تعداد + همان نام، یکتا و بدون تناقض) به شناسه‌ی پایدار وصل می‌شود (`shareholder_id_xref`).
* **`removed` حذف شد**: غیبت از لیست = `change_type=unknown` با `shares=NULL`؛ نه صفر، نه فروش.
* **دیتابیس**: مهاجرت v1→v2 با backup خودکار در `data/backups/` و آرشیو ردیف‌های قبلی.
* **ابزارها**: `tools/inspect_cache.py` (پاسخ خام ذخیره‌شده)، `tools/import_workbook.py` (بازسازی آفلاین از اکسل قبلی)، `tools/discover.py` (راستی‌آزمایی زنده + probe پارامتر history).
* تست: `python -m pytest tests -q` → ۹۳ تست.


## Market analytics (schema v6)

The optional BRSAPI provider adds adjusted daily candles, point-in-time industry classification snapshots, and daily individual/legal investor flows. These are separate from existing TSETMC/CODAL collectors:

- BRSAPI `Symbol.php?l18=<symbol>`: current industry/sub-industry classification (`cs_id`, `cs`, `cs_sub_id`, `cs_sub`). The observation date is retained; it is **not** treated as a verified membership start date.
- BRSAPI `Candlestick.php?type=3&l18=<symbol>`: adjusted daily candles; adjusted close is retained as a vendor type-3 total-return proxy. CODAL DPS is not added again. The exact included event types and provider back-adjustment policy are not independently verified.
- BRSAPI `History.php?type=1&l18=<symbol>`: daily individual/legal buy/sell counts, share volumes and Rial values.
- TSETMC `Index/GetIndexB2History/{indexCode}`: historical daily official benchmark levels. BRSAPI `Index.php?type=1|2|3` is stored as a latest-index snapshot, not used as the historical benchmark.

### BRSAPI configuration

Set the key in the environment. It is never written to the database, cache key, or fetch log.

PowerShell:

```powershell
$env:BRSAPI_API_KEY = "your-key"
$env:BRSAPI_DAILY_REQUEST_LIMIT = "950"
$env:BRSAPI_SERIES_REFRESH_DAYS = "10"
$env:BRSAPI_SYMBOL_REFRESH_DAYS = "90"
python main.py --download-equities --update
```

Linux/macOS:

```bash
export BRSAPI_API_KEY="your-key"
export BRSAPI_DAILY_REQUEST_LIMIT=950
export BRSAPI_SERIES_REFRESH_DAYS=10
export BRSAPI_SYMBOL_REFRESH_DAYS=90
python main.py --download-equities --update
```

The daily budget defaults to 950 requests as a safety margin. First-time history backfill continues across multiple days: successful endpoint coverage is checkpointed per instrument; adjusted candles and flows refresh every 10 days by default, and symbol master every 90 days. Fresh successful coverage is skipped even after today's request allowance is exhausted. TSETMC collection continues if BRSAPI is disabled or unavailable.

As of schema v6, each successful type-3 download is captured as one versioned batch. The active candle history for an instrument/provider is replaced atomically from that response instead of row-wise merged with previous downloads. Batch metadata records retrieval time, date span, content hash and overlap revision counts. This prevents cross-download mixing in the active series; it does not prove that BRSAPI's response is a complete history or explain why the provider may have revised older values.

### Rebuild derived analytics

```bash
python main.py --rebuild-analytics
python main.py --rebuild-analytics --limit 50
```

This command is local-only. It rebuilds raw-price return, adjusted total-return proxy, benchmark-relative strength from raw TSETMC price returns versus percentage changes in the same-market official TSETMC index-level series (21/63/126/252 sessions; the benchmark's dividend/adjustment treatment is not independently verified), cross-sectional RS ranks, and sector/subsector rotation. Group rotation keeps that price-basis RS separate from its equal-weight and previous-session market-cap-weighted type-3 adjusted-return components, investor flows, and advance/decline/flat counts. Latest-known group membership is carried forward only from its observation date until a newer observation; it is never backfilled into earlier sessions. If the date-specific eligible constituent denominator is not independently verified, group output remains marked partial.

### New schema v6 datasets

- `instrument_classification_history`, `instrument_adjusted_prices`, `instrument_investor_flow_daily`
- `market_indices`, `market_index_daily`, `brsapi_index_snapshots`
- `instrument_adjusted_price_batches`, `instrument_adjusted_price_batch_state`
- `instrument_return_daily`, `instrument_relative_strength_daily`, `group_rotation_daily`
- `brsapi_request_usage`

The symbol workbook now also includes `adjusted_prices`, `investor_flow_history`, `benchmark_history`, `instrument_returns`, `classification_history`, and `relative_strength`.


## Sector-index data provisioning (read-only)

The branch `feature/sector-index-data-provisioning` contains a read-only handoff path for the Tloomberg sector-index project. It does not calculate or publish sector indices and does not merge to `main`.

Before creating the snapshot, ensure the source database has completed the required TSETMC/BRSAPI backfill. BRSAPI adjusted candles and investor flows require `BRSAPI_API_KEY`. The pipeline stores per-instrument returns/RS and group rotation as derived tables; to refresh those stored outputs explicitly, run the local-only rebuild after collection (this writes derived rows to the operational database):

```bash
python main.py --rebuild-analytics
```


1. First, verify the live source database path, active WAL/SHM sidecars, server load and destination disk space. Use the read-only audit before creating a scoped snapshot:

```bash
python tools/sector_index_live_source_audit.py \
  --database /verified/path/tsetmc_holdings.sqlite \
  --output /safe/audit/sector-index-source.json \
  --output-md /safe/audit/sector-index-source.md
```

2. Create a scoped, WAL-consistent snapshot (never copy only the SQLite main file while WAL is active):

```bash
python tools/create_sector_index_snapshot.py \
  --source-db /verified/path/tsetmc_holdings.sqlite \
  --destination-db /safe/snapshots/sector-index-source.sqlite \
  --minimum-free-gib 1.0 --max-read-seconds 600 --max-wal-growth-mib 256
```

3. Create a selected-group sample. Repeat `--sector-code` for multiple groups; choose groups of different sizes and include one with both TSE and IFB constituents where available:

```bash
python tools/extract_sector_sample_v5.py \
  --db /safe/snapshots/sector-index-source.sqlite \
  --sector-code 27 --sector-code 28 \
  --out /safe/snapshots/sector-index-groups-27-28.sqlite
```

4. Optionally export a deterministic CSV bundle for all selected instruments:

```bash
python main.py --export-sector-index-data \
  --sector-index-snapshot-db /safe/snapshots/sector-index-source.sqlite \
  --sector-index-output-dir /safe/exports/sector-index-v1 \
  --sector-index-full-refresh
python main.py --verify-sector-index-export \
  --sector-index-output-dir /safe/exports/sector-index-v1
```

The export includes point-in-time classification observations, raw close/share evidence, BRSAPI type-3 adjusted candles with batch lineage, persisted per-instrument price/total-return calculations, instrument relative strength by benchmark/horizon, group rotation metrics, BRSAPI individual/legal investor flows, corporate-action and dividend-notice evidence, and both configured TSETMC benchmark-code histories, with their catalog names/market labels exported for reconciliation. These benchmark series are official **price indices**; no mixed-market composite benchmark is invented. These analytics are exported as persisted results with their methodology/version and quality fields; they are not recalculated or certified by the export step. Type-3 adjustment components and vendor back-adjustment behaviour remain unverified. The user/analyst must still decide the mixed-market benchmark policy, annual session count, gap/coverage thresholds, rebalance calendar, and the meaning of `p_yesterday`.
