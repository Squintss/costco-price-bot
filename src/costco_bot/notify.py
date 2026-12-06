"""Alert formatters and lazy stdlib delivery (ntfy.sh, Discord, Slack, Email, Console)."""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

from costco_bot.core import BotSettings, NotifySecretConfig, Order, redact_text, validate_webhook_url
from costco_bot.receipt import build_claim_email_draft, build_mailto_url


def format_online_price_drop_alert(
    order: Order, current_price: Decimal, potential_refund: Decimal, days_left: int,
    deadline: date, portal_url: str, product_url: str | None = None,
    promo_end_date: date | None = None, promo_label: str | None = None,
) -> tuple[str, str]:
    title = f"Costco Price Drop: Save ${potential_refund:.2f} on {order.item_name[:45]}"
    lines = ["=== COSTCO.COM PRICE ADJUSTMENT ALERT ===", ""]
    if promo_end_date is not None:
        note = f" ({promo_label})" if promo_label else ""
        lines.extend([f"URGENT - SALE EXPIRES: {promo_end_date.isoformat()}{note}", "Costco requires online price adjustment claims to be submitted WHILE the sale is still active!", ""])
    lines.extend([
        "Copy-Paste Claim Fields (Costco.com Online Form):",
        f"  Purchase Date:      {order.purchase_date.isoformat()}",
        f"  Order Number:       {order.order_id}",
        f"  Item Number:        {order.item_number}",
        f"  Item Name:          {order.item_name}",
        f"  Quantity:           {order.quantity}",
        f"  Price Paid:         ${order.price_paid:.2f}",
        f"  Current Sale Price: ${current_price:.2f}",
        f"  Potential Refund:   ${potential_refund:.2f}",
        f"  Shipping Status:    {order.shipping_status.value}",
        f"  Days Left (30d):    {days_left} day(s) remaining (Deadline: {deadline.isoformat()})",
        "",
        f"Price Adjustment Portal: {portal_url}",
    ])
    if product_url:
        lines.append(f"Product Page:            {product_url}")
    draft_subj, draft_body = build_claim_email_draft(order, current_price, portal_url, promo_end_date)
    mailto = build_mailto_url(draft_subj, draft_body)
    lines.extend([
        "",
        "Ready-to-Send Claim Email Draft (Review & Send Yourself):",
        f"  Subject: {draft_subj}",
        f"  Open Pre-Filled Draft: {mailto[:400]}",
        "",
        "Next Steps (Human-in-the-Loop):",
        f"  1. Submit via portal above OR save .eml draft locally: costco-bot draft-claim {order.order_id}",
        f"  2. Pre-fill online form locally: costco-bot prepare-claim {order.order_id}",
        f"  3. Once submitted, stop tracking: costco-bot mark-claimed {order.order_id}",
    ])
    return redact_text(title), redact_text("\n".join(lines))


def format_warehouse_reminder_alert(order: Order, milestone_day: int, days_elapsed: int, days_left: int, deadline: date) -> tuple[str, str]:
    loc = order.warehouse_location or "the exact Costco warehouse where you purchased it"
    title = f"Costco Warehouse Day {milestone_day} Check ({days_left}d left): {order.item_name[:40]}"
    body = "\n".join([
        f"=== COSTCO WAREHOUSE DAY {milestone_day} PRICE CHECK REMINDER ===", "",
        "Channel Rule: Warehouse purchases are NOT compared to Costco.com online prices.", "",
        f"  Item Name:         {order.item_name}",
        f"  Item Number:       {order.item_number}",
        f"  Receipt/Order ID:  {order.order_id}",
        f"  Purchase Date:     {order.purchase_date.isoformat()} (Day {days_elapsed} of 30)",
        f"  Price Paid:        ${order.price_paid:.2f} (Qty: {order.quantity})",
        f"  Warehouse:         {loc}",
        f"  Days Left (30d):   {days_left} day(s) remaining (Deadline: {deadline.isoformat()})", "",
        "What to Do Before Day 30:",
        "  1. Check the current warehouse shelf price or Costco app -> Warehouse tab inventory.",
        f"  2. If lower, visit the Returns/Membership desk at {loc}.",
        "  3. Bring your Costco membership card only (no paper receipt needed).",
        f"  4. Once adjusted, stop tracking: costco-bot mark-claimed {order.order_id}",
    ])
    return redact_text(title), redact_text(body)


def format_manual_check_summary_alert(items: list[tuple[Order, int, date, str | None, bool]], is_urgent: bool) -> tuple[str, str]:
    title = f"Costco {'Urgent' if is_urgent else 'Weekly'} Manual Check ({len(items)} item(s))"
    lines = [
        "=== URGENT: COSTCO ITEMS EXPIRING SOON - MANUAL CHECK NEEDED ===" if is_urgent else "=== WEEKLY COSTCO MANUAL PRICE CHECK SUMMARY ===", "",
        "Open each link directly in your own browser to verify the current price:", "",
    ]
    for o, left, dl, url, urgent in items:
        lines.append(f"- {o.item_name} (Item #{o.item_number}, Order {o.order_id}){' [URGENT]' if urgent else ''}")
        lines.append(f"    Paid: ${o.price_paid:.2f} | Days Left: {left}d (Deadline: {dl.isoformat()}) | {o.check_error or o.check_status.value}")
        if url:
            lines.append(f"    Link: {url}")
    lines.extend(["", "Quick Local Helpers: costco-bot open-pending | costco-bot log-price <order_id> <price>"])
    return redact_text(title), redact_text("\n".join(lines))


class Notifier:
    """Pluggable alert sender with lazy stdlib HTTP/SMTP imports."""

    def __init__(self, settings: BotSettings, secret_config: NotifySecretConfig) -> None:
        self._settings, self._secrets = settings, secret_config
        self.sent_messages: list[tuple[str, str]] = []

    def send(self, title: str, body: str, priority: str = "default", click_url: str | None = None) -> None:
        t, b = redact_text(title), redact_text(body)
        self.sent_messages.append((t, b))
        ch = "console" if self._settings.dry_run else self._settings.alert_channel
        if ch == "console":
            print(f"\n{'=' * 72}\nTITLE: {t}\n{'-' * 72}\n{b}\n{'=' * 72}\n")
        elif ch == "ntfy":
            if not self._secrets.ntfy_url:
                raise ValueError("ntfy_url missing from secret config.")
            hdrs = {"Title": t[:250], "Priority": priority, "Tags": "moneybag,shopping_cart"}
            if self._secrets.ntfy_token:
                hdrs["Authorization"] = f"Bearer {self._secrets.ntfy_token}"
            if click_url:
                hdrs["Click"] = click_url
            self._post(self._secrets.ntfy_url, b.encode("utf-8"), hdrs)
        elif ch == "discord":
            if not self._secrets.discord_webhook_url:
                raise ValueError("discord_webhook_url missing from secret config.")
            self._post(self._secrets.discord_webhook_url, json.dumps({"content": f"**{t}**\n```\n{b[:1850]}\n```"}).encode("utf-8"), {"Content-Type": "application/json"})
        elif ch == "slack":
            if not self._secrets.slack_webhook_url:
                raise ValueError("slack_webhook_url missing from secret config.")
            self._post(self._secrets.slack_webhook_url, json.dumps({"text": f"*{t}*\n```{b[:2900]}```"}).encode("utf-8"), {"Content-Type": "application/json"})
        elif ch == "email":
            import smtplib
            from email.message import EmailMessage

            if not (self._secrets.smtp_username and self._secrets.smtp_password and self._secrets.email_to):
                raise ValueError("smtp_username, smtp_password, and email_to are required.")
            msg = EmailMessage()
            msg["Subject"], msg["From"], msg["To"] = t, self._secrets.email_from or self._secrets.smtp_username, self._secrets.email_to
            msg.set_content(b)
            with smtplib.SMTP_SSL(self._secrets.smtp_host, self._secrets.smtp_port, timeout=15) as smtp:
                smtp.login(self._secrets.smtp_username, self._secrets.smtp_password)
                smtp.send_message(msg)
        else:
            raise ValueError(f"Unsupported alert channel: {ch}")

    @staticmethod
    def _post(url: str, data: bytes, headers: dict[str, str]) -> None:
        import urllib.request

        safe_url = validate_webhook_url(url)
        with urllib.request.urlopen(urllib.request.Request(safe_url, data=data, headers=headers, method="POST"), timeout=15) as resp:
            if resp.status >= 400:
                raise RuntimeError(f"Notification delivery failed: HTTP {resp.status}")

    def close(self) -> None:
        pass
