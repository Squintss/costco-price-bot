# Costco 30-Day Price Adjustment Bot

An open-source, zero-cost, privacy-first Costco 30-day price adjustment tracker with **full receipt scanning**, **ready-to-send claim email drafts**, **strict online/warehouse channel separation**, and **zero third-party runtime dependencies** (pure Python 3.12 stdlib).

Runs automatically every morning at **8:00 AM local time** on GitHub Actions (or optionally Google Cloud Run Jobs + Firestore) even when your PC is turned off.

---

## Security & Privacy First (Safe to Host Publicly)
- **Zero Costco Credentials:** Never asks for or stores your Costco password, 2FA, or cookies.
- **Zero Personal Data in Public Repos:** Personal receipts live in your **private (secret) GitHub Gist** (or GCP Firestore) — never committed to your public repo (`data/orders.json` is strictly gitignored and CI-enforced).
- **Mandatory Redaction:** Scrubs Costco membership numbers, webhook/ntfy URLs, OAuth tokens, and Gist tokens from all logs, notifications, and exception tracebacks.
- **SSRF & Supply-Chain Hardened:** Strict HTTPS domain allowlists on product fetches, redirects, and webhooks; SHA-pinned GitHub Actions; minimal `permissions: {}`; CodeQL SAST + Dependabot + Hypothesis property-based tests. See [SECURITY.md](SECURITY.md).
- **Human-in-the-Loop Claiming:** Never auto-submits forms or auto-sends emails. Alerts include a **ready-to-send email draft** (`mailto:` link + local `.eml` generator) and copy-paste claim fields for your review.

---

## Seamless Receipt Scanning (No Item-by-Item Typing)

### From Your iPhone (15 Seconds — Zero PC Needed)
1. Snap a photo of your Costco receipt (or screenshot your Costco app receipt) → tap **Live Text → Select All → Copy**.
2. Open your forked repo → **Actions → Scan Costco Receipt (Phone-Friendly) → Run workflow** → paste the receipt text → tap **Run**.
3. The bot automatically:
   - Scrubs your Costco membership number
   - Extracts every item, purchase date, and warehouse location
   - Subtracts Costco Instant Savings discount lines (e.g., `50.00-`) for exact net price paid
   - Skips cheap grocery items under `$15.00` (configurable) and flags ineligible items (bullion/coins/Instacart)
   - Saves everything to your **private Gist** and pings your phone with your 30-day deadline

### From Your PC (Photo or Text File)
```powershell
# Scan a receipt photo (.jpg/.png — uses free Gemini Vision API, tesseract, or Windows native OCR) or .txt file
costco-bot scan-receipt receipt.jpg

# Generate a ready-to-send editable .eml claim email draft (opens in Mail/Outlook for your manual Send)
costco-bot draft-claim <order_id>
```

---

## Quick Setup (Fork & Deploy Free — Zero Credit Card)

1. **Fork this public repository.**
2. **Create a private (secret) GitHub Gist** named `costco-price-bot-orders.json` containing `{}` — copy its **Gist ID** from the URL.
3. **Create a minimal `gist`-only Personal Access Token** at `github.com/settings/tokens/new?scopes=gist&description=costco-price-bot-gist` (check ONLY **`gist`** — zero repo access!).
4. **Subscribe to a private `ntfy.sh` topic** in the free **ntfy** phone app (e.g. `costco-bot-<random-hex>`).
5. In your fork → **Settings → Secrets and variables → Actions**, add 3 secrets:
   - `COSTCO_BOT_NOTIFY_CONFIG`: `{"ntfy_url":"https://ntfy.sh/YOUR_PRIVATE_TOPIC"}` *(or Discord/Slack webhook JSON)*
   - `COSTCO_BOT_GIST_ID`: your secret Gist ID
   - `COSTCO_BOT_GIST_TOKEN`: your `gist`-only PAT
6. Done! The bot runs daily at **8:00 AM `America/Los_Angeles`** (configurable via repo variable `COSTCO_BOT_TIMEZONE`).

---

## Local Development & Tests
```powershell
uv venv .venv
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
.venv\Scripts\pytest -v
.venv\Scripts\costco-bot dry-run
```
