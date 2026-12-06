"""Cloud Run Job daily execution entrypoint (scale-to-zero)."""

from __future__ import annotations

import logging
import sys
from datetime import date, datetime
from decimal import Decimal

from costco_bot.checker import CostcoPublicPriceChecker, PriceChecker, resolve_product_url
from costco_bot.config import BotSettings, load_notify_secret, load_settings
from costco_bot.intake_gmail import ingest_from_burner_gmail
from costco_bot.models import (
    Channel,
    CheckStatus,
    ManualCheckItem,
    ManualCheckSummaryAlert,
    OnlinePriceDropAlert,
    Order,
    OrderStatus,
    PriceCheckResult,
    RunSummary,
    WarehouseReminderAlert,
    utc_now,
)
from costco_bot.notifier import (
    Notifier,
    format_manual_check_summary_alert,
    format_online_price_drop_alert,
    format_warehouse_reminder_alert,
)
from costco_bot.policy import (
    calculate_potential_refund,
    days_remaining,
    days_since_purchase,
    deadline_date,
    detect_ineligibility,
    due_manual_escalation_day,
    due_warehouse_reminder_day,
    is_expired,
    should_alert_online_drop,
    should_check_online_order,
)
from costco_bot.redaction import configure_logging
from costco_bot.storage import OrderStore, create_store

logger = logging.getLogger(__name__)


def _is_weekly_digest_due(store: OrderStore, today: date, interval_days: int) -> bool:
    state = store.get_state("weekly_digest")
    last_sent_raw = state.get("last_sent_date")
    if not last_sent_raw:
        return True
    try:
        last_sent = date.fromisoformat(str(last_sent_raw))
    except ValueError:
        return True
    return (today - last_sent).days >= interval_days


def run_daily_job(
    settings: BotSettings,
    store: OrderStore,
    checker: PriceChecker,
    notifier: Notifier,
    today: date | None = None,
    extra_promo_offers: dict[str, Decimal] | None = None,
) -> RunSummary:
    """Execute one complete daily pass: intake -> policy -> price check -> notify -> archive."""
    run_today = today or datetime.now(settings.tzinfo).date()
    summary = RunSummary(run_date=run_today)
    promo_offers: dict[str, Decimal] = dict(extra_promo_offers or {})

    # 1. Optional Option A intake (disabled by default in Option B manual mode)
    if settings.intake_mode == "gmail" and not settings.dry_run:
        ingested, gmail_promos = ingest_from_burner_gmail(settings, run_today)
        promo_offers.update(gmail_promos)
        for incoming in ingested:
            if store.get_order(incoming.doc_id) is None:
                store.upsert_order(incoming)
                summary.ingested_orders += 1

    active_orders = store.list_orders(status=OrderStatus.ACTIVE)
    active_orders.sort(key=lambda o: (o.purchase_date, o.order_id, o.item_number))
    summary.active_evaluated = len(active_orders)
    logger.info("Starting Costco daily job for %s (%d active order(s)).", run_today.isoformat(), len(active_orders))

    consecutive_blocks = 0
    manual_items_pending: list[tuple[Order, int | None]] = []

    for order in active_orders:
        # 2. Enforce 30-day window strictly from purchase_date (auto-archive past Day 30)
        if is_expired(order.purchase_date, run_today, settings.price_adjustment_window_days):
            order.status = OrderStatus.ARCHIVED
            store.upsert_order(order)
            summary.archived_expired += 1
            logger.info("Auto-archived expired order=%s item=%s (purchased %s).", order.order_id, order.item_number, order.purchase_date)
            continue

        # 3. Auto-flag and skip ineligible items (bullion, coins, Instacart, resellers)
        ineligible_reason = detect_ineligibility(order)
        if ineligible_reason:
            order.status = OrderStatus.INELIGIBLE
            order.ineligible_reason = ineligible_reason
            order.check_status = CheckStatus.SKIPPED_INELIGIBLE
            store.upsert_order(order)
            summary.flagged_ineligible += 1
            logger.info("Flagged ineligible order=%s item=%s (%s).", order.order_id, order.item_number, ineligible_reason)
            continue

        left = days_remaining(order.purchase_date, run_today, settings.price_adjustment_window_days)
        deadline = deadline_date(order.purchase_date, settings.price_adjustment_window_days)

        # 4A. WAREHOUSE CHANNEL (STRICT SEPARATION: NEVER compare with Costco.com prices!)
        if order.channel == Channel.WAREHOUSE:
            order.check_status = CheckStatus.SKIPPED_WAREHOUSE
            milestone = due_warehouse_reminder_day(
                order,
                run_today,
                reminder_days=settings.warehouse_reminder_days,
                window_days=settings.price_adjustment_window_days,
            )
            if milestone is not None:
                alert = WarehouseReminderAlert(
                    order_id=order.order_id,
                    item_number=order.item_number,
                    item_name=order.item_name,
                    purchase_date=order.purchase_date,
                    price_paid=order.price_paid,
                    quantity=order.quantity,
                    warehouse_location=order.warehouse_location,
                    milestone_day=milestone,
                    days_elapsed=days_since_purchase(order.purchase_date, run_today),
                    days_left=left,
                    deadline_date=deadline,
                )
                title, body = format_warehouse_reminder_alert(alert)
                notifier.send(title, body, priority="default")
                summary.alerts_rendered.append(body)
                order.warehouse_reminders_sent.append(milestone)
                summary.warehouse_reminders_sent += 1
            store.upsert_order(order)
            continue

        # 4B. ONLINE CHANNEL (Costco.com orders)
        # First: zero-scraping promo-offer match if an official Instant Savings discount matched this item
        promo_discount = promo_offers.get(order.item_number)
        if promo_discount is not None and promo_discount > 0:
            promo_price = max(Decimal("0.01"), (order.price_paid - promo_discount).quantize(Decimal("0.01")))
            if should_alert_online_drop(
                order, promo_price, order.promo_end_date, settings.min_refund_threshold, run_today
            ):
                refund = calculate_potential_refund(order.price_paid, promo_price, order.quantity)
                alert = OnlinePriceDropAlert(
                    order_id=order.order_id,
                    item_number=order.item_number,
                    item_name=order.item_name,
                    purchase_date=order.purchase_date,
                    price_paid=order.price_paid,
                    current_price=promo_price,
                    quantity=order.quantity,
                    potential_refund=refund,
                    shipping_status=order.shipping_status,
                    days_left=left,
                    deadline_date=deadline,
                    promo_end_date=order.promo_end_date,
                    promo_label=f"Matched official Costco promo (-${promo_discount:.2f})",
                    product_url=resolve_product_url(order),
                    price_adjustment_portal_url=settings.costco_price_adjustment_url,
                )
                title, body = format_online_price_drop_alert(alert)
                notifier.send(
                    title,
                    body,
                    priority="high",
                    click_url=settings.costco_price_adjustment_url,
                )
                summary.alerts_rendered.append(body)
                order.last_checked_price = promo_price
                if order.lowest_seen_price is None or promo_price < order.lowest_seen_price:
                    order.lowest_seen_price = promo_price
                order.last_notified_price = promo_price
                order.last_notified_at = utc_now()
                order.check_status = CheckStatus.OK
                summary.online_drops_alerted += 1
                store.upsert_order(order)
                continue

        # Already known member-only item: skip web request and route straight to manual reminders
        if not should_check_online_order(order, run_today, settings.price_adjustment_window_days):
            if order.check_status == CheckStatus.MEMBER_ONLY:
                urgent_day = due_manual_escalation_day(
                    order, run_today, settings.manual_check_escalation_days, settings.price_adjustment_window_days
                )
                manual_items_pending.append((order, urgent_day))
                summary.manual_checks_flagged += 1
            continue

        # Circuit breaker: stop sending HTTP requests if consecutive blocks occurred in this run
        if summary.circuit_breaker_tripped:
            result = PriceCheckResult(
                status=CheckStatus.MANUAL_CHECK_NEEDED,
                reason="Skipped after circuit breaker tripped on earlier blocked requests",
                is_rate_limited_or_blocked=True,
            )
        else:
            result = checker.check_order(order)
            summary.online_checked += 1
            if result.is_rate_limited_or_blocked:
                consecutive_blocks += 1
                if consecutive_blocks >= settings.circuit_breaker_consecutive_blocks:
                    summary.circuit_breaker_tripped = True
                    logger.warning(
                        "Circuit breaker tripped after %d consecutive blocked/rate-limited responses. "
                        "Routing remaining online items to manual_check_needed.",
                        consecutive_blocks,
                    )
            else:
                consecutive_blocks = 0

        store.record_price_history(order.doc_id, result)
        order.last_checked_at = result.checked_at
        order.check_status = result.status
        order.check_error = result.reason

        if result.status == CheckStatus.OK and result.current_price is not None:
            order.last_checked_price = result.current_price
            if order.lowest_seen_price is None or result.current_price < order.lowest_seen_price:
                order.lowest_seen_price = result.current_price
            order.promo_end_date = result.promo_end_date
            order.promo_label = result.promo_label

            if should_alert_online_drop(
                order,
                result.current_price,
                result.promo_end_date,
                settings.min_refund_threshold,
                run_today,
                settings.price_adjustment_window_days,
            ):
                refund = calculate_potential_refund(order.price_paid, result.current_price, order.quantity)
                alert = OnlinePriceDropAlert(
                    order_id=order.order_id,
                    item_number=order.item_number,
                    item_name=order.item_name,
                    purchase_date=order.purchase_date,
                    price_paid=order.price_paid,
                    current_price=result.current_price,
                    quantity=order.quantity,
                    potential_refund=refund,
                    shipping_status=order.shipping_status,
                    days_left=left,
                    deadline_date=deadline,
                    promo_end_date=result.promo_end_date,
                    promo_label=result.promo_label,
                    product_url=resolve_product_url(order),
                    price_adjustment_portal_url=settings.costco_price_adjustment_url,
                )
                urgent_promo = (
                    result.promo_end_date is not None and (result.promo_end_date - run_today).days <= 3
                )
                title, body = format_online_price_drop_alert(alert)
                notifier.send(
                    title,
                    body,
                    priority="high" if urgent_promo else "default",
                    click_url=settings.costco_price_adjustment_url,
                )
                summary.alerts_rendered.append(body)
                order.last_notified_price = result.current_price
                order.last_notified_at = utc_now()
                summary.online_drops_alerted += 1
        else:
            summary.manual_checks_flagged += 1
            urgent_day = due_manual_escalation_day(
                order, run_today, settings.manual_check_escalation_days, settings.price_adjustment_window_days
            )
            manual_items_pending.append((order, urgent_day))

        store.upsert_order(order)

    # 5. Send weekly summary (or urgent Day 25/28 escalation) for uncheckable / member-only items
    if manual_items_pending:
        has_urgent = any(urgent_day is not None for _, urgent_day in manual_items_pending)
        weekly_due = _is_weekly_digest_due(store, run_today, settings.weekly_digest_interval_days)
        if has_urgent or weekly_due:
            items_payload: list[ManualCheckItem] = []
            for order, urgent_day in manual_items_pending:
                left = days_remaining(order.purchase_date, run_today, settings.price_adjustment_window_days)
                deadline = deadline_date(order.purchase_date, settings.price_adjustment_window_days)
                items_payload.append(
                    ManualCheckItem(
                        order_id=order.order_id,
                        item_number=order.item_number,
                        item_name=order.item_name,
                        price_paid=order.price_paid,
                        days_left=left,
                        deadline_date=deadline,
                        product_url=resolve_product_url(order),
                        reason=order.check_error or order.check_status.value,
                        urgent=urgent_day is not None,
                    )
                )
                if urgent_day is not None and urgent_day not in order.manual_escalations_sent:
                    order.manual_escalations_sent.append(urgent_day)
                    store.upsert_order(order)

            digest_title = (
                f"Costco Urgent Manual Check ({len(items_payload)} item(s) expiring soon)"
                if has_urgent
                else f"Costco Weekly Manual Price Check ({len(items_payload)} item(s))"
            )
            digest_alert = ManualCheckSummaryAlert(
                title=digest_title,
                is_urgent_escalation=has_urgent,
                items=items_payload,
            )
            title, body = format_manual_check_summary_alert(digest_alert)
            notifier.send(title, body, priority="high" if has_urgent else "low")
            summary.alerts_rendered.append(body)
            summary.manual_summary_sent = True
            if weekly_due:
                store.set_state("weekly_digest", {"last_sent_date": run_today.isoformat()})

    logger.info(
        "Completed Costco daily job: active=%d online_checked=%d drops=%d "
        "warehouse_reminders=%d manual_flagged=%d archived=%d ineligible=%d circuit_breaker=%s",
        summary.active_evaluated,
        summary.online_checked,
        summary.online_drops_alerted,
        summary.warehouse_reminders_sent,
        summary.manual_checks_flagged,
        summary.archived_expired,
        summary.flagged_ineligible,
        summary.circuit_breaker_tripped,
    )
    return summary


def main() -> int:
    """Scheduled job entrypoint (GitHub Actions or Google Cloud Run Jobs)."""
    settings = load_settings()
    configure_logging(settings.log_level)

    store = create_store(settings)
    secret_config = load_notify_secret(settings)
    checker = CostcoPublicPriceChecker(
        delay_min=settings.request_delay_min_seconds,
        delay_max=settings.request_delay_max_seconds,
        timeout=settings.request_timeout_seconds,
    )
    notifier = Notifier(settings, secret_config)

    try:
        run_daily_job(settings=settings, store=store, checker=checker, notifier=notifier)
        return 0
    finally:
        checker.close()
        notifier.close()


if __name__ == "__main__":
    sys.exit(main())
