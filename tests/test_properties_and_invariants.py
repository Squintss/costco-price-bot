"""Hypothesis property-based tests proving all invariants and guarding every fixed counterexample."""

from __future__ import annotations

import logging
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from hypothesis import given, settings as h_settings, strategies as st

from costco_bot.checker import parse_costco_product_html
from costco_bot.core import (
    BotSettings,
    Channel,
    CheckStatus,
    NotifySecretConfig,
    Order,
    OrderStatus,
    PriceCheckResult,
    RedactingFormatter,
    build_doc_id,
    calculate_potential_refund,
    coerce_money,
    days_remaining,
    days_since_purchase,
    detect_ineligibility,
    due_milestone_day,
    is_expired,
    redact_text,
    should_alert_online_drop,
    should_check_online_order,
)
from costco_bot.job import run_daily_job
from costco_bot.notify import Notifier
from costco_bot.store import InMemoryStore, JsonFileStore

MONEY = st.decimals(min_value=Decimal("0.01"), max_value=Decimal("50000.00"), places=2)
DATES = st.dates(min_value=date(2020, 1, 1), max_value=date(2030, 12, 31))
ALNUM = st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-", min_size=1, max_size=14).filter(lambda s: s.strip("-") != "")


# I2: 30-day clock conservation & strict boundary
@given(purchase=DATES, offset=st.integers(min_value=-5, max_value=60), window=st.integers(min_value=1, max_value=90))
def test_prop_30_day_clock_conservation(purchase: date, offset: int, window: int) -> None:
    today = purchase + timedelta(days=offset)
    assert days_remaining(purchase, today, window) + days_since_purchase(purchase, today) == window
    assert is_expired(purchase, today, window) == (offset > window)


# I1 + Counterexample #7: Warehouse strict isolation enforced at model + policy + engine layers
@given(paid=MONEY, current=MONEY, url=st.text(min_size=1, max_size=60), offset=st.integers(min_value=0, max_value=35))
def test_prop_warehouse_strict_channel_isolation(paid: Decimal, current: Decimal, url: str, offset: int) -> None:
    purchase = date(2026, 11, 1)
    today = purchase + timedelta(days=offset)
    order = Order(
        order_id="WH-1", item_number="1234567", item_name="Warehouse Item",
        channel=Channel.WAREHOUSE, purchase_date=purchase, price_paid=paid, product_url=url,
    )
    assert order.product_url is None
    assert should_check_online_order(order, today) is False
    assert should_alert_online_drop(order, current, None, Decimal("5.00"), today) is False

    class ForbiddenChecker:
        def check_order(self, _o: Order) -> PriceCheckResult:
            raise AssertionError("Warehouse order must NEVER invoke web checker!")

        def close(self) -> None:
            pass

    cfg = BotSettings(dry_run=True, alert_channel="console")
    summary = run_daily_job(cfg, InMemoryStore([order]), ForbiddenChecker(), Notifier(cfg, NotifySecretConfig()), today=today)
    assert summary.online_checked == 0
    assert summary.online_drops_alerted == 0


# I2 + Counterexample #2: UTC vs America/Los_Angeles date boundary on final-day promo alert
@given(evening_hour_la=st.integers(min_value=17, max_value=23), drop=st.decimals(min_value=Decimal("5.00"), max_value=Decimal("500.00"), places=2))
def test_prop_timezone_aware_promo_expiry_alert(evening_hour_la: int, drop: Decimal) -> None:
    la_tz = ZoneInfo("America/Los_Angeles")
    # Local evening Dec 6 PST == UTC Dec 7 (next calendar day in UTC!)
    notified_utc = datetime(2026, 12, 6, evening_hour_la, 30, tzinfo=la_tz).astimezone(timezone.utc)
    assert notified_utc.date() == date(2026, 12, 7)

    paid = drop + Decimal("50.00")
    cur = Decimal("50.00")
    order = Order(
        order_id="1098451203", item_number="1782491", item_name="Monitor",
        channel=Channel.ONLINE, purchase_date=date(2026, 12, 1), price_paid=paid,
        last_notified_price=cur, last_notified_at=notified_utc,
    )
    # Next local morning (Dec 7 LA time), promo ends Dec 7 -> MUST still alert!
    assert should_alert_online_drop(order, cur, date(2026, 12, 7), Decimal("5.00"), date(2026, 12, 7), tz=la_tz) is True


# I3 + Counterexample #5: Exact Decimal refund arithmetic & strict positive guardrails
@given(paid=MONEY, current=MONEY, qty=st.integers(min_value=1, max_value=25), threshold=MONEY)
def test_prop_refund_exact_decimal_and_threshold(paid: Decimal, current: Decimal, qty: int, threshold: Decimal) -> None:
    refund = calculate_potential_refund(paid, current, qty)
    assert refund == ((paid - current) * qty).quantize(Decimal("0.01"))
    order = Order(
        order_id="1001", item_number="1234567", item_name="Item",
        channel=Channel.ONLINE, purchase_date=date(2026, 12, 1), price_paid=paid, quantity=qty,
    )
    alert = should_alert_online_drop(order, current, None, threshold, date(2026, 12, 5))
    assert alert == (current < paid and refund >= threshold)


@pytest.mark.parametrize("bad_val", [True, False, 0, -1, "-5.00", "0.00", "nan", "inf", "1e40"])
def test_coerce_money_rejects_invalid_values(bad_val: object) -> None:
    with pytest.raises(ValueError):
        coerce_money(bad_val)


# I4 + Counterexamples #4 & #5: Membership numbers, ntfy URLs, and exception tracebacks are ALWAYS redacted
@given(
    d12=st.from_regex(r"\d{12}", fullmatch=True),
    topic=st.from_regex(r"[a-z0-9-]{8,24}", fullmatch=True),
    item_num=st.from_regex(r"[2-9]\d{6}", fullmatch=True),
)
def test_prop_redaction_never_leaks_membership_ntfy_or_tracebacks(d12: str, topic: str, item_num: str) -> None:
    grouped = f"{d12[:4]}-{d12[4:8]}-{d12[8:]}"
    ntfy_url = f"https://ntfy.sh/{topic}"
    raw = f"Item {item_num} member {d12} card {grouped} url {ntfy_url}"
    redacted = redact_text(raw)
    assert d12 not in redacted
    assert grouped not in redacted
    assert topic not in redacted
    assert item_num in redacted

    # Traceback redaction proof (Counterexample #5)
    fmt = RedactingFormatter([])
    try:
        raise RuntimeError(f"Failed posting to {ntfy_url} for membership #{d12}")
    except RuntimeError:
        import sys
        rec = logging.LogRecord("test", logging.ERROR, "", 1, "boom", (), sys.exc_info())
        formatted = fmt.format(rec)
        assert d12 not in formatted
        assert topic not in formatted


# I5 + Counterexample #6: Monotonic milestone reminders (no stale Day 15 firing on Day 26!)
@given(run_days=st.lists(st.integers(min_value=0, max_value=40), min_size=1, max_size=25))
def test_prop_monotonic_milestones_never_fire_stale_or_duplicate(run_days: list[int]) -> None:
    purchase = date(2026, 11, 1)
    milestones = (15, 25)
    sent: list[int] = []
    fired_sequence: list[int] = []

    for offset in sorted(set(run_days)):
        today = purchase + timedelta(days=offset)
        due = due_milestone_day(purchase, today, sent, milestones, window_days=30)
        if due is not None:
            assert offset <= 30
            assert due <= offset
            if fired_sequence:
                assert due > fired_sequence[-1]  # Strictly increasing: NEVER stale!
            fired_sequence.append(due)
            sent.append(due)

    assert len(fired_sequence) == len(set(fired_sequence))
    assert len(fired_sequence) <= len(milestones)


# I6: Circuit breaker hard upper bound on requests
@given(n_orders=st.integers(min_value=1, max_value=12), breaker_limit=st.integers(min_value=1, max_value=5))
def test_prop_circuit_breaker_upper_bound(n_orders: int, breaker_limit: int) -> None:
    today = date(2026, 12, 6)
    orders = [
        Order(
            order_id=f"1000{i}", item_number=f"17000{i}", item_name=f"Widget {i}",
            channel=Channel.ONLINE, purchase_date=today - timedelta(days=3), price_paid=Decimal("99.99"),
        )
        for i in range(n_orders)
    ]

    class BlockedChecker:
        def __init__(self) -> None:
            self.calls = 0

        def check_order(self, _o: Order) -> PriceCheckResult:
            self.calls += 1
            return PriceCheckResult(status=CheckStatus.MANUAL_CHECK_NEEDED, http_status=403, is_rate_limited_or_blocked=True)

        def close(self) -> None:
            pass

    cfg = BotSettings(dry_run=True, alert_channel="console", circuit_breaker_consecutive_blocks=breaker_limit)
    checker = BlockedChecker()
    summary = run_daily_job(cfg, InMemoryStore(orders), checker, Notifier(cfg, NotifySecretConfig()), today=today)
    assert checker.calls == min(n_orders, breaker_limit)
    assert summary.online_drops_alerted == 0
    assert summary.manual_checks_flagged == n_orders
    assert summary.circuit_breaker_tripped == (n_orders >= breaker_limit)


# I6: Crash-proof HTML parser under arbitrary Unicode input
@h_settings(max_examples=100)
@given(html_input=st.text(max_size=400))
def test_prop_html_parser_never_crashes(html_input: str) -> None:
    res = parse_costco_product_html(html_input, http_status=200)
    if res.status == CheckStatus.OK:
        assert res.current_price is not None
        assert Decimal("0.01") <= res.current_price <= Decimal("1000000.00")


# I7 + Counterexample #8: Injective doc_id (no '_' delimiter collision) & lossless JsonFileStore roundtrip
@given(order_id=ALNUM, item_number=ALNUM, paid=MONEY, qty=st.integers(min_value=1, max_value=10))
def test_prop_doc_id_injective_and_json_store_roundtrip(
    tmp_path_factory: pytest.TempPathFactory, order_id: str, item_number: str, paid: Decimal, qty: int
) -> None:
    # Specifically prove Counterexample #8 ("A_B", "C") vs ("A", "B_C") can no longer collide
    assert build_doc_id(Channel.ONLINE, "A_B", "C") != build_doc_id(Channel.ONLINE, "A", "B_C")

    order = Order(
        order_id=order_id, item_number=item_number, item_name="Test Product",
        channel=Channel.ONLINE, purchase_date=date(2026, 12, 1), price_paid=paid, quantity=qty,
    )
    path: Path = tmp_path_factory.mktemp("store") / "orders.json"
    store = JsonFileStore(path)
    store.upsert_order(order)
    reloaded = JsonFileStore(path).get_order(order.doc_id)
    assert reloaded is not None
    assert reloaded.doc_id == order.doc_id
    assert reloaded.price_paid == paid
    assert reloaded.quantity == qty
    assert reloaded.purchase_date == order.purchase_date


# I8: lowest_seen_price is monotonically non-increasing & flat prices never spam duplicate alerts
@given(
    paid=st.decimals(min_value=Decimal("50.00"), max_value=Decimal("500.00"), places=2),
    prices=st.lists(st.decimals(min_value=Decimal("10.00"), max_value=Decimal("500.00"), places=2), min_size=2, max_size=8),
)
def test_prop_lowest_seen_price_monotonic_and_dedup(paid: Decimal, prices: list[Decimal]) -> None:
    purchase = date(2026, 12, 1)
    order = Order(
        order_id="1009", item_number="1654321", item_name="Headphones",
        channel=Channel.ONLINE, purchase_date=purchase, price_paid=paid,
    )
    store = InMemoryStore([order])
    cfg = BotSettings(dry_run=True, alert_channel="console", min_refund_threshold=Decimal("5.00"))
    notifier = Notifier(cfg, NotifySecretConfig())

    prev_low: Decimal | None = None
    for idx, price in enumerate(prices):
        class FixedChecker:
            def check_order(self, _o: Order, p: Decimal = price) -> PriceCheckResult:
                return PriceCheckResult(status=CheckStatus.OK, current_price=p, http_status=200)

            def close(self) -> None:
                pass

        run_daily_job(cfg, store, FixedChecker(), notifier, today=purchase + timedelta(days=idx + 1))
        cur_order = store.get_order(order.doc_id)
        assert cur_order is not None and cur_order.lowest_seen_price is not None
        if prev_low is not None:
            assert cur_order.lowest_seen_price <= prev_low
        prev_low = cur_order.lowest_seen_price

    assert prev_low == min(prices)
    # Count strict new lows below (paid - 5.00): alerts cannot exceed strict new qualifying lows
    strict_qualifying_lows = 0
    best_alerted: Decimal | None = None
    for p in prices:
        if paid - p >= Decimal("5.00") and (best_alerted is None or p < best_alerted):
            strict_qualifying_lows += 1
            best_alerted = p
    assert len(notifier.sent_messages) == strict_qualifying_lows
