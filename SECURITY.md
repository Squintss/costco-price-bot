# Security Policy

## Threat Model & Built-in Defenses

This project is designed to be safe to host as a **public open-source repository** while keeping every user's personal receipts, order history, and alert webhooks strictly private:

1. **Zero Costco Credentials:** Passwords, 2FA codes, and logged-in browser session cookies are never requested, stored, or uploaded. Automated checks read public product pages only.
2. **Zero Personal Data in Public Repos:** `data/orders.json`, `drafts/`, `receipts/`, `.env`, OAuth tokens, and local browser profiles are strictly excluded via `.gitignore` and `.dockerignore`. When running on a public GitHub repo, personal order state is stored in a **private (secret) GitHub Gist** (`GistStore`) or Google Cloud Firestore, and workflows refuse to commit personal order files into public repositories.
3. **Mandatory Log & Traceback Redaction:** `RedactingFilter` and `RedactingFormatter` scrub Costco membership numbers (11/12-digit, grouped, and labeled formats), `ntfy.sh`/Discord/Slack webhook URLs, bearer/OAuth tokens, and Gist tokens from all logs, notifications, and exception tracebacks.
4. **SSRF & Redirect Protection:** `validate_costco_url` restricts product fetches and HTTP redirects strictly to `https://(www.)costco.com`. `validate_webhook_url` restricts notification delivery strictly to HTTPS on approved notification hosts (`ntfy.sh`, `discord.com`, `discordapp.com`, `hooks.slack.com`, or explicitly allowlisted hosts).
5. **Supply-Chain Hardening:**
   - Core runtime uses **zero third-party Python dependencies** on Linux (pure Python 3.12 stdlib), eliminating transitive package attack surface.
   - All GitHub Actions are pinned to immutable 40-character commit SHAs.
   - Every workflow declares `permissions: {}` at top level with minimal per-job permissions and never interpolates `${{ inputs.* }}` directly into shell commands.
   - Automated **CodeQL SAST** (Python + Actions), **Dependabot**, and **Hypothesis property-based security tests** run continuously on every push and PR.
6. **Human-in-the-Loop Claiming:** Never auto-submits forms or auto-sends emails on a user's behalf. Generates pre-filled email drafts (`mailto:` / `.eml`) and local-only browser helpers that pause for manual human review.

## Reporting a Vulnerability

If you discover a security vulnerability, please open a **GitHub Security Advisory** (private vulnerability report) on this repository rather than posting exploit details in a public issue.
