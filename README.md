# Costco 30-Day Price Adjustment Bot (Zero-Cost Serverless)

A privacy-first Costco 30-day price adjustment tracker that runs automatically every morning at **8:00 AM `America/Los_Angeles`** even when your PC is turned off.

Supports **two serverless deployment backends**:
1. **GitHub Actions (Private Repo) — Default ($0.00 forever, zero credit card required)**
2. **Google Cloud Run Jobs + Cloud Scheduler + Firestore Native** (ready in `infra/deploy.ps1` if you ever want to switch)

## Privacy & Policy Guardrails
- **Zero Costco Credentials in the Cloud:** Only public Costco.com product pages are checked; passwords, 2FA codes, and cookies are never stored or uploaded.
- **Zero Primary Email Access:** Defaults to **Option B (Zero-Email Manual Mode)** via local CLI. Optional **Option A** supports strictly `gmail.readonly` OAuth on an isolated secondary burner Gmail account.
- **Strict Channel Separation:** Costco.com online orders are checked online; Warehouse purchases are NEVER compared to online prices and instead receive Day 15 & Day 25 reminders (membership card only, no paper receipt needed).
- **Human-in-the-Loop Claiming:** Never auto-submits forms from the cloud. Alerts include copy-paste claim fields, plus an optional local-only `prepare-claim` helper that pauses before you click Submit.
- **No Anti-Bot / CAPTCHA Evasion:** Respects HTTP 403/429 and member-only gates cleanly with a circuit breaker, routing uncheckable items to a weekly summary + Day 25/28 urgent deadline reminders.

---

## 1. Local Setup & Offline Dry-Run

```powershell
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"

# Run unit tests
.venv\Scripts\pytest -v

# Run offline dry-run (mock online order + mock warehouse order + edge cases)
.venv\Scripts\costco-bot dry-run
```

---

## 2. Deploy Free on GitHub Actions (Recommended — Zero Card)

1. **Create a PRIVATE GitHub repository** (e.g., `costco-price-bot`) on [github.com/new](https://github.com/new) — **make sure Private is selected** so `data/orders.json` stays private.
2. **Subscribe to a private `ntfy.sh` topic on your phone:**
   - Install the free **ntfy** app (iOS/Android), tap `+`, and pick a hard-to-guess topic name like `costco-alerts-7k2m9p4x`.
3. **Add one Repository Secret on GitHub:**
   - Open your private repo → **Settings → Secrets and variables → Actions → New repository secret**
   - Name: `COSTCO_BOT_NOTIFY_CONFIG`
   - Value (ntfy.sh default):
     ```json
     {"ntfy_url":"https://ntfy.sh/YOUR_PRIVATE_TOPIC"}
     ```
     *(Or use `{"discord_webhook_url":"..."}` / `{"slack_webhook_url":"..."}` and add a Repository Variable `COSTCO_BOT_ALERT_CHANNEL=discord` or `slack`.)*
4. **Push this project to your private repo:**
   ```powershell
   git init
   git add .
   git commit -m "Initial Costco 30-day price adjustment bot"
   git branch -M main
   git remote add origin https://github.com/YOUR_USERNAME/costco-price-bot.git
   git push -u origin main
   ```
5. **Run a live cloud test immediately:**
   - In GitHub → **Actions** tab → **Costco 30-Day Price Adjustment Bot (Daily 8:00 AM PT)** → **Run workflow**.
   - Try `dry_run: true` first to see the mock alerts in the Actions log, then `dry_run: false` for a live check!

---

## 3. Daily Local CLI Commands

```powershell
# Log a Costco.com online order
.venv\Scripts\costco-bot add-order `
  --channel online `
  --order-id 1098451203 `
  --item-number 1782491 `
  --item-name "LG 27-inch UltraGear Monitor" `
  --purchase-date 2026-12-01 `
  --price-paid 269.99 `
  --url "https://www.costco.com/..."

# Log a Warehouse purchase (never cross-compared with online prices)
.venv\Scripts\costco-bot add-order `
  --channel warehouse `
  --order-id WH-20261201-01 `
  --item-number 1640228 `
  --item-name "Dyson V15 Detect Vacuum" `
  --purchase-date 2026-12-01 `
  --price-paid 599.99 `
  --warehouse-location "Costco Culver City #479"

# Sync local data/orders.json changes to your private GitHub repo
.venv\Scripts\costco-bot sync

# View active tracked items, days left, and lowest seen prices
.venv\Scripts\costco-bot status

# Open manual_check_needed / member_only items in your desktop browser
.venv\Scripts\costco-bot open-pending

# Log a price you observed manually & print copy-paste claim fields if >= $5 drop
.venv\Scripts\costco-bot log-price 1098451203 219.99 --promo-end 2026-12-24

# Local-only pre-fill helper (install optional Playwright extra first; pauses before Submit)
.venv\Scripts\costco-bot prepare-claim 1098451203

# Stop tracking after you submit a claim (then run `costco-bot sync`)
.venv\Scripts\costco-bot mark-claimed 1098451203
```

---

## 4. Optional Alternative: Google Cloud Deployment
If you later decide to deploy to Google Cloud Run Jobs + Cloud Scheduler + Firestore Native, run:
```powershell
.\infra\deploy.ps1 -ProjectId "YOUR_PROJECT_ID" -Region "us-west1" -Timezone "America/Los_Angeles" -AlertChannel "ntfy"
```
