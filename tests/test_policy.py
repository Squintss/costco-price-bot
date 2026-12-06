"""Unit tests for Costco policy engine (30-day clock, exclusions, channel separation, redaction)."""

from __future__ import annotations

import logging
from datetime import date, timedelta
from decimal import Decimal

import pytest

from costco_bot.models import Channel, CheckStatus, Order, OrderStatus
from costco_bot.policy import (
    calculate_potential_refund,
    days_remaining,
    detect_ineligibility,
    due_manual_escalation_day,
    due_warehouse_reminder_day,
    is_expired,
    should_alert_online_drop,
    should_check_online_order,
)
from costco_bot.redaction import RedactingFilter, mask_membership_number, redact_text


def _sample_order(**overrides) -> Order:
    base = dict(
        order_id="1048291032",
        item_number="1654321",
        item_name="Sony WH-1000XM5 Wireless Headphones",
        channel=Channel.ONLINE,
        purchase_date=date(2026, 11, 20),
        price_paid=Decimal("329.99"),
        quantity=1,
    )
    base.update(overrides)
    return Order(**base)


def test_30_day_window_uses_purchase_date_strictly() -> None:
    purchase = date(2026, 11, 1)
    assert days_remaining(purchase, date(2026, 12, 1)) == 0
    assert not is_expired(purchase, date(2026, 12, 1))
    assert days_remaining(purchase, date(2026, 12, 2)) == -1
    assert is_expired(purchase, date(2026, 12, 2))


@pytest.mark.parametrize(
    "item_name,source,is_reseller,expected_fragment",
    [
        ("1 oz Gold Bar PAMP Suisse Lady Fortuna", "manual", False, "bullion"),
        ("2026 American Silver Eagle 20-Coin Tube", "manual", False, "bullion"),
        ("10 oz Silver Bar Rand Refinery", "manual", False, "bullion"),
        ("Kirkland Paper Towels", "instacart", False, "Instacart"),
        ("Same-Day Delivery Organic Bananas", "manual", False, "Instacart"),
        ("Commercial Espresso Machine", "manual", True, "reseller"),
    ],
)
def test_exclusions_flagged_correctly(
    item_name: str, source: str, is_reseller: bool, expected_fragment: str
) -> None:
    order = _sample_order(item_name=item_name, source=source, is_reseller=is_reseller)
    reason = detect_ineligibility(order)
    assert reason is not None
    assert expected_fragment.lower() in reason.lower()


@pytest.mark.parametrize(
    "eligible_name",
    [
        "Pepperidge Farm Goldfish Crackers 45-pack",
        "Apple Watch Series 10 Rose Gold Aluminum",
        "Stainless Steel Silverware Flatware Set",
        "Energizer 2032 Lithium Coin Battery 12-pack",
    ],
)
def test_eligible_items_not_false_positived(eligible_name: str) -> None:
    order = _sample_order(item_name=eligible_name)
    assert detect_ineligibility(order) is None


def test_strict_channel_separation_never_checks_warehouse_online() -> None:
    wh_order = _sample_order(channel=Channel.WAREHOUSE)
    today = date(2026, 12, 5)
    assert should_check_online_order(wh_order, today) is False
    assert should_alert_online_drop(wh_order, Decimal("199.99"), None, Decimal("5.00"), today) is False


def test_warehouse_day_15_and_day_25_reminders_idempotent() -> None:
    purchase = date(2026, 11, 10)
    wh_order = _sample_order(channel=Channel.WAREHOUSE, purchase_date=purchase)

    assert due_warehouse_reminder_day(wh_order, purchase + timedelta(days=14)) is None
    assert due_warehouse_reminder_day(wh_order, purchase + timedelta(days=15)) == 15

    wh_order.warehouse_reminders_sent.append(15)
    assert due_warehouse_reminder_day(wh_order, purchase + timedelta(days=16)) is None
    assert due_warehouse_reminder_day(wh_order, purchase + timedelta(days=25)) == 25

    wh_order.warehouse_reminders_sent.append(25)
    assert due_warehouse_reminder_day(wh_order, purchase + timedelta(days=29)) is None


def test_online_refund_math_and_threshold() -> None:
    assert calculate_potential_refund(Decimal("100.00"), Decimal("97.00"), 2) == Decimal("6.00")
    order = _sample_order(price_paid=Decimal("100.00"), quantity=2)
    today = date(2026, 12, 1)
    assert should_alert_online_drop(order, Decimal("98.00"), None, Decimal("5.00"), today) is False
    assert should_alert_online_drop(order, Decimal("97.00"), None, Decimal("5.00"), today) is True


def test_member_only_skipped_for_daily_scraping_and_escalated_day_25() -> None:
    purchase = date(2026, 11, 10)
    order = _sample_order(purchase_date=purchase, check_status=CheckStatus.MEMBER_ONLY)
    assert should_check_online_order(order, purchase + timedelta(days=12)) is False
    assert due_manual_escalation_day(order, purchase + timedelta(days=20)) is None
    assert due_manual_escalation_day(order, purchase + timedelta(days=25)) == 25


def test_membership_number_and_secrets_redacted_in_logs() -> None:
    raw = (
        "Order 1048291032 Item 1654321 for Membership #: 111829304122 "
        "card 1118-2930-4122 webhook https://discord.com/api/webhooks/12345/abcdefsecret "
        "Authorization: Bearer super_secret_token_999"
    )
    redacted = redact_text(raw)
    assert "111829304122" not in redacted
    assert "1118-2930-4122" not in redacted
    assert "abcdefsecret" not in redacted
    assert "super_secret_token_999" not in redacted
    # Order number (10 digits) and item number (7 digits) remain intact
    assert "1048291032" in redacted
    assert "1654321" in redacted
    assert mask_membership_number("111829304122") == "****-****-4122"

    # Verify logging.Filter scrubs records cleanly
    flt = RedactingFilter(extra_secrets=["my-private-ntfy-topic"])
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname="",
        lineno=1,
        msg="Sending to my-private-ntfy-topic for member_id=%s",
        args=("111988776655",),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    assert "111988776655" not in rec.msg
    assert "my-private-ntfy-topic" not in rec.msg
