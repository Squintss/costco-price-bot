"""Costco 30-day policy engine: deadline clock, exclusions, and strict channel separation."""

from __future__ import annotations

import re
from datetime import date, timedelta
from decimal import Decimal

from costco_bot.models import Channel, CheckStatus, Order, OrderStatus

# Precious metals / bullion / coins exclusion patterns (crafted to avoid false positives on groceries/watches)
_BULLION_COIN_PATTERNS = [
    re.compile(r"(?i)\b(?:gold|silver|platinum|palladium)\s+(?:bar|bars|bullion|ingot|coin|coins|round|rounds)\b"),
    re.compile(r"(?i)\bbullion\b"),
    re.compile(r"(?i)\bpamp\s+suisse\b"),
    re.compile(r"(?i)\brand\s+refinery\b"),
    re.compile(r"(?i)\b(?:american|canadian)\s+(?:gold|silver)?\s*(?:eagle|buffalo|maple\s+leaf)\b"),
    re.compile(r"(?i)\b(?:krugerrand|sovereign|britannia)\s+(?:gold|silver|coin)\b"),
    re.compile(r"(?i)\b\d+(?:\.\d+)?\s*(?:oz|ounce|gram|g)\s+(?:24k\s+)?(?:gold|silver|platinum)\b"),
    re.compile(r"(?i)\b(?:999\.9|9999|\.9999)\s+fine\s+(?:gold|silver)\b"),
    re.compile(r"(?i)\bprecious\s+metal(?:s)?\b"),
]

_INSTACART_PATTERNS = [
    re.compile(r"(?i)\binstacart\b"),
    re.compile(r"(?i)sameday\.costco\.com"),
    re.compile(r"(?i)\bsame[\s-]?day\s+delivery\b"),
]

_RESELLER_PATTERNS = [
    re.compile(r"(?i)\breseller\b"),
    re.compile(r"(?i)\bfor\s+resale\b"),
    re.compile(r"(?i)\bwholesale\s+resale\b"),
    re.compile(r"(?i)\bresale\s+certificate\b"),
]


def deadline_date(purchase_date: date, window_days: int = 30) -> date:
    """Calculate the 30-day deadline strictly from purchase_date (never delivery date)."""
    return purchase_date + timedelta(days=window_days)


def days_since_purchase(purchase_date: date, today: date) -> int:
    """Whole calendar days elapsed since the purchase date."""
    return (today - purchase_date).days


def days_remaining(purchase_date: date, today: date, window_days: int = 30) -> int:
    """Whole calendar days remaining until the 30-day price adjustment deadline (inclusive of Day 30)."""
    return (deadline_date(purchase_date, window_days) - today).days


def is_expired(purchase_date: date, today: date, window_days: int = 30) -> bool:
    """True strictly after Day 30 has passed."""
    return days_remaining(purchase_date, today, window_days) < 0


def detect_ineligibility(order: Order) -> str | None:
    """Return an exclusion reason if the item is ineligible for Costco price adjustments, else None."""
    if order.is_reseller:
        return "Ineligible: reseller order"

    combined_text = " ".join(
        part for part in (order.item_name, order.source, order.product_url or "", order.notes) if part
    )

    for pattern in _INSTACART_PATTERNS:
        if pattern.search(combined_text):
            return "Ineligible: Instacart / Same-Day order"

    for pattern in _RESELLER_PATTERNS:
        if pattern.search(combined_text):
            return "Ineligible: reseller order"

    for pattern in _BULLION_COIN_PATTERNS:
        if pattern.search(combined_text):
            return "Ineligible: gold/silver bullion or precious-metal coin"

    return None


def calculate_potential_refund(price_paid: Decimal, current_price: Decimal, quantity: int) -> Decimal:
    """Calculate (price_paid - current_price) * quantity rounded to cents."""
    diff = (price_paid - current_price) * quantity
    return diff.quantize(Decimal("0.01"))


def should_check_online_order(order: Order, today: date, window_days: int = 30) -> bool:
    """Enforce strict channel separation & skip already-known member-only, archived, or ineligible orders."""
    if order.channel != Channel.ONLINE:
        return False
    if order.status != OrderStatus.ACTIVE:
        return False
    if is_expired(order.purchase_date, today, window_days):
        return False
    if order.check_status == CheckStatus.MEMBER_ONLY:
        # Already confirmed as requiring sign-in; avoid pointless daily requests and route to manual reminders
        return False
    return True


def should_alert_online_drop(
    order: Order,
    current_price: Decimal,
    promo_end_date: date | None,
    min_threshold: Decimal,
    today: date,
    window_days: int = 30,
) -> bool:
    """Decide whether an online price drop qualifies for an alert without spamming repeats."""
    if order.channel != Channel.ONLINE:
        return False
    if order.status != OrderStatus.ACTIVE or is_expired(order.purchase_date, today, window_days):
        return False

    refund = calculate_potential_refund(order.price_paid, current_price, order.quantity)
    if refund < min_threshold:
        return False

    # First time alerting on a qualifying drop
    if order.last_notified_price is None:
        return True

    # Alert again if the price dropped even further since the last alert
    if current_price < order.last_notified_price:
        return True

    # Final-day urgency reminder if the sale expires today or tomorrow and we didn't alert today
    if promo_end_date is not None:
        days_until_promo_end = (promo_end_date - today).days
        already_notified_today = (
            order.last_notified_at is not None and order.last_notified_at.date() == today
        )
        if 0 <= days_until_promo_end <= 1 and not already_notified_today:
            return True

    return False


def due_warehouse_reminder_day(
    order: Order,
    today: date,
    reminder_days: list[int] | tuple[int, ...] = (15, 25),
    window_days: int = 30,
) -> int | None:
    """Return the milestone day (e.g., 15 or 25) due for a warehouse reminder, or None."""
    if order.channel != Channel.WAREHOUSE:
        return None
    if order.status != OrderStatus.ACTIVE:
        return None
    if is_expired(order.purchase_date, today, window_days):
        return None

    elapsed = days_since_purchase(order.purchase_date, today)
    due = [day for day in sorted(reminder_days) if elapsed >= day and day not in order.warehouse_reminders_sent]
    return due[-1] if due else None


def due_manual_escalation_day(
    order: Order,
    today: date,
    escalation_days: list[int] | tuple[int, ...] = (25, 28),
    window_days: int = 30,
) -> int | None:
    """Return urgent deadline milestone (Day 25 or Day 28) for uncheckable/member-only online items."""
    if order.channel != Channel.ONLINE:
        return None
    if order.status != OrderStatus.ACTIVE:
        return None
    if order.check_status not in (CheckStatus.MANUAL_CHECK_NEEDED, CheckStatus.MEMBER_ONLY):
        return None
    if is_expired(order.purchase_date, today, window_days):
        return None

    elapsed = days_since_purchase(order.purchase_date, today)
    due = [day for day in sorted(escalation_days) if elapsed >= day and day not in order.manual_escalations_sent]
    return due[-1] if due else None
