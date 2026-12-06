"""Offline dry-run verification harness (1 mock online order + 1 mock warehouse order + edge cases)."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from costco_bot.checker import parse_costco_product_html
from costco_bot.config import BotSettings, NotifySecretConfig
from costco_bot.job import run_daily_job
from costco_bot.models import Channel, Order, PriceCheckResult, RunSummary, ShippingStatus
from costco_bot.notifier import Notifier
from costco_bot.redaction import configure_logging
from costco_bot.storage import InMemoryStore


class _MockDryRunChecker:
    """Deterministic local checker using realistic Costco.com HTML snippets (zero network calls)."""

    def __init__(self, promo_end: date) -> None:
        self._promo_end = promo_end
        self.checked_order_ids: list[str] = []

    def check_order(self, order: Order) -> PriceCheckResult:
        self.checked_order_ids.append(order.order_id)
        if order.channel == Channel.WAREHOUSE:
            raise AssertionError("CHANNEL VIOLATION: Warehouse order must NEVER be checked against Costco.com!")

        if order.order_id == "1098451203":
            # Realistic public Costco.com HTML with JSON-LD price drop + Instant Savings promo end date
            html = f"""
            <html>
              <head>
                <script type="application/ld+json">
                {{
                  "@context": "https://schema.org",
                  "@type": "Product",
                  "name": "LG 27-inch UltraGear QHD Gaming Monitor",
                  "offers": {{
                    "@type": "Offer",
                    "priceCurrency": "USD",
                    "price": "219.99",
                    "priceValidUntil": "{self._promo_end.isoformat()}"
                  }}
                }}
                </script>
              </head>
              <body>
                <div automation-id="productPriceOutput">$219.99</div>
                <p class="promo">Instant Savings $50 OFF - Valid through {self._promo_end.strftime('%m/%d/%Y')}</p>
              </body>
            </html>
            """
            return parse_costco_product_html(html, http_status=200)

        # Simulate a member-only or datacenter-blocked product page cleanly
        member_html = "<html><body><h1>Sign in to see price</h1><p>Member Only Item</p></body></html>"
        return parse_costco_product_html(member_html, http_status=200)

    def close(self) -> None:
        pass


def execute_local_dry_run(reference_date: date | None = None) -> RunSummary:
    """Run the full daily job offline with mock online + mock warehouse orders and print alerts."""
    today = reference_date or date(2026, 12, 6)
    promo_end = today + timedelta(days=3)

    settings = BotSettings(
        gcp_project_id="dry-run-local",
        gcp_region="us-west1",
        timezone="America/Los_Angeles",
        intake_mode="manual",
        alert_channel="console",
        min_refund_threshold=Decimal("5.00"),
        dry_run=True,
    )
    configure_logging("INFO")

    mock_orders = [
        # 1. Mock Costco.com ONLINE order (purchased 10 days ago, dropped $50 with promo ending in 3 days)
        Order(
            order_id="1098451203",
            item_number="1782491",
            item_name="LG 27-inch UltraGear QHD Gaming Monitor",
            channel=Channel.ONLINE,
            purchase_date=today - timedelta(days=10),
            price_paid=Decimal("269.99"),
            quantity=1,
            product_url="https://www.costco.com/lg-27-ultragear-monitor.product.1782491.html",
            shipping_status=ShippingStatus.DELIVERED,
            notes="Mock online order (membership #1118-2930-4122 should be redacted if logged)",
        ),
        # 2. Mock WAREHOUSE order (purchased 15 days ago -> triggers Day 15 warehouse reminder, NO web check)
        Order(
            order_id="WH-20261121-041",
            item_number="1640228",
            item_name="Dyson V15 Detect Cordless Stick Vacuum",
            channel=Channel.WAREHOUSE,
            purchase_date=today - timedelta(days=15),
            price_paid=Decimal("599.99"),
            quantity=1,
            warehouse_location="Costco Culver City Warehouse #479",
            shipping_status=ShippingStatus.PICKED_UP,
        ),
        # 3. Mock member-only ONLINE order (gracefully routed to weekly manual_check_needed summary)
        Order(
            order_id="1098459988",
            item_number="1830512",
            item_name="Apple MacBook Air 13-inch M4 16GB/512GB",
            channel=Channel.ONLINE,
            purchase_date=today - timedelta(days=12),
            price_paid=Decimal("1049.99"),
            quantity=1,
            product_url="https://www.costco.com/macbook-air-13-m4.product.1830512.html",
            shipping_status=ShippingStatus.DELIVERED,
        ),
        # 4. Mock INELIGIBLE bullion order (must be auto-flagged and skipped)
        Order(
            order_id="1098457777",
            item_number="1768080",
            item_name="1 oz Gold Bar PAMP Suisse Lady Fortuna Veriscan",
            channel=Channel.ONLINE,
            purchase_date=today - timedelta(days=5),
            price_paid=Decimal("2699.99"),
            quantity=1,
            product_url="https://www.costco.com/1-oz-gold-bar-pamp-suisse.product.1768080.html",
            shipping_status=ShippingStatus.DELIVERED,
        ),
    ]

    store = InMemoryStore(initial_orders=mock_orders)
    checker = _MockDryRunChecker(promo_end=promo_end)
    notifier = Notifier(settings=settings, secret_config=NotifySecretConfig())

    try:
        return run_daily_job(
            settings=settings,
            store=store,
            checker=checker,
            notifier=notifier,
            today=today,
        )
    finally:
        checker.close()
        notifier.close()
