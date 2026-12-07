"""Tests for seamless Costco receipt scanning, Instant Savings subtraction, SSRF guards, and claim email drafts."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from hypothesis import given, strategies as st

from costco_bot.core import Channel, Order, OrderStatus, validate_costco_url, validate_webhook_url
from costco_bot.receipt import build_claim_email_draft, build_mailto_url, parse_receipt_text, write_eml_draft


def test_scan_full_costco_warehouse_receipt_with_discounts_dupes_and_redaction() -> None:
    sample_receipt = """
    COSTCO WHOLESALE
    CULVER CITY #479
    Member 111829304122
    12/06/2026 10:14 AM

    E 1640228 DYSON V15 DETECT        599.99 Y
    0000342100 /1640228               100.00-
    E 1782491 LG 27 MONITOR           269.99 Y
    E 1782491 LG 27 MONITOR           269.99 Y
      1234567 ROTISSERIE CHICKEN        4.99 N
    E 1768080 1 OZ GOLD BAR PAMP     2699.99 N
    SUBTOTAL                         3744.95
    TAX                                85.00
    TOTAL                            3829.95
    VISA                             3829.95
    """
    scan = parse_receipt_text(sample_receipt, fallback_date=date(2026, 12, 1), min_item_price=Decimal("15.00"))
    assert scan.channel == Channel.WAREHOUSE
    assert scan.purchase_date == date(2026, 12, 6)
    assert scan.warehouse_location == "CULVER CITY #479"
    assert scan.discounts_applied == 1
    assert scan.skipped_low_price == 1  # Rotisserie chicken ($4.99) skipped

    by_item = {o.item_number: o for o in scan.orders}
    assert set(by_item.keys()) == {"1640228", "1782491", "1768080"}
    # Instant Savings $100.00- subtracted cleanly from Dyson ($599.99 -> $499.99)
    assert by_item["1640228"].price_paid == Decimal("499.99")
    assert by_item["1640228"].quantity == 1
    # Duplicate LG monitors aggregated to quantity=2
    assert by_item["1782491"].price_paid == Decimal("269.99")
    assert by_item["1782491"].quantity == 2
    # Gold bullion auto-flagged ineligible
    assert by_item["1768080"].status == OrderStatus.INELIGIBLE
    # Membership number NEVER appears in any parsed order
    for o in scan.orders:
        assert "111829304122" not in str(o.to_dict())


def test_claim_email_draft_and_eml_generation(tmp_path: Path) -> None:
    order = Order(
        order_id="1098451203",
        item_number="1782491",
        item_name="LG 27-inch UltraGear Monitor",
        channel=Channel.ONLINE,
        purchase_date=date(2026, 12, 1),
        price_paid=Decimal("269.99"),
        product_url="https://www.costco.com/lg-monitor.product.1782491.html",
    )
    subj, body = build_claim_email_draft(
        order, Decimal("219.99"), "https://customerservice.costco.com/app/answers/answer_view/a_id/628", date(2026, 12, 24)
    )
    assert "1098451203" in subj
    assert "$50.00" in body
    assert "2026-12-24" in body
    mailto = build_mailto_url(subj, body)
    assert mailto.startswith("mailto:?subject=")

    eml = write_eml_draft(tmp_path / "draft.eml", subj, body)
    raw_eml = eml.read_text(encoding="utf-8")
    assert "X-Unsent: 1" in raw_eml
    assert "1098451203" in raw_eml


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://www.costco.com/item.html",
        "https://evil.example.com/costco.com",
        "http://169.254.169.254/latest/meta-data/",
        "https://127.0.0.1/admin",
        "file:///etc/passwd",
        "https://user:pass@www.costco.com/item.html",
    ],
)
def test_ssrf_blocks_untrusted_product_and_webhook_urls(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_costco_url(bad_url)
    with pytest.raises(ValueError):
        validate_webhook_url(bad_url)


def test_ssrf_allows_legitimate_costco_and_webhook_urls() -> None:
    assert validate_costco_url("https://www.costco.com/lg.product.1782491.html") is not None
    assert validate_webhook_url("https://ntfy.sh/costco-bot-12345678").startswith("https://ntfy.sh/")
    assert validate_webhook_url("https://discord.com/api/webhooks/123/abc").startswith("https://discord.com/")
    assert validate_webhook_url("https://hooks.slack.com/services/T0/B0/XX").startswith("https://hooks.slack.com/")


@given(
    raw_text=st.text(max_size=500),
    d12=st.from_regex(r"\d{12}", fullmatch=True),
)
def test_prop_receipt_scanner_never_crashes_or_leaks_membership(raw_text: str, d12: str) -> None:
    scan = parse_receipt_text(f"Member #{d12}\n{raw_text}", fallback_date=date(2026, 12, 6))
    for order in scan.orders:
        assert order.price_paid > 0
        assert order.quantity >= 1
        assert d12 not in str(order.to_dict())


def test_warehouse_receipt_date_at_bottom_is_used():
    from datetime import date
    from costco_bot.receipt import parse_receipt_text

    text = "ALHAMBRA #428\n" + "\n".join(f"E 10000{i:02d} ITEM{i} 20.00 N" for i in range(20)) + "\nTOTAL 400.00\n12/06/2026 17:37\n"
    r = parse_receipt_text(text, fallback_date=date(2026, 12, 7))
    assert r.purchase_date == date(2026, 12, 6)
    assert r.order_id == "WH-20261206"
