"""Unit tests for polite Costco.com price parsing, promo end dates, and anti-bot fallback."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import httpx
import respx

from costco_bot.checker import CostcoPublicPriceChecker, parse_costco_product_html
from costco_bot.models import Channel, CheckStatus, Order


def _online_order() -> Order:
    return Order(
        order_id="1048291032",
        item_number="1782491",
        item_name="LG 27-inch UltraGear Monitor",
        channel=Channel.ONLINE,
        purchase_date=date(2026, 11, 25),
        price_paid=Decimal("269.99"),
        product_url="https://www.costco.com/lg-monitor.product.1782491.html",
    )


def test_parse_json_ld_price_and_instant_savings_end_date() -> None:
    html = """
    <html>
      <head>
        <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "Product",
            "name": "LG Monitor",
            "offers": { "@type": "Offer", "price": "219.99" }
          }
        </script>
      </head>
      <body>
        <p>Manufacturer's Savings is valid 12/01/26 through 12/24/26.</p>
      </body>
    </html>
    """
    result = parse_costco_product_html(html)
    assert result.status == CheckStatus.OK
    assert result.current_price == Decimal("219.99")
    assert result.promo_end_date == date(2026, 12, 24)


def test_parse_member_only_gate_cleanly() -> None:
    html = "<html><body><div class='price'>Sign in to see price</div><p>Member Only Item</p></body></html>"
    result = parse_costco_product_html(html)
    assert result.status == CheckStatus.MEMBER_ONLY
    assert result.current_price is None
    assert result.is_rate_limited_or_blocked is False


def test_parse_access_denied_or_verification_gate_without_crashing() -> None:
    html = "<html><head><title>Access Denied</title></head><body>You don't have permission to access this resource.</body></html>"
    result = parse_costco_product_html(html, http_status=200)
    assert result.status == CheckStatus.MANUAL_CHECK_NEEDED
    assert result.current_price is None
    assert result.is_rate_limited_or_blocked is True


@respx.mock
def test_http_403_and_polite_delay_behavior() -> None:
    order = _online_order()
    respx.get(order.product_url).mock(return_value=httpx.Response(403, text="Forbidden"))

    sleeps: list[float] = []
    checker = CostcoPublicPriceChecker(
        delay_min=5.0,
        delay_max=10.0,
        sleep_fn=sleeps.append,
    )
    try:
        r1 = checker.check_order(order)
        r2 = checker.check_order(order)
    finally:
        checker.close()

    assert r1.status == CheckStatus.MANUAL_CHECK_NEEDED
    assert r1.http_status == 403
    assert r1.is_rate_limited_or_blocked is True
    assert r2.status == CheckStatus.MANUAL_CHECK_NEEDED
    # First request executes immediately; second waits within [5.0, 10.0] seconds
    assert len(sleeps) == 1
    assert 5.0 <= sleeps[0] <= 10.0
