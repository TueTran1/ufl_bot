# UFL Student Assistant Bot v4

Telegram bot + Mini App that monitors `sinhvien.ufl.udn.vn` and pushes instant alerts on grade and certificate changes.

**Stack:** Python 3.12 · async Playwright · Flask · SQLite · Gemini AI (REST)

---

## What was fixed in v4 (the login bug)

The reference bot's `scraper_worker.py` reveals the exact login mechanism the portal uses — all previous versions got this wrong:

| What | Reference bot | v1–v3 (broken) | v4 (fixed) |
|---|---|---|---|
| Login endpoint | `POST /DangNhap/SaveToken` | Generic form POST | ✅ `POST /DangNhap/SaveToken` |
| Form fields | `Role=0, UserName, Password` | `username, password` (guessed) | ✅ `Role=0, UserName, Password` |
| Required header | `X-Requested-With: XMLHttpRequest` | Missing | ✅ Added |
| Field name fallback | `#txtTaiKhoan`, `#txtMatKhau` | `#username`, `#password` | ✅ Exact selectors |
| Verification | `student_id in page.content()` | DOM element check | ✅ Same check |
| Session reuse | Saves+injects cookies | No cookie reuse | ✅ Saves+reuses |
| Playwright mode | `async_playwright` | `sync_playwright` | ✅ `async_playwright` |
| Resource blocking | Aborts images/fonts/css | None | ✅ Same route interceptor |
| Crypto key derivation | `SHA-256(secret)` | `PBKDF2(secret)` | ✅ `SHA-256(secret)` |

---

## Project layout

```
ufl-bot/
├── main.py                  # Entry point — bot + async loop + scheduler + webapp
├── src/
│   ├── config.py            # Settings (SECRET_KEY matches reference bot naming)
│   ├── utils/crypto.py      # AES-256-GCM, SHA-256 key derivation (ref-compatible)
│   ├── db/database.py       # SQLite schema identical to reference bot
│   ├── scraper/scraper.py   # Async Playwright: SaveToken login + grade extraction
│   ├── bot/bot.py           # Raw HTTP Telegram bot, same callback_data as ref bot
│   ├── ai/gemini.py         # Gemini 1.5 Flash via direct REST
│   └── webapp/server.py     # Flask Mini App + /api/me + /api/refresh
├── requirements.txt
├── Dockerfile
├── docker-compose.yml
└── .env.example
```

---

## Setup

### 1 — Configure

```bash
cp .env.example .env
```

Fill in `.env`:

| Variable | Required | Notes |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | ✅ | From [@BotFather](https://t.me/BotFather) → `/newbot` |
| `SECRET_KEY` | ✅ | `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `GEMINI_API_KEY` | ❌ | [aistudio.google.com](https://aistudio.google.com) — leave blank to disable AI |
| `WEBAPP_PUBLIC_URL` | ❌ | HTTPS URL of your server — needed for Mini App buttons |

> **Mini App requires HTTPS.** For local dev use [ngrok](https://ngrok.com):
> ```bash
> ngrok http 8080
> # Set WEBAPP_PUBLIC_URL=https://abc123.ngrok.io
> ```

### 2 — Run

**Docker (recommended)**
```bash
docker-compose up -d --build
docker-compose logs -f
```

**Direct**
```bash
pip install -r requirements.txt
playwright install chromium
python main.py
```

**PM2 on VPS**
```bash
pip install -r requirements.txt && playwright install chromium --with-deps
pm2 start main.py --name ufl-bot --interpreter python3
pm2 save && pm2 startup
```

---

## Commands

| Command | Description |
|---|---|
| `/start` | Welcome + Mini App button |
| `/login StudentID Password` | Login — message deleted immediately |
| `/grade` | Interactive grade menu (📊 / ✅ / ⏳ / 📜 inline buttons) |
| `/info [all\|value\|empty]` | Student profile filtered by field type |
| `/sync` | Force immediate data sync |
| `/logout` | Delete your account from bot |
| `/help` | Command guide |
| _(any text)_ | AI Q&A via Gemini |

---

## How login works (the fix explained)

The UFL portal does **not** use a standard HTML form POST. It uses an AJAX endpoint:

```
POST https://sinhvien.ufl.udn.vn/DangNhap/SaveToken
Content-Type: application/x-www-form-urlencoded
X-Requested-With: XMLHttpRequest

Role=0&UserName=<student_id>&Password=<password>
```

This call is made **within the Playwright browser context** using `page.context.request.post()`, so the session cookies it sets are automatically available for all subsequent page navigations in that same context.

After the API call, the scraper navigates to `INFO_URL` and checks `student_id in page.content()` to verify. If that fails, it falls back to filling `#txtTaiKhoan` and `#txtMatKhau` directly (UI form login).

---

## How the sync pipeline works

```
/login typed
    │
    ▼
credentials saved to DB immediately
message deleted from Telegram
"Verifying..." sent to user
    │
    ▼
sync_trigger(chat_id) called in daemon thread
    │
    ▼
asyncio.run_coroutine_threadsafe → async scraper loop
    │
    ├── inject saved session cookies
    ├── navigate to SCHEDULE_URL
    ├── detect login page (#txtTaiKhoan or /DangNhap in URL)
    ├── POST /DangNhap/SaveToken  ← THE FIX
    ├── verify student_id in page content
    ├── save fresh cookies to DB
    ├── scrape INFO_URL → save last_info
    ├── scrape GRADE_URL → extract_grade_data() → save last_grades + hash
    └── scrape SCHEDULE_URL → tomorrow's classes
    │
    ▼
notify_fn(chat_id, message) called for each change
    │
    ▼
bot.notify() → Telegram sendMessage
```

On subsequent syncs (every 30 min by default), saved cookies are injected first — so login is usually skipped entirely.

---

## Mini App

Opens at `WEBAPP_PUBLIC_URL/app?token=SESSION_TOKEN`.

Tabs:
- **📊 Tổng quan** — GPA cards, all summary fields, credit progress bar
- **📚 Môn học** — Grade table with search + semester filter pills
- **📜 Chứng chỉ** — Completion progress + status per certificate
- **📖 Chưa học** — Pending subjects grouped by semester

The **🔄 Sync** button triggers `/api/refresh` and reloads after 10 seconds.

---

## Security

- Passwords encrypted **AES-256-GCM**, key = `SHA-256(SECRET_KEY)`
- `/login` message deleted before any processing
- Session cookies stored encrypted-at-rest in SQLite (via the encrypted password chain)
- Mini App session tokens expire after 24 hours
- Non-root Docker user
- Playwright blocks all images/fonts/CSS to minimize attack surface and memory use
