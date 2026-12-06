"""Daily scheduled job entrypoint, optional Option A burner Gmail intake, and offline dry-run."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

from costco_bot.checker import CostcoPublicPriceChecker, PriceChecker, parse_costco_product_html, resolve_product_url
from costco_bot.core import (
    BotSettings, Channel, CheckStatus, NotifySecretConfig, Order, OrderStatus, PriceCheckResult, RunSummary,
    ShippingStatus, calculate_potential_refund, configure_logging, days_remaining, days_since_purchase,
    deadline_date, detect_ineligibility, due_milestone_day, fetch_gcp_secret, is_expired, load_notify_secret,
    load_settings, should_alert_online_drop, should_check_online_order, utc_now,
)
from costco_bot.notify import Notifier, format_manual_check_summary_alert, format_online_price_drop_alert, format_warehouse_reminder_alert
from costco_bot.store import InMemoryStore, OrderStore, create_store

logger = logging.getLogger(__name__)
ALLOWED_GMAIL_SCOPES = frozenset({"https://www.googleapis.com/auth/gmail.readonly"})
_ORDER_NUM_RE = re.compile(r"(?i)order\s*(?:number|#|no\.?)\s*[:#]?\s*([0-9]{6,15})")
_PURCHASE_DATE_RE = re.compile(r"(?i)(?:order|purchase)\s*date\s*[:#]?\s*(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})")
_ITEM_LINE_RE = re.compile(r"(?im)item\s*(?:#|number|no\.?)?\s*[:#]?\s*(\d{5,9})\b.*?\$([0-9]{1,4}(?:,[0-9]{3})*\.[0-9]{2})")
_PRODUCT_URL_RE = re.compile(r"https://www\.costco\.com/[A-Za-z0-9._~/%-]+\.product\.\d+\.html")
_PROMO_ITEM_OFF_RE = re.compile(r"(?im)item\s*(?:#|number)?\s*[:#]?\s*(\d{5,9})\b.*?\$([0-9]{1,4}(?:\.[0-9]{2})?)\s*off")


def parse_costco_order_email(subject: str, body: str, fallback_date: date) -> list[Order]:
    combined = f"{subject}\n{body}"
    if not (m_ord := _ORDER_NUM_RE.search(combined)):
        return []
    p_date = fallback_date
    if m_dt := _PURCHASE_DATE_RE.search(combined):
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
            try:
                p_date = datetime.strptime(m_dt.group(1).strip(), fmt).date()
                break
            except ValueError:
                pass
    urls = _PRODUCT_URL_RE.findall(body)
    src = "instacart" if re.search(r"(?i)\binstacart\b|same[\s-]?day\s+delivery", combined) else "gmail_burner"
    ship = ShippingStatus.DELIVERED if re.search(r"(?i)\bdelivered\b", combined) else (ShippingStatus.SHIPPED if re.search(r"(?i)\bshipped\b", combined) else ShippingStatus.PROCESSING)
    out: list[Order] = []
    for idx, m in enumerate(_ITEM_LINE_RE.finditer(body)):
        try:
            paid = Decimal(m.group(2).replace(",", "")).quantize(Decimal("0.01"))
            if paid <= 0:
                continue
        except InvalidOperation:
            continue
        line = re.sub(r"\s+", " ", body[body.rfind("\n", 0, m.start()) + 1 : (body.find("\n", m.end()) if body.find("\n", m.end()) != -1 else len(body))]).strip()[:120]
        out.append(Order(m_ord.group(1), m.group(1), line or f"Costco Item {m.group(1)}", Channel.ONLINE, p_date, paid, product_url=(urls[idx] if idx < len(urls) else None), shipping_status=ship, source=src))
    return out


def extract_promo_offers_from_text(text: str) -> dict[str, Decimal]:
    offers: dict[str, Decimal] = {}
    for m in _PROMO_ITEM_OFF_RE.finditer(text):
        try:
            val = Decimal(m.group(2)).quantize(Decimal("0.01"))
            if val > 0:
                offers[m.group(1)] = val
        except InvalidOperation:
            pass
    return offers


def ingest_from_burner_gmail(settings: BotSettings, today: date) -> tuple[list[Order], dict[str, Decimal]]:
    if settings.intake_mode != "gmail":
        return [], {}
    import base64
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build

    def _decode(p: dict[str, Any]) -> str:
        parts = p.get("parts") or []
        if not parts and p.get("body", {}).get("data"):
            return base64.urlsafe_b64decode(p["body"]["data"]).decode("utf-8", errors="ignore")
        return "\n".join(base64.urlsafe_b64decode(x["body"]["data"]).decode("utf-8", errors="ignore") if x.get("mimeType") in ("text/plain", "text/html") and x.get("body", {}).get("data") else _decode(x) for x in parts)

    raw = os.environ.get("COSTCO_BOT_GMAIL_TOKEN", "").strip() or fetch_gcp_secret(settings.gcp_project_id, settings.gmail_secret_name)
    token_data = json.loads(raw)
    scopes = set(token_data.get("scopes") or [])
    if not scopes or not scopes.issubset(ALLOWED_GMAIL_SCOPES):
        raise ValueError(f"Refusing Gmail OAuth token with scopes {sorted(scopes)}; ONLY gmail.readonly is allowed.")
    svc = build("gmail", "v1", credentials=Credentials.from_authorized_user_info(token_data, scopes=list(ALLOWED_GMAIL_SCOPES)), cache_discovery=False)
    orders, promos = [], {}
    for meta in svc.users().messages().list(userId="me", q='newer_than:35d (costco OR "Instant Savings")', maxResults=25).execute().get("messages") or []:
        msg = svc.users().messages().get(userId="me", id=meta["id"], format="full").execute()
        subj = next((h["value"] for h in msg.get("payload", {}).get("headers", []) if h.get("name", "").lower() == "subject"), "")
        body = _decode(msg.get("payload", {}))
        orders.extend(parse_costco_order_email(subj, body, today))
        promos.update(extract_promo_offers_from_text(f"{subj}\n{body}"))
    return orders, promos


def _record_and_alert_drop(
    order: Order, price: Decimal, promo_end: date | None, promo_label: str | None,
    settings: BotSettings, notifier: Notifier, summary: RunSummary, run_today: date, left: int, deadline: date,
) -> None:
    order.last_checked_price = price
    if order.lowest_seen_price is None or price < order.lowest_seen_price:
        order.lowest_seen_price = price
    order.promo_end_date, order.promo_label = promo_end, promo_label
    if should_alert_online_drop(order, price, promo_end, settings.min_refund_threshold, run_today, settings.price_adjustment_window_days, settings.tzinfo):
        refund = calculate_potential_refund(order.price_paid, price, order.quantity)
        urgent = promo_end is not None and (promo_end - run_today).days <= 3
        title, body = format_online_price_drop_alert(order, price, refund, left, deadline, settings.costco_price_adjustment_url, resolve_product_url(order), promo_end, promo_label)
        notifier.send(title, body, priority="high" if urgent else "default", click_url=settings.costco_price_adjustment_url)
        summary.alerts_rendered.append(body)
        order.last_notified_price, order.last_notified_date, order.last_notified_at = price, run_today, utc_now()
        summary.online_drops_alerted += 1


def run_daily_job(
    settings: BotSettings, store: OrderStore, checker: PriceChecker, notifier: Notifier,
    today: date | None = None, extra_promo_offers: dict[str, Decimal] | None = None,
) -> RunSummary:
    run_today = today or datetime.now(settings.tzinfo).date()
    summary, promo_offers = RunSummary(run_date=run_today), dict(extra_promo_offers or {})

    if settings.intake_mode == "gmail" and not settings.dry_run:
        ingested, gmail_promos = ingest_from_burner_gmail(settings, run_today)
        promo_offers.update(gmail_promos)
        for o in ingested:
            if store.get_order(o.doc_id) is None:
                store.upsert_order(o)
                summary.ingested_orders += 1

    active = sorted(store.list_orders(OrderStatus.ACTIVE), key=lambda o: (o.purchase_date, o.order_id, o.item_number))
    summary.active_evaluated = len(active)
    logger.info("Starting Costco daily job for %s (%d active order(s)).", run_today.isoformat(), len(active))

    consecutive_blocks, manual_pending = 0, []
    for order in active:
        if is_expired(order.purchase_date, run_today, settings.price_adjustment_window_days):
            order.status = OrderStatus.ARCHIVED
            store.upsert_order(order)
            summary.archived_expired += 1
            continue
        if reason := detect_ineligibility(order):
            order.status, order.ineligible_reason, order.check_status = OrderStatus.INELIGIBLE, reason, CheckStatus.SKIPPED_INELIGIBLE
            store.upsert_order(order)
            summary.flagged_ineligible += 1
            logger.info("Flagged ineligible order=%s item=%s (%s).", order.order_id, order.item_number, reason)
            continue

        left = days_remaining(order.purchase_date, run_today, settings.price_adjustment_window_days)
        dl = deadline_date(order.purchase_date, settings.price_adjustment_window_days)

        if order.channel == Channel.WAREHOUSE:
            order.check_status = CheckStatus.SKIPPED_WAREHOUSE
            if m := due_milestone_day(order.purchase_date, run_today, order.warehouse_reminders_sent, settings.warehouse_reminder_days, settings.price_adjustment_window_days):
                title, body = format_warehouse_reminder_alert(order, m, days_since_purchase(order.purchase_date, run_today), left, dl)
                notifier.send(title, body, priority="default")
                summary.alerts_rendered.append(body)
                order.warehouse_reminders_sent.append(m)
                summary.warehouse_reminders_sent += 1
            store.upsert_order(order)
            continue

        if (disc := promo_offers.get(order.item_number)) and disc > 0:
            p_price = max(Decimal("0.01"), (order.price_paid - disc).quantize(Decimal("0.01")))
            order.check_status = CheckStatus.OK
            _record_and_alert_drop(order, p_price, order.promo_end_date, f"Matched official Costco promo (-${disc:.2f})", settings, notifier, summary, run_today, left, dl)
            store.upsert_order(order)
            continue

        if not should_check_online_order(order, run_today, settings.price_adjustment_window_days):
            if order.check_status == CheckStatus.MEMBER_ONLY:
                manual_pending.append((order, due_milestone_day(order.purchase_date, run_today, order.manual_escalations_sent, settings.manual_check_escalation_days, settings.price_adjustment_window_days)))
                summary.manual_checks_flagged += 1
            continue

        if summary.circuit_breaker_tripped:
            res = PriceCheckResult(CheckStatus.MANUAL_CHECK_NEEDED, reason="Skipped after circuit breaker tripped", is_rate_limited_or_blocked=True)
        else:
            res = checker.check_order(order)
            summary.online_checked += 1
            consecutive_blocks = consecutive_blocks + 1 if res.is_rate_limited_or_blocked else 0
            if consecutive_blocks >= settings.circuit_breaker_consecutive_blocks:
                summary.circuit_breaker_tripped = True
                logger.warning("Circuit breaker tripped after %d consecutive blocked responses.", consecutive_blocks)

        store.record_price_history(order.doc_id, res)
        order.last_checked_at, order.check_status, order.check_error = res.checked_at, res.status, res.reason
        if res.status == CheckStatus.OK and res.current_price is not None:
            _record_and_alert_drop(order, res.current_price, res.promo_end_date, res.promo_label, settings, notifier, summary, run_today, left, dl)
        else:
            summary.manual_checks_flagged += 1
            manual_pending.append((order, due_milestone_day(order.purchase_date, run_today, order.manual_escalations_sent, settings.manual_check_escalation_days, settings.price_adjustment_window_days)))
        store.upsert_order(order)

    if manual_pending:
        last_raw = store.get_state("weekly_digest").get("last_sent_date")
        weekly_due = not last_raw or (run_today - date.fromisoformat(str(last_raw))).days >= settings.weekly_digest_interval_days
        has_urgent = any(u is not None for _, u in manual_pending)
        if has_urgent or weekly_due:
            items = []
            for o, u_day in manual_pending:
                items.append((o, days_remaining(o.purchase_date, run_today, settings.price_adjustment_window_days), deadline_date(o.purchase_date, settings.price_adjustment_window_days), resolve_product_url(o), u_day is not None))
                if u_day is not None:
                    o.manual_escalations_sent.append(u_day)
                    store.upsert_order(o)
            title, body = format_manual_check_summary_alert(items, is_urgent=has_urgent)
            notifier.send(title, body, priority="high" if has_urgent else "low")
            summary.alerts_rendered.append(body)
            summary.manual_summary_sent = True
            if weekly_due:
                store.set_state("weekly_digest", {"last_sent_date": run_today.isoformat()})

    logger.info("Completed daily job: active=%d checked=%d drops=%d wh=%d manual=%d archived=%d ineligible=%d breaker=%s", summary.active_evaluated, summary.online_checked, summary.online_drops_alerted, summary.warehouse_reminders_sent, summary.manual_checks_flagged, summary.archived_expired, summary.flagged_ineligible, summary.circuit_breaker_tripped)
    return summary


def execute_local_dry_run(reference_date: date | None = None) -> RunSummary:
    today = reference_date or date(2026, 12, 6)
    p_end = today + timedelta(days=3)
    settings = BotSettings(timezone="America/Los_Angeles", alert_channel="console", dry_run=True)
    configure_logging("INFO")

    class _MockChecker:
        def check_order(self, o: Order) -> PriceCheckResult:
            assert o.channel != Channel.WAREHOUSE, "Warehouse order checked online!"
            if o.order_id == "1098451203":
                return parse_costco_product_html(f'<script type="application/ld+json">{{"@type":"Product","offers":{{"price":"219.99","priceValidUntil":"{p_end.isoformat()}"}}}}</script><p>Valid through {p_end.strftime("%m/%d/%Y")}</p>', 200)
            return parse_costco_product_html("<h1>Sign in to see price</h1>Member Only Item", 200)

        def close(self) -> None:
            pass

    mocks = [
        Order("1098451203", "1782491", "LG 27-inch UltraGear QHD Gaming Monitor", Channel.ONLINE, today - timedelta(days=10), Decimal("269.99"), product_url="https://www.costco.com/lg-27-ultragear-monitor.product.1782491.html", shipping_status=ShippingStatus.DELIVERED, notes="Membership #1118-2930-4122"),
        Order("WH-20261121-041", "1640228", "Dyson V15 Detect Cordless Stick Vacuum", Channel.WAREHOUSE, today - timedelta(days=15), Decimal("599.99"), warehouse_location="Costco Culver City Warehouse #479", shipping_status=ShippingStatus.PICKED_UP),
        Order("1098459988", "1830512", "Apple MacBook Air 13-inch M4 16GB/512GB", Channel.ONLINE, today - timedelta(days=12), Decimal("1049.99"), product_url="https://www.costco.com/macbook-air-13-m4.product.1830512.html", shipping_status=ShippingStatus.DELIVERED),
        Order("1098457777", "1768080", "1 oz Gold Bar PAMP Suisse Lady Fortuna Veriscan", Channel.ONLINE, today - timedelta(days=5), Decimal("2699.99"), shipping_status=ShippingStatus.DELIVERED),
    ]
    return run_daily_job(settings, InMemoryStore(mocks), _MockChecker(), Notifier(settings, NotifySecretConfig()), today=today)


def main() -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    checker = CostcoPublicPriceChecker(settings.request_delay_min_seconds, settings.request_delay_max_seconds, settings.request_timeout_seconds)
    notifier = Notifier(settings, load_notify_secret(settings))
    try:
        run_daily_job(settings, create_store(settings), checker, notifier)
        return 0
    finally:
        checker.close()
        notifier.close()


if __name__ == "__main__":
    sys.exit(main())
