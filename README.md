# Aparat Downloader

دانلود ویدیو و پلی‌لیست از آپارات، با سه روش: برنامه ویندوز، داشبورد وب، و ترمینال.
Download Aparat videos and playlists - Windows app, web dashboard, or terminal.

## ویژگی‌ها / Features

- لیست دقیق پلی‌لیست و کیفیت‌های هر ویدیو از API آپارات (با نام و مدت هر ویدیو)
- نمایش نام و آدرس کانال (`https://www.aparat.com/<username>`) در پیش‌نمایش و کارت دانلود
- پوشه جدا برای هر پلی‌لیست و شماره‌گذاری فایل‌ها (`01 - ...`)
- صف دانلود، نوار پیشرفت، توقف/لغو/تلاش دوباره، محدودیت سرعت، بازه زمانی مجاز، کتابخانه و پخش‌کننده

## ساختار پروژه / Layout

| مسیر | کاربرد |
|------|--------|
| `dashboard/` | داشبورد وب (Flask) + `launcher.py` برای برنامه ویندوز |
| `cli/` | نسخه ترمینال (`aparat_cli.py`) |
| `dashboard/probe.py` | ابزار تشخیصی برای بررسی نحوه کار صفحه آپارات (فقط برای توسعه) |
| `.github/workflows/build-windows.yml` | ساخت خودکار برنامه ویندوز (فایل zip) روی GitHub |

## برنامه ویندوز / Windows app

**راه ۱ - بدون نصب چیزی (ساخت روی GitHub):**
1. در GitHub به تب **Actions** بروید و **Build Windows app** را انتخاب کنید.
2. **Run workflow** را بزنید و چند دقیقه صبر کنید.
3. از انتهای صفحه اجرا، فایل `AparatDownloader-windows` را دانلود کنید، از حالت فشرده خارج کنید و `AparatDownloader.exe` را اجرا کنید.
4. برای نسخه رسمی: `git tag v0.2` و `git push --tags` فایل zip را در بخش **Releases** هم می‌گذارد.

**راه ۲ - ساخت روی کامپیوتر خودتان:** `dashboard\build_windows.bat` (Python 3.10+ لازم است).

نکته‌ها: مرورگر Microsoft Edge یا Chrome لازم است. فایل‌ها به‌صورت پیش‌فرض در `Videos\Aparat` ذخیره می‌شوند.
`ffmpeg.exe` کنار برنامه فقط برای حالت پشتیبان HLS لازم است (دانلود عادی mp4 به آن نیاز ندارد).

## داشبورد از روی کد / Dashboard from source (Windows)

1. Python 3.10+ و Edge یا Chrome.
2. دوبار کلیک روی `dashboard\start.bat`، سپس http://127.0.0.1:8765

## ترمینال / CLI

```
cd cli
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python aparat_cli.py
```

## نحوه کار / How it works

- لیست پلی‌لیست و کیفیت‌ها از API خود آپارات خوانده می‌شود (آدرس‌ها با `probe.py` پیدا شده‌اند).
- اگر API جواب ندهد، با یک مرورگر مخفی (Playwright با Edge/Chrome نصب‌شده) لینک ویدیو گرفته می‌شود.
- دانلود با yt-dlp انجام می‌شود.

## توجه / Notes

- آپارات ممکن است ساختار خود را تغییر دهد؛ در این صورت بخش‌هایی از برنامه نیاز به اصلاح دارد.
- فقط محتوایی را دانلود کنید که اجازه‌اش را دارید و قوانین سایت را رعایت کنید.
- این پروژه با داده‌های نمونه آزمایش شده و ممکن است باگ داشته باشد.
