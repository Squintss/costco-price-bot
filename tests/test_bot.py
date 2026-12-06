"""Focused unit & end-to-end verification tests for parsing, exclusions, CLI, and dry-run."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from costco_bot.checker import CostcoPublicPriceChecker, parse_costco_product_html
from costco_bot.core import (
    BotSettings,
    Channel,
    CheckStatus,
    Order,
    detect_ineligibility,
    load_notify_secret,
    mask_membership_number,
)
from costco_bot.job import execute_local_dry_run, parse_costco_order_email


@pytest.mark.parametrize(
    "item_name,source,is_reseller,expected",
    [
        ("1 oz Gold Bar PAMP Suisse Lady Fortuna", "manual", False, "bullion"),
        ("2026 American Silver Eagle 20-Coin Tube", "manual", False, "bullion"),
        ("Kirkland Paper Towels", "instacart", False, "Instacart"),
        ("Same-Day Delivery Organic Bananas", "manual", False, "Instacart"),
        ("Commercial Espresso Machine", "manual", True, "reseller"),
    ],
)
def test_policy_exclusions(item_name: str, source: str, is_reseller: bool, expected: str) -> None:
    order = Order(
        order_id="1001", item_number="1654321", item_name=item_name,
        channel=Channel.ONLINE, purchase_date=date(2026, 12, 1), price_paid=Decimal("100.00"),
        source=source, is_reseller=is_reseller,
    )
    reason = detect_ineligibility(order)
    assert reason is not None and expected.lower() in reason.lower()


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
    order = Order(
        order_id="1001", item_number="1654321", item_name=eligible_name,
        channel=Channel.ONLINE, purchase_date=date(2026, 12, 1), price_paid=Decimal("25.00"),
    )
    assert detect_ineligibility(order) is None


def test_parse_json_ld_promo_member_only_and_403_polite_delay() -> None:
    html = (
        '<script type="application/ld+json">{"@type":"Product","offers":{"price":"219.99"}}</script>'
        "<p>Manufacturer's Savings valid 12/01/26 through 12/24/26.</p>"
    )
    res = parse_costco_product_html(html)
    assert res.status == CheckStatus.OK
    assert res.current_price == Decimal("219.99")
    assert res.promo_end_date == date(2026, 12, 24)

    assert parse_costco_product_html("<h1>Sign in to see price</h1>").status == CheckStatus.MEMBER_ONLY
    assert parse_costco_product_html("<title>Access Denied</title>").is_rate_limited_or_blocked is True

    sleeps: list[float] = []
    checker = CostcoPublicPriceChecker(
        delay_min=5.0, delay_max=10.0,
        fetch_fn=lambda _u, _h, _t: (403, "Forbidden", {}),
        sleep_fn=sleeps.append,
    )
    order = Order(
        order_id="1001", item_number="1782491", item_name="Monitor",
        channel=Channel.ONLINE, purchase_date=date(2026, 12, 1), price_paid=Decimal("269.99"),
    )
    r1, r2 = checker.check_order(order), checker.check_order(order)
    assert r1.http_status == 403 and r2.http_status == 403
    assert len(sleeps) == 1 and 5.0 <= sleeps[0] <= 10.0


def test_dry_run_end_to_end_and_secret_loader(monkeypatch) -> None:
    summary = execute_local_dry_run(reference_date=date(2026, 12, 6))
    assert summary.active_evaluated == 4
    assert summary.online_checked == 2
    assert summary.online_drops_alerted == 1
    assert summary.warehouse_reminders_sent == 1
    assert summary.manual_checks_flagged == 1
    assert summary.manual_summary_sent is True
    assert summary.flagged_ineligible == 1
    joined = "\n".join(summary.alerts_rendered)
    assert "URGENT - SALE EXPIRES: 2026-12-09" in joined
    assert "$50.00" in joined
    assert "membership card only" in joined.lower()
    assert "1118-2930-4122" not in joined
    assert mask_membership_number("111829304122") == "****-****-4122"

    monkeypatch.setenv("COSTCO_BOT_NOTIFY_CONFIG", '{"ntfy_url":"https://ntfy.sh/test-topic-xyz"}')
    cfg = load_notify_secret(BotSettings(storage_backend="json", alert_channel="ntfy", dry_run=False))
    assert cfg.ntfy_url == "https://ntfy.sh/test-topic-xyz"

    parsed = parse_costco_order_email(
        "Your Costco.com Order Number 1098451203",
        "Order Date: 12/01/2026\nLG Monitor Item #1782491 $269.99\nhttps://www.costco.com/lg.product.1782491.html",
        fallback_date=date(2026, 12, 6),
    )
    assert len(parsed) == 1 and parsed[0].price_paid == Decimal("269.99")
