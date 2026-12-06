"""End-to-end tests for daily job execution, circuit breaker, and local dry-run harness."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from costco_bot.config import BotSettings, NotifySecretConfig
from costco_bot.dry_run_runner import execute_local_dry_run
from costco_bot.job import run_daily_job
from costco_bot.models import Channel, CheckStatus, Order, OrderStatus, PriceCheckResult
from costco_bot.notifier import Notifier
from costco_bot.storage import InMemoryStore


def test_dry_run_verifies_online_warehouse_member_only_and_bullion() -> None:
    summary = execute_local_dry_run(reference_date=date(2026, 12, 6))
    assert summary.active_evaluated == 4
    assert summary.online_checked == 2  # Online monitor + online MacBook (warehouse & bullion skipped)
    assert summary.online_drops_alerted == 1
    assert summary.warehouse_reminders_sent == 1
    assert summary.manual_checks_flagged == 1
    assert summary.manual_summary_sent is True
    assert summary.flagged_ineligible == 1
    assert summary.archived_expired == 0
    assert len(summary.alerts_rendered) == 3

    joined_alerts = "\n".join(summary.alerts_rendered)
    # Online copy-paste fields & promo urgency verified
    assert "1098451203" in joined_alerts
    assert "$50.00" in joined_alerts
    assert "URGENT - SALE EXPIRES: 2026-12-09" in joined_alerts
    assert "customerservice.costco.com" in joined_alerts
    # Warehouse reminder verified with strict channel rule
    assert "WH-20261121-041" in joined_alerts
    assert "Costco Culver City Warehouse #479" in joined_alerts
    assert "membership card only" in joined_alerts.lower()
    # Weekly manual check summary verified
    assert "1098459988" in joined_alerts
    # Membership number NEVER leaks into rendered alerts
    assert "1118-2930-4122" not in joined_alerts


def test_circuit_breaker_stops_after_consecutive_blocks_and_archives_expired() -> None:
    today = date(2026, 12, 6)
    settings = BotSettings(
        gcp_project_id="test",
        alert_channel="console",
        dry_run=True,
        circuit_breaker_consecutive_blocks=2,
    )

    orders = [
        Order(
            order_id="1001",
            item_number="1111111",
            item_name="Blocked Item 1",
            channel=Channel.ONLINE,
            purchase_date=today - timedelta(days=5),
            price_paid=Decimal("100.00"),
        ),
        Order(
            order_id="1002",
            item_number="2222222",
            item_name="Blocked Item 2",
            channel=Channel.ONLINE,
            purchase_date=today - timedelta(days=6),
            price_paid=Decimal("100.00"),
        ),
        Order(
            order_id="1003",
            item_number="3333333",
            item_name="Should Be Skipped By Circuit Breaker",
            channel=Channel.ONLINE,
            purchase_date=today - timedelta(days=7),
            price_paid=Decimal("100.00"),
        ),
        Order(
            order_id="1004",
            item_number="4444444",
            item_name="Expired 31 Days Ago",
            channel=Channel.ONLINE,
            purchase_date=today - timedelta(days=31),
            price_paid=Decimal("100.00"),
        ),
    ]

    class Always403Checker:
        def __init__(self) -> None:
            self.calls = 0

        def check_order(self, order: Order) -> PriceCheckResult:
            self.calls += 1
            return PriceCheckResult(
                status=CheckStatus.MANUAL_CHECK_NEEDED,
                http_status=403,
                reason="HTTP 403 blocked",
                is_rate_limited_or_blocked=True,
            )

        def close(self) -> None:
            pass

    store = InMemoryStore(initial_orders=orders)
    checker = Always403Checker()
    notifier = Notifier(settings, NotifySecretConfig())
    summary = run_daily_job(settings, store, checker, notifier, today=today)

    assert checker.calls == 2  # Stopped before 3rd item!
    assert summary.circuit_breaker_tripped is True
    assert summary.archived_expired == 1
    assert summary.manual_checks_flagged == 3
    expired = store.find_orders_by_order_id("1004")[0]
    assert expired.status == OrderStatus.ARCHIVED
