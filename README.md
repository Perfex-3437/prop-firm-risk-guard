# Prop-Firm Risk Guard

A production-ready MVP Telegram bot that calculates **position size** and enforces **daily loss / max drawdown guardrails** for prop-firm and retail traders. It runs as a single FastAPI web service on Render's free tier, uses Gumroad license keys to unlock unlimited calculations, and stores all state in a local SQLite database.

> **Risk/lot-size calculator only. Not financial advice. Always verify with your broker/prop firm rules.**

No exchange API keys. No trade execution. No signals. Every bot output carries the disclaimer above.

---

## Features

- **Position sizing**
  - Forex: pip = `0.0001` price units, default pip value `$10` per standard lot per pip, lots always rounded **DOWN** to `0.01`.
  - Crypto/futures: quantity = risk / |entry − stop|, rounded **DOWN** to 6 decimals by default or to a user-supplied step.
- **Guardrails**
  - Daily loss tracking with an **80% warning** and a **100% stop** ("Daily loss limit breached — stop trading today").
  - Max drawdown tracked from the equity peak (not the initial balance), with the same 80% / 100% alerts.
  - `/size` blocks a trade if risk would exceed the remaining daily loss buffer or the remaining max drawdown buffer, or if either limit is already breached.
- **Free tier**: 3 valid `/size` calculations per calendar day in **WAT (UTC+1)** per chat; paid licenses are unlimited.
- **Gumroad license unlock** via `/unlock <LICENSE_KEY>`, re-verified with Gumroad at most every 24 hours the next time the user runs a command or `/status`.
- **Gumroad webhook** (`POST /webhooks/gumroad`) for sale / refund / subscription events with HMAC signature verification, immediate revocation on refunds/cancellations, and an audit log.
- **Rate limiting**: max 10 commands per minute per `chat_id` (in-memory sliding window).
- **Strict input validation** (rejects NaN, infinity, negatives, zero, and absurd values).
- **Fast webhook acknowledgement**: Telegram updates get HTTP 200 immediately and are processed in a background task.
- **Auto webhook registration** on startup using `RENDER_EXTERNAL_URL`.

---

## Project layout

| File | Purpose |
| --- | --- |
| `app.py` | FastAPI app: `/health`, Telegram webhook(s), Gumroad webhook, startup `setWebhook`, lifespan. |
| `bot.py` | Command handlers, replies, rate limiter, Telegram Bot API client, license access logic. |
| `math_engine.py` | Pure sizing, rounding, P/L, drawdown, alert and trade-block math (Decimal-based). |
| `gumroad.py` | Gumroad license verification client, webhook signature check, payload parsing/classification. |
| `db.py` | SQLite storage (`users`, `licenses`, `usage`, `webhook_events`) with atomic transactions. |
| `config.py` | `Settings` loaded from environment variables / `.env`. |
| `tests/` | Pytest suite (fake Telegram/Gumroad + httpx `MockTransport`; no network access). |
| `requirements.txt` / `requirements-dev.txt` | Runtime and test dependencies (sqlite3 is in the stdlib). |
| `render.yaml` | Render Blueprint for a free-tier Python web service. |
| `.env.example` | Template for all environment variables — contains no real secrets. |

---

## Quick start (local)

Requires Python 3.10+ (tested on Python 3.13).

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt

cp .env.example .env        # then fill in real values
uvicorn app:app --host 0.0.0.0 --port 8000
```

Check it is alive:

```bash
curl http://127.0.0.1:8000/health
# {"ok":true}
```

Run the tests (no network needed):

```bash
python -m pytest
```

To receive real Telegram updates locally, expose port 8000 over HTTPS (e.g. ngrok/cloudflared), set `RENDER_EXTERNAL_URL` to that public URL, and start the app — it calls `setWebhook` on startup. You can also send `/setwebhook` to the bot from the chat whose id is in `ADMIN_CHAT_ID`.

---

## Environment variables

| Variable | Required | Description |
| --- | --- | --- |
| `TELEGRAM_BOT_TOKEN` | Yes | Token from [@BotFather](https://t.me/BotFather). |
| `TELEGRAM_WEBHOOK_SECRET` | Yes | Random string (`A–Z a–z 0–9 _ -`, 1–256 chars). Registered as Telegram's `secret_token` and checked against `X-Telegram-Bot-Api-Secret-Token` (or the `/telegram/webhook/{secret}` path). Requests without it are rejected with 401. |
| `RENDER_EXTERNAL_URL` | Auto on Render | Public HTTPS base URL. Render sets this automatically; set it manually for tunnels/local testing. Used for startup `setWebhook` and `/setwebhook` (webhook URL = `<base>/telegram/webhook`). |
| `GUMROAD_PRODUCT_ID` | Yes (for `/unlock`) | Product ID from Gumroad (shown in the license-key block on the product's Content tab). |
| `GUMROAD_PRODUCT_PERMALINK` | Optional | Product URL or permalink slug used in upgrade messages. Full URL (`https://name.gumroad.com/l/slug`) or slug (`slug` → `https://gumroad.com/l/slug`). |
| `GUMROAD_WEBHOOK_SECRET` | Strongly recommended | Gumroad Ping signing secret. When set, `POST /webhooks/gumroad` requires a valid `X-Gumroad-Signature`; when unset, unsigned pings are accepted with a warning and only refund/revocation events are trusted immediately (activations stay pending until Gumroad API verification). |
| `ADMIN_CHAT_ID` | Optional | Your numeric Telegram chat id. Enables the admin-only `/setwebhook` command. |
| `DB_PATH` | Optional | SQLite file path (default `users.db`). |
| `LOG_LEVEL` | Optional | `INFO` by default. |
| `PORT` | Set by Render | Port used when running `python app.py`; Render passes `--port $PORT` in the start command. |
| `FREE_DAILY_LIMIT` | Optional | Free `/size` calculations per WAT day (default `3`). |
| `RATE_LIMIT_MAX_COMMANDS` / `RATE_LIMIT_WINDOW_SECONDS` | Optional | Per-chat rate limit (defaults `10` per `60` seconds). |
| `LICENSE_TTL_HOURS` | Optional | License re-verification interval (default `24`). |
| `HTTP_TIMEOUT_SECONDS` | Optional | Timeout for outbound Telegram/Gumroad calls (default `10`). |

Never commit `.env` or real secrets — `.gitignore` already excludes it.

---

## Deploying to Render (free tier)

1. This project is published at **https://github.com/Perfex-3437/prop-firm-risk-guard** (public). Fork it into your own account if you prefer, or point Render at it directly.
2. In Render: **New → Blueprint**, select the repo. `render.yaml` creates a free Python web service named `prop-firm-risk-guard` with:
   - build: `pip install -r requirements.txt`
   - start: `uvicorn app:app --host 0.0.0.0 --port $PORT`
   - health check: `/health`
3. Fill in the secret env vars in the Render dashboard (`sync: false` entries): `TELEGRAM_BOT_TOKEN`, `TELEGRAM_WEBHOOK_SECRET`, `GUMROAD_PRODUCT_ID`, optionally `GUMROAD_PRODUCT_PERMALINK`, `GUMROAD_WEBHOOK_SECRET`, and `ADMIN_CHAT_ID`.
4. Deploy. Render exposes `RENDER_EXTERNAL_URL` (e.g. `https://prop-firm-risk-guard.onrender.com`); on startup the app calls Telegram `setWebhook` with `url=<RENDER_EXTERNAL_URL>/telegram/webhook` and `secret_token=<TELEGRAM_WEBHOOK_SECRET>`.
5. Verify: `curl https://<your-service>.onrender.com/health` → `{"ok":true}`, then message your bot `/start`.

No secret values are stored in `render.yaml` or anywhere in the repository.

### Telegram setup

1. Create a bot with BotFather and copy the token into `TELEGRAM_BOT_TOKEN`.
2. No polling is used — only the webhook. `setWebhook` runs automatically on app startup and can be re-run by an admin with `/setwebhook`.
3. Update types requested: `message`.

### Gumroad setup

1. Create the product and set your price.
2. **Required — turn on license keys.** In the Gumroad product editor enable **"Generate a unique license key per sale"** (Gumroad has moved this control between *Content → Customize the buyer's experience*, *Checkout* and *Settings* across dashboard versions — look for "license key" in the product editor). Without this toggle buyers never receive a key and `/unlock` cannot work. Enabling it also issues keys for earlier purchases of that product. Buyers find their key in the Gumroad receipt / library.
3. Copy the product's **Product ID** (shown in the license-key block on the product's Content tab) into `GUMROAD_PRODUCT_ID`. Optionally put the product URL or permalink slug into `GUMROAD_PRODUCT_PERMALINK` for upgrade links.
4. Configure **Ping**: **Gumroad → Settings → Advanced → Ping** (https://gumroad.com/settings/advanced).
   - **Ping URL:** `https://<your-service>.onrender.com/webhooks/gumroad`. The host must be the same service Render gives you in `RENDER_EXTERNAL_URL` and the path must be exactly `/webhooks/gumroad` (the bot's route is `POST /webhooks/gumroad`; there is no trailing-slash or alternate-path alias).
   - Turn on **Ping signing** and copy the secret Gumroad shows into `GUMROAD_WEBHOOK_SECRET` (Render env var). The two values must match exactly. If you rotate the secret in Gumroad, update Render at the same time — while they differ every ping is rejected with HTTP 401.
   - Accepted body formats: form-encoded Gumroad Pings (`resource_name=sale|refund|...` or legacy pings with no `resource_name`) and JSON resource notifications (`subscription_ended`, `subscription_updated`, `cancellation`, ...). Events for a different `product_id` are ignored.
5. **Confirm the wiring after deploy:**
   - In Gumroad's Ping settings use the test-ping button ("Send test ping to URL"). On success Render logs `Gumroad webhook sale applied: matched=0 trusted=True test=True` and the ping delivery shows HTTP 200. The row is also stored in the `webhook_events` table.
   - `401` in Gumroad's delivery log + Render log `Rejected Gumroad webhook: missing or invalid X-Gumroad-Signature` → the Ping signing secret does not match `GUMROAD_WEBHOOK_SECRET` (or signing is off on one side).
   - `404` → wrong Ping URL/path. A `5xx` means the Render service itself is down or still cold-starting.
6. Buyers unlock with `/unlock <LICENSE_KEY>`. The bot verifies the key via `POST https://api.gumroad.com/v2/licenses/verify` with `product_id`, `license_key` and `increment_uses_count=false`, and rejects refunded / cancelled / ended / disputed / wrong-product keys.

---

### Persistence, restarts and Render's free tier (read before taking payments)

Everything the bot remembers — `/setup` rules, daily P/L, peak equity/drawdown, free-tier daily counters, license unlocks and the webhook audit log — lives in one SQLite file at `DB_PATH` (default `users.db`). Every change is committed in its own transaction, so it survives a normal process restart or crash **as long as the file still exists** (covered by `tests/test_persistence.py`).

Render's **free** web-service plan, however, uses an **ephemeral filesystem** and spins instances down when idle. On restart, redeploy, spin-down replacement or any manual restart, files written locally — including `users.db` — can be wiped. Render's exact policy can change and is outside this repo's control (this project has not verified Render's current terms); assume the free-tier database is disposable:

| After a wipe / respin | Effect |
| --- | --- |
| `/setup` rules, P&L, drawdown and reset state | Lost — users run `/setup` again. |
| Free-tier `/size` counts | Reset (fresh counter for that chat). |
| Paid license | The stored unlock is gone, so `/status` shows FREE; the user re-runs `/unlock <LICENSE_KEY>` with the key from their Gumroad receipt and paid access is restored after Gumroad re-verifies the key (still valid unless refunded/cancelled). |
| Webhook audit log | Lost. |

The bot tells paid users about this in `/start`, `/unlock` and `/status`, and re-unlocking works at any time.

**Before you take payments, pick one:**

1. **Accept the free-tier trade-off** — paid users may need to re-run `/unlock <LICENSE_KEY>` after a wipe. Nothing else is required; license verification always goes back to Gumroad.
2. **Persistent disk on a paid Render instance (recommended for paid use)** — Render persistent disks are not available on the free instance type. On a paid instance, add a disk to the service and point `DB_PATH` at the mount:
   ```yaml
   services:
     - type: web
       name: prop-firm-risk-guard
       runtime: python
       plan: starter            # any paid instance type
       buildCommand: pip install -r requirements.txt
       startCommand: uvicorn app:app --host 0.0.0.0 --port $PORT
       healthCheckPath: /health
       disk:
         name: riskguard-data
         mountPath: /var/data
         sizeGB: 1
       envVars:
         - key: DB_PATH
           value: /var/data/users.db
         # ...the same secret env vars as render.yaml
   ```
   Keep a single instance (SQLite + in-memory rate limiter).
3. **Move to an external database** — replace the small storage layer in `db.py` (`users`, `licenses`, `usage`, `webhook_events`) with Postgres or another managed database and update `app.py`/`bot.py` construction accordingly. The SQL schema in `db.py` maps 1:1 to tables if you want to keep the same queries.

Optional mitigation for idle spin-down (both free and paid): have an external uptime monitor request `GET /health` every 5–10 minutes. That reduces cold starts and may reduce spin-downs, but it does **not** make the filesystem persistent.

---

## Commands

| Command | Description |
| --- | --- |
| `/start` | Intro, free-tier limits, paid link, quick start. |
| `/help` | Full command list and assumptions. |
| `/setup <balance> <risk_pct> <daily_loss_limit> <max_drawdown> [mode] [step]` | Save rules. `mode` = `forex` (default) or `crypto`; optional `step` = crypto quantity step (default `0.000001`, 1e-8 … 1e6, max 8 decimals; rejected for forex). Resets daily P/L and equity tracking for the new balance. |
| `/size <entry> <stop> [pip_value_per_lot] [pip_size]` | Forex sizing + guard check. Defaults: pip value `$10` per lot, pip size `0.0001` (e.g. JPY pairs: `/size 150.00 149.50 6.7 0.01`). In crypto mode the syntax is `/size <entry> <stop>`. |
| `/pnl <amount>` | Log closed-trade P/L (`-` loss, `+` profit). Fires 80% warnings / 100% stops for daily loss and max drawdown. |
| `/resetday` | Manual new-day reset: daily P/L → 0; equity, peak and drawdown tracking are kept. |
| `/status` | Balance, risk %, limits, remaining buffers, P/L, drawdown, any active guardrail alerts (80% warning / 100% stop), plan, quota / license state. |
| `/unlock <LICENSE_KEY>` | Verify a Gumroad license key and unlock unlimited `/size` usage for this chat. |
| `/setwebhook` | Admin only (`ADMIN_CHAT_ID`): re-register the Telegram webhook. |

### Free tier and limits

- Unpaid chats get **3 valid `/size` calculations per calendar day in WAT (UTC+1)**, resetting at midnight WAT.
- Only successful calculations consume quota. Syntax errors, missing setup, invalid numbers, and over-quota attempts do not. A valid calculation that is **blocked by the risk guard still consumes quota** (the sizing work was done).
- The 4th call returns a friendly upgrade message with the Gumroad link and a note to re-run `/unlock <LICENSE_KEY>`; paid users get unlimited calculations.
- Rate limit: at most **10 commands per minute per chat_id** (all commands count, including invalid ones). Excess commands receive a retry hint and consume nothing.
- License re-verification: active licenses are re-checked against Gumroad only when older than 24 hours, triggered lazily on the next command that touches access (`/size`, `/pnl`, `/resetday`, `/status`). Valid → timestamp refreshed. Transient Gumroad/network errors → existing access is kept (for licenses verified earlier) and retried on the next command; an activation that has never been verified stays on FREE until Gumroad confirms it. Definitive rejection (refunded, cancelled, ended, failed payment, invalid key, product mismatch, dispute/chargeback) → downgraded to FREE with a notice in the reply.

### Example session (acceptance flow)

```text
/setup 10000 1 500 1000 forex
Setup saved. Account tracking was reset for this balance.
Mode: FOREX
Balance: $10,000.00
Risk per trade: 1% ($100.00 at current balance)
Daily loss limit: $500.00
Max drawdown limit: $1,000.00
...
Plan: FREE — 3 /size calculations per day.

/size 1.0850 1.0835
TRADE ALLOWED — position size calculated.

Mode: FOREX
Entry: 1.085 | Stop: 1.0835
Stop distance: 15 pips
Risk amount: $100.00 (1% of $10,000.00)
Pip value per lot: $10.00 | Pip size: 0.0001
Position size: 0.66 lots (rounded DOWN to 0.01; unrounded 0.66666667)

Remaining daily loss buffer: $500.00 of $500.00 (daily P/L: $0.00)
Remaining max drawdown buffer: $1,000.00 of $1,000.00 (drawdown used: 0.0%)

Free plan: 2 of 3 /size calculations left today (resets at midnight WAT, UTC+1).

Risk/lot-size calculator only. Not financial advice. Always verify with your broker/prop firm rules.

/size 1.0850 1.0835   (4th call of the day)
You've used all 3 free /size calculations for today (calendar day in WAT, UTC+1 — resets at midnight WAT).

Unlock unlimited /size calculations with the paid plan:
https://riskguard.gumroad.com/l/risk-guard

Already subscribed? Re-run /unlock <LICENSE_KEY>.
...

/pnl -400
WARNING ALERT
WARNING: Daily loss is at 80%+ of your daily loss limit — $400.00 of $500.00 used (80.0%). Remaining buffer: $100.00. Consider reducing size or stopping for today.
...

/pnl -100
STOP ALERT
STOP: Daily loss limit breached — stop trading today. Loss: $500.00 of $500.00 (100.0%).
...
```

If a new trade is attempted after the daily limit is hit, `/size` replies `TRADE BLOCKED — do not place this trade.`, lists the reasons, and shows `Position size: NOT ISSUED (trade blocked)`.

---

## Formulas and assumptions

- **Risk amount** = `balance × risk_pct / 100`.
- **Forex stop distance (pips)** = `|entry − stop| / pip_size` (default `pip_size = 0.0001`).
- **Forex lots (raw)** = `risk_amount / (stop_pips × pip_value_per_lot)`; rounded **down** to `0.01`. If the result rounds to `0.00` the bot reports the size is below the minimum and tells you **not** to round up.
- **Crypto/futures quantity (raw)** = `risk_amount / |entry − stop|`; rounded **down** to `step` (default `0.000001`). Rounded to `0` → flagged as below minimum.
- **Daily loss** = `max(0, −daily_pnl)`. Profitable days never shrink or enlarge the daily buffer; it is always at most `daily_loss_limit`.
- **Remaining daily buffer** = `max(0, daily_loss_limit + min(0, daily_pnl))`.
- **Equity** starts at the setup balance and changes by every logged `/pnl`. **Peak equity** = highest equity ever recorded (starts at balance, `/setup` resets it).
- **Drawdown ($)** = `max(0, peak_equity − current_equity)`; compared directly with `max_drawdown` ($). Displayed also as `% of peak`.
- **Remaining drawdown buffer** = `max(0, max_drawdown − drawdown)`.
- **Alerts** (on `/pnl`): at ≥ 80% of the daily loss limit or of the max drawdown limit → WARNING; at ≥ 100% → STOP. Daily loss is measured against today's P/L; drawdown persists across `/resetday` until `/setup` resets tracking.
- **Trade block** (`/size`): blocked if daily P/L loss ≥ limit, if drawdown ≥ max drawdown, if risk > remaining daily buffer, or if risk > remaining drawdown buffer. Risk exactly equal to a remaining buffer is allowed.
- **Currency**: all amounts are treated as USD and formatted with `$` and commas.
- **Rounding**: computed with `Decimal` (`ROUND_DOWN`) to avoid float floor artifacts (e.g. `0.29` never becomes `0.28`).
- **Dates**: free-tier day boundary is WAT (UTC+1, no DST); timestamps in storage/webhooks are UTC.

### API endpoints

| Method | Path | Description |
| --- | --- | --- |
| `GET` | `/health` | Returns `{"ok": true}` (Render health check). |
| `GET` | `/` | Small service info JSON. |
| `POST` | `/telegram/webhook` | Telegram update. Requires header `X-Telegram-Bot-Api-Secret-Token: <TELEGRAM_WEBHOOK_SECRET>`; otherwise 401. Returns 200 immediately and processes in a background task. |
| `POST` | `/telegram/webhook/{secret}` | Same, with the secret embedded in the path. |
| `POST` | `/webhooks/gumroad` | Gumroad Ping / resource notifications (form-encoded or JSON). With `GUMROAD_WEBHOOK_SECRET` set, requires a valid `X-Gumroad-Signature: t=<unix>,v1=<hex>` header where `v1 = HMAC_SHA256(secret, "<t>." + raw_body)`; timestamps older/newer than 5 minutes are rejected (401). Returns `{"ok": true, "event": ..., "matched": N}`. |

---

## Security notes

- Telegram webhook requests are validated in constant time against `TELEGRAM_WEBHOOK_SECRET`; if the secret is unset, every webhook request is rejected (the bot stays silent rather than accepting unauthenticated updates).
- Gumroad webhook signatures use constant-time comparison and support multiple `v1` signatures during secret rotation.
- License keys, emails, bot tokens and webhook secrets are never logged or echoed in bot replies; Telegram API URLs (which embed the token) are never logged.
- No credentials, tokens, `.env` files, or SQLite databases are committed to the repository (see `.gitignore`).
- State changes use SQLite transactions; quota consumption, P&L updates and license changes are atomic and safe across concurrent background tasks in the single process.

---

## Known limitations and operational notes

- **Ephemeral storage on Render free tier**: see *Persistence, restarts and Render's free tier* above. Committed SQLite state survives process restarts while the file exists, but a free-tier spin-down/redeploy can wipe it — users then lose `/setup` state, P&L, free-quota counters and stored unlocks. Paid users re-run `/unlock <LICENSE_KEY>` (key in their Gumroad receipt) to restore access.
- **Single instance only**: SQLite and the in-memory rate limiter assume one process/instance. Do not scale horizontally without moving state to a shared store.
- **Render free spin-down / cold starts**: Free services sleep after inactivity; the first request (including Telegram webhooks) may take tens of seconds to wake. Telegram retries deliveries, but very slow cold starts can delay replies.
- **Daily reset is manual**: `/resetday` must be sent at the start of a trading day (or call `/setup` again). The bot does not auto-reset daily P/L at midnight.
- **Pip assumptions — and how to override them**: `/size` defaults to `pip_size = 0.0001` price units and `pip_value_per_lot = $10` per standard lot per pip. That only fits **USD-quoted major pairs** (EURUSD, GBPUSD, AUDUSD, …). For everything else pass the two optional arguments: `/size <entry> <stop> <pip_value_per_lot> <pip_size>`.
  - JPY pair example (USDJPY 150.00 → 149.50, $6.70 per pip per lot): `/size 150.00 149.50 6.7 0.01` → 50 pips, risk $100.00, **0.29 lots**.
  - The 3rd argument is the account-currency value of one pip for one standard lot; the 4th is the price distance of one pip (`0.01` for JPY pairs; for gold/indices use whatever your broker calls a pip, e.g. `0.1` or `0.01`).
  - Both overrides are per `/size` call — they are not saved by `/setup`, so repeat them each time (or switch the account to `crypto` mode where size is simply risk ÷ price difference). They must be greater than 0; the bot does not fetch live pip values or convert account currency. `/help` shows the same override syntax.
- **Crypto mode is unit-based**: quantity = risk / price difference; contract multipliers, tick sizes in contracts, or inverse contracts are not modeled. Use `step` to match your exchange's quantity precision.
- **Drawdown** is tracked from the running peak of the equity recorded via `/pnl`; it is not broker-side live equity. Trailing vs. static drawdown rules differ per prop firm — verify yours.
- **Manual P/L only**: trades are not imported from a broker/exchange; the user must log results with `/pnl`.
- **Webhook delivery is at-least-once and can arrive out of order**: handlers are idempotent (re-applying a refund or sale yields the same license state, with last event winning), and duplicate Telegram updates simply re-run the command (a duplicate `/size` would consume quota).
- **Cancellations end paid access immediately**: subscription end/cancellation events downgrade the chat to FREE; if the subscription restarts, use `/unlock` again or let a `subscription_restarted`/`subscription_updated` ping re-activate it.
- **Unsigned Gumroad events**: when `GUMROAD_WEBHOOK_SECRET` is not set, activation events are stored unverified (`verified_at` empty) and never grant paid access until the next command re-verifies through the Gumroad API.
- **Chat-level state**: `/setup`, P&L, drawdown tracking, free quota and licenses are keyed by Telegram `chat_id`. In group chats every member shares the same account, quota and license — the bot is intended for private chats.
- **Telegram command scope**: only `message` updates with text are processed; edited messages and non-text updates are acknowledged and ignored.
- **Absurd sizing inputs are rejected**: a calculated raw position above `1e15` lots/units (e.g. a `1e-300` pip value or a near-zero price difference) returns a validation error instead of an unusable number.

---

## Tests

306 tests cover the math/rounding edge cases, setup/input validation, alert thresholds, risk-guard blocking, free-tier quota and WAT day rollover, upgrade flow, unlock/re-verification (valid, revoked, transient failure, unverified activations), rate limiting, admin `/setwebhook`, Gumroad payload/signature/event handling, FastAPI routes, persistence across app restarts / simulated crashes / wiped disks (`tests/test_persistence.py`), and an end-to-end flow through the real httpx clients using `httpx.MockTransport`. Nothing touches the network.

```bash
python -m pytest
```
