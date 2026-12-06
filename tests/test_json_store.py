"""Tests for JsonFileStore (GitHub Actions backend) and env-var secret loading."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

from costco_bot.config import BotSettings, load_notify_secret
from costco_bot.models import Channel, CheckStatus, Order, OrderStatus, PriceCheckResult
from costco_bot.redaction import configure_logging
from costco_bot.storage import JsonFileStore


def test_json_file_store_roundtrip_persistence(tmp_path: Path) -> None:
    data_file = tmp_path / "data" / "orders.json"
    store = JsonFileStore(data_file)

    order = Order(
        order_id="1098451203",
        item_number="1782491",
        item_name="LG 27-inch UltraGear Monitor",
        channel=Channel.ONLINE,
        purchase_date=date(2026, 11, 26),
        price_paid=Decimal("269.99"),
        product_url="https://www.costco.com/lg.product.1782491.html",
    )
    store.upsert_order(order)
    store.record_price_history(
        order.doc_id,
        PriceCheckResult(status=CheckStatus.OK, current_price=Decimal("219.99"), http_status=200),
    )
    store.set_state("weekly_digest", {"last_sent_date": "2026-12-06"})

    # Reload from disk into a brand-new JsonFileStore instance
    reloaded = JsonFileStore(data_file)
    found = reloaded.find_orders_by_order_id("1098451203")
    assert len(found) == 1
    assert found[0].price_paid == Decimal("269.99")
    assert found[0].status == OrderStatus.ACTIVE
    assert reloaded.get_state("weekly_digest") == {"last_sent_date": "2026-12-06"}


def test_load_notify_secret_from_github_env_var(monkeypatch) -> None:
    configure_logging("INFO")
    monkeypatch.setenv("COSTCO_BOT_NOTIFY_CONFIG", '{"ntfy_url":"https://ntfy.sh/secret-topic-999"}')
    settings = BotSettings(storage_backend="json", alert_channel="ntfy", dry_run=False)
    cfg = load_notify_secret(settings)
    assert cfg.ntfy_url == "https://ntfy.sh/secret-topic-999"
