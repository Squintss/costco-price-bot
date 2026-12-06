"""Pluggable alert formatting and delivery (ntfy.sh, Discord, Slack, isolated Email, Console)."""

from __future__ import annotations

import logging
import smtplib
from email.message import EmailMessage

import httpx

from costco_bot.config import BotSettings, NotifySecretConfig
from costco_bot.models import (
    ManualCheckSummaryAlert,
    OnlinePriceDropAlert,
    WarehouseReminderAlert,
)
from costco_bot.redaction import redact_text

logger = logging.getLogger(__name__)


def format_online_price_drop_alert(alert: OnlinePriceDropAlert) -> tuple[str, str]:
    """Render a copy-paste-ready Costco.com online Price Adjustment alert."""
    title = f"Costco Price Drop: Save ${alert.potential_refund:.2f} on {alert.item_name[:45]}"
    lines = [
        "=== COSTCO.COM PRICE ADJUSTMENT ALERT ===",
        "",
    ]

    if alert.promo_end_date is not None:
        promo_note = f" ({alert.promo_label})" if alert.promo_label else ""
        lines.extend(
            [
                f"URGENT - SALE EXPIRES: {alert.promo_end_date.isoformat()}{promo_note}",
                "Costco requires online price adjustment claims to be submitted WHILE the sale is still active!",
                "",
            ]
        )

    lines.extend(
        [
            "Copy-Paste Claim Fields (Costco.com Online Form):",
            f"  Purchase Date:      {alert.purchase_date.isoformat()}",
            f"  Order Number:       {alert.order_id}",
            f"  Item Number:        {alert.item_number}",
            f"  Item Name:          {alert.item_name}",
            f"  Quantity:           {alert.quantity}",
            f"  Price Paid:         ${alert.price_paid:.2f}",
            f"  Current Sale Price: ${alert.current_price:.2f}",
            f"  Potential Refund:   ${alert.potential_refund:.2f}",
            f"  Shipping Status:    {alert.shipping_status.value}",
            f"  Days Left (30d):    {alert.days_left} day(s) remaining (Deadline: {alert.deadline_date.isoformat()})",
            "",
            f"Price Adjustment Portal: {alert.price_adjustment_portal_url}",
        ]
    )

    if alert.product_url:
        lines.append(f"Product Page:            {alert.product_url}")

    lines.extend(
        [
            "",
            "Next Steps (Human-in-the-Loop):",
            f"  1. Submit via portal above (or run locally: costco-bot prepare-claim {alert.order_id})",
            f"  2. Once submitted, stop tracking: costco-bot mark-claimed {alert.order_id}",
        ]
    )
    return redact_text(title), redact_text("\n".join(lines))


def format_warehouse_reminder_alert(alert: WarehouseReminderAlert) -> tuple[str, str]:
    """Render a Day 15 or Day 25 in-warehouse check reminder (strictly no online price comparison)."""
    location = alert.warehouse_location or "the exact Costco warehouse where you purchased it"
    title = f"Costco Warehouse Day {alert.milestone_day} Check ({alert.days_left}d left): {alert.item_name[:40]}"
    lines = [
        f"=== COSTCO WAREHOUSE DAY {alert.milestone_day} PRICE CHECK REMINDER ===",
        "",
        "Channel Rule: Warehouse purchases are NOT compared to Costco.com online prices.",
        "",
        f"  Item Name:         {alert.item_name}",
        f"  Item Number:       {alert.item_number}",
        f"  Receipt/Order ID:  {alert.order_id}",
        f"  Purchase Date:     {alert.purchase_date.isoformat()} (Day {alert.days_elapsed} of 30)",
        f"  Price Paid:        ${alert.price_paid:.2f} (Qty: {alert.quantity})",
        f"  Warehouse:         {location}",
        f"  Days Left (30d):   {alert.days_left} day(s) remaining (Deadline: {alert.deadline_date.isoformat()})",
        "",
        "What to Do Before Day 30:",
        "  1. Check the current warehouse shelf price or Costco app -> Warehouse tab inventory.",
        f"  2. If lower, visit the Returns/Membership desk at {location}.",
        "  3. Bring your Costco membership card only (no paper receipt needed).",
        f"  4. Once adjusted, stop tracking: costco-bot mark-claimed {alert.order_id}",
    ]
    return redact_text(title), redact_text("\n".join(lines))


def format_manual_check_summary_alert(alert: ManualCheckSummaryAlert) -> tuple[str, str]:
    """Render weekly digest (or urgent Day 25/28 escalation) of uncheckable/member-only items."""
    header = (
        "=== URGENT: COSTCO ITEMS EXPIRING SOON - MANUAL CHECK NEEDED ==="
        if alert.is_urgent_escalation
        else "=== WEEKLY COSTCO MANUAL PRICE CHECK SUMMARY ==="
    )
    lines = [
        header,
        "",
        "The following Costco.com items showed member-only pricing or blocked automated cloud checks.",
        "Open each link directly in your own browser to verify the current price:",
        "",
    ]

    for item in alert.items:
        urgency_tag = " [URGENT]" if item.urgent else ""
        lines.append(
            f"- {item.item_name} (Item #{item.item_number}, Order {item.order_id}){urgency_tag}"
        )
        lines.append(
            f"    Paid: ${item.price_paid:.2f} | Days Left: {item.days_left}d (Deadline: {item.deadline_date.isoformat()})"
        )
        lines.append(f"    Status: {item.reason}")
        if item.product_url:
            lines.append(f"    Link:   {item.product_url}")

    lines.extend(
        [
            "",
            "Quick Local Helpers:",
            "  - Open all links in your desktop browser: costco-bot open-pending",
            "  - Record a price you see & compute refund: costco-bot log-price <order_id> <price>",
        ]
    )
    return redact_text(alert.title), redact_text("\n".join(lines))


class Notifier:
    """Delivers formatted alerts to the configured channel while capturing messages in dry-run."""

    def __init__(
        self,
        settings: BotSettings,
        secret_config: NotifySecretConfig,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._settings = settings
        self._secrets = secret_config
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(timeout=15.0)
        self.sent_messages: list[tuple[str, str]] = []

    def send(
        self,
        title: str,
        body: str,
        priority: str = "default",
        click_url: str | None = None,
    ) -> None:
        safe_title = redact_text(title)
        safe_body = redact_text(body)
        self.sent_messages.append((safe_title, safe_body))

        channel = "console" if self._settings.dry_run else self._settings.alert_channel
        if channel == "console":
            print(f"\n{'=' * 72}\nTITLE: {safe_title}\n{'-' * 72}\n{safe_body}\n{'=' * 72}\n")
            return

        if channel == "ntfy":
            self._send_ntfy(safe_title, safe_body, priority=priority, click_url=click_url)
        elif channel == "discord":
            self._send_discord(safe_title, safe_body)
        elif channel == "slack":
            self._send_slack(safe_title, safe_body)
        elif channel == "email":
            self._send_email(safe_title, safe_body)
        else:
            raise ValueError(f"Unsupported alert channel: {channel}")

    def _send_ntfy(self, title: str, body: str, priority: str, click_url: str | None) -> None:
        if not self._secrets.ntfy_url:
            raise ValueError("ntfy_url is missing from notification secret config.")
        headers = {
            "Title": title[:250],
            "Priority": priority,
            "Tags": "moneybag,shopping_cart",
        }
        if self._secrets.ntfy_token:
            headers["Authorization"] = f"Bearer {self._secrets.ntfy_token}"
        if click_url:
            headers["Click"] = click_url

        resp = self._client.post(self._secrets.ntfy_url, content=body.encode("utf-8"), headers=headers)
        resp.raise_for_status()
        logger.info("Sent ntfy.sh push notification (priority=%s).", priority)

    def _send_discord(self, title: str, body: str) -> None:
        if not self._secrets.discord_webhook_url:
            raise ValueError("discord_webhook_url is missing from notification secret config.")
        content = f"**{title}**\n```\n{body[:1850]}\n```"
        resp = self._client.post(self._secrets.discord_webhook_url, json={"content": content})
        resp.raise_for_status()
        logger.info("Sent Discord webhook notification.")

    def _send_slack(self, title: str, body: str) -> None:
        if not self._secrets.slack_webhook_url:
            raise ValueError("slack_webhook_url is missing from notification secret config.")
        text = f"*{title}*\n```{body[:2900]}```"
        resp = self._client.post(self._secrets.slack_webhook_url, json={"text": text})
        resp.raise_for_status()
        logger.info("Sent Slack webhook notification.")

    def _send_email(self, title: str, body: str) -> None:
        if not (self._secrets.smtp_username and self._secrets.smtp_password and self._secrets.email_to):
            raise ValueError("smtp_username, smtp_password, and email_to are required for email alerts.")
        msg = EmailMessage()
        msg["Subject"] = title
        msg["From"] = self._secrets.email_from or self._secrets.smtp_username
        msg["To"] = self._secrets.email_to
        msg.set_content(body)

        with smtplib.SMTP_SSL(self._secrets.smtp_host, self._secrets.smtp_port, timeout=15) as smtp:
            smtp.login(self._secrets.smtp_username, self._secrets.smtp_password)
            smtp.send_message(msg)
        logger.info("Sent isolated email alert.")

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
