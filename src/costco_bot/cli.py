"""Zero-dependency stdlib CLI for managing tracked Costco orders and local-only claim prep."""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime
from pathlib import Path

from costco_bot.checker import resolve_product_url
from costco_bot.core import (
    BotSettings, Channel, CheckStatus, Order, OrderStatus, PriceCheckResult, ShippingStatus,
    calculate_potential_refund, coerce_money, configure_logging, days_remaining, deadline_date,
    detect_ineligibility, load_settings, utc_now,
)
from costco_bot.job import ALLOWED_GMAIL_SCOPES, execute_local_dry_run, extract_promo_offers_from_text
from costco_bot.notify import format_online_price_drop_alert
from costco_bot.receipt import build_claim_email_draft, build_mailto_url, ocr_receipt_image, parse_receipt_text, write_eml_draft
from costco_bot.store import create_store


def _launch_local_prepare_claim(order: Order, settings: BotSettings) -> None:
    if os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN_JOB") or os.environ.get("GITHUB_ACTIONS"):
        raise RuntimeError("Security guardrail: prepare-claim is strictly local-only and cannot run in the cloud.")
    if order.channel != Channel.ONLINE:
        print(f"Warehouse item #{order.item_number}: visit Returns desk at {order.warehouse_location or 'purchase warehouse'} with membership card only.")
        return
    portal = settings.costco_price_adjustment_url
    cur = f"${order.last_checked_price:.2f}" if order.last_checked_price is not None else "Check product page"
    print(f"\nOrder: {order.order_id} | Item: {order.item_number} | Purchased: {order.purchase_date} | Paid: ${order.price_paid:.2f} | Cur: {cur}\nPortal: {portal}\n")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        import webbrowser

        print("Playwright not installed (`uv pip install -e .[local-claim]`). Opening browser...")
        webbrowser.open(portal)
        return
    profile = Path.cwd() / "local_browser_profile"
    profile.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(user_data_dir=str(profile), headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(portal, wait_until="domcontentloaded")
        if input("Sign in / open form, then press Enter to pre-fill (or 'skip'): ").strip().lower() != "skip":
            for sel, val in (('input[name*="order" i], input[id*="order" i]', order.order_id), ('input[name*="item" i], input[id*="item" i]', order.item_number), ('input[name*="date" i], input[id*="date" i]', order.purchase_date.strftime("%m/%d/%Y")), ('input[name*="price" i], input[id*="price" i]', f"{order.price_paid:.2f}")):
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible() and loc.is_editable():
                        loc.fill(val)
                except Exception:
                    pass
        input("Paused before Submit. Review & click Submit yourself, then press Enter to close...")
        ctx.close()


def _find_or_exit(store, order_id: str, item_number: str | None) -> list[Order]:
    matches = [m for m in store.find_orders_by_order_id(order_id) if not item_number or m.item_number == item_number.strip()]
    if not matches:
        print(f"No matching order found for '{order_id}'.", file=sys.stderr)
        sys.exit(1)
    return matches


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="costco-bot", description="Privacy-first Costco 30-Day Price Adjustment Bot CLI.")
    sub = p.add_subparsers(dest="cmd", required=True)
    add = sub.add_parser("add-order", help="Log an online or warehouse purchase.")
    add.add_argument("-c", "--channel", required=True, choices=["online", "warehouse"])
    add.add_argument("-o", "--order-id", required=True)
    add.add_argument("-i", "--item-number", required=True)
    add.add_argument("-n", "--item-name", required=True)
    add.add_argument("-d", "--purchase-date", required=True)
    add.add_argument("-p", "--price-paid", required=True)
    add.add_argument("-q", "--quantity", type=int, default=1)
    add.add_argument("--url", dest="product_url", default=None)
    add.add_argument("-w", "--warehouse-location", default=None)
    add.add_argument("--shipping-status", default="delivered", choices=[s.value for s in ShippingStatus])
    add.add_argument("--reseller", action="store_true")
    add.add_argument("--notes", default="")

    sub.add_parser("status", help="View tracked orders, days left, and lowest seen prices.").add_argument("-a", "--all", action="store_true", dest="show_all")
    for name, hlp in (("mark-claimed", "Stop tracking once submitted."), ("prepare-claim", "Local-only browser pre-fill helper.")):
        sp = sub.add_parser(name, help=hlp)
        sp.add_argument("order_id")
        sp.add_argument("-i", "--item-number", default=None)
    sub.add_parser("open-pending", help="Open manual_check_needed / member_only links in browser.")
    lp = sub.add_parser("log-price", help="Record manually observed price & compute refund.")
    lp.add_argument("order_id")
    lp.add_argument("current_price")
    lp.add_argument("-i", "--item-number", default=None)
    lp.add_argument("--promo-end", default=None)
    sub.add_parser("check-promo", help="Cross-reference Costco promo text by item number.").add_argument("promo_file", type=Path)
    sr = sub.add_parser("scan-receipt", help="Scan an entire Costco receipt photo (.jpg/.png) or text file and track all qualifying items.")
    sr.add_argument("receipt_file", type=Path, help="Receipt photo (.jpg/.png) or plain text file.")
    sr.add_argument("--channel", choices=["warehouse", "online"], default=None, help="Override auto-detected channel.")
    sr.add_argument("-w", "--warehouse-location", default=None, help="Override detected warehouse location.")
    sr.add_argument("--min-price", default="15.00", help="Skip low-cost grocery items below this price (default: 15.00).")

    dc = sub.add_parser("draft-claim", help="Generate a ready-to-send .eml claim email draft (human review before Send).")
    dc.add_argument("order_id")
    dc.add_argument("-i", "--item-number", default=None)
    dc.add_argument("--current-price", default=None, help="Override current sale price if checked manually.")
    dc.add_argument("--out", type=Path, default=None, help="Optional output path for .eml draft file.")

    sub.add_parser("sync", help="Pull & push local data/orders.json to private GitHub repo.").add_argument("-m", "--message", default="Update tracked Costco orders")
    ag = sub.add_parser("auth-burner-gmail", help="Option A: authorize read-only Gmail OAuth for a burner account.")
    ag.add_argument("--client-secrets", required=True, type=Path)
    ag.add_argument("--output", default=Path("secrets/burner_gmail_token.json"), type=Path)
    sub.add_parser("dry-run", help="Run offline dry-run with mock online & warehouse orders.")
    return p


def main(argv: list[str] | None = None) -> int:
    args, settings = build_parser().parse_args(argv), load_settings()
    configure_logging(settings.log_level)

    if args.cmd == "dry-run":
        s = execute_local_dry_run()
        print(f"Dry-run OK: evaluated={s.active_evaluated}, checked={s.online_checked}, drops={s.online_drops_alerted}, wh={s.warehouse_reminders_sent}, manual={s.manual_checks_flagged}, ineligible={s.flagged_ineligible}, archived={s.archived_expired}")
        return 0
    if args.cmd == "sync":
        if settings.storage_backend != "json":
            print("sync is only needed when storage_backend='json'.")
            return 0
        import subprocess

        subprocess.run(["git", "pull", "--rebase", "--autostash"], check=True)
        subprocess.run(["git", "add", settings.data_file], check=True)
        if subprocess.run(["git", "diff", "--cached", "--quiet", settings.data_file]).returncode == 0:
            print("Already up to date with GitHub.")
            return 0
        subprocess.run(["git", "commit", "-m", args.message], check=True)
        subprocess.run(["git", "push"], check=True)
        print(f"Synced {settings.data_file} to your private GitHub repo.")
        return 0
    if args.cmd == "auth-burner-gmail":
        print("SECURITY REMINDER: ONLY sign into your dedicated secondary BURNER Gmail (never primary Gmail).")
        from google_auth_oauthlib.flow import InstalledAppFlow

        creds = InstalledAppFlow.from_client_secrets_file(str(args.client_secrets), scopes=list(ALLOWED_GMAIL_SCOPES)).run_local_server(port=0)
        args.output.parent.mkdir(parents=True, exist_ok=True)
        payload = json.loads(creds.to_json())
        payload["scopes"] = list(ALLOWED_GMAIL_SCOPES)
        args.output.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        print(f"Saved read-only burner token to {args.output} (gitignored).")
        return 0

    store, today = create_store(settings), datetime.now(settings.tzinfo).date()
    if args.cmd == "add-order":
        ch = Channel(args.channel)
        order = Order(
            args.order_id, args.item_number, args.item_name, ch, date.fromisoformat(args.purchase_date),
            coerce_money(args.price_paid), args.quantity, args.product_url, args.warehouse_location,  # type: ignore[arg-type]
            ShippingStatus.PICKED_UP if ch == Channel.WAREHOUSE else ShippingStatus(args.shipping_status),
            is_reseller=args.reseller, notes=args.notes,
            check_status=CheckStatus.SKIPPED_WAREHOUSE if ch == Channel.WAREHOUSE else CheckStatus.PENDING,
        )
        if reason := detect_ineligibility(order):
            order.status, order.ineligible_reason, order.check_status = OrderStatus.INELIGIBLE, reason, CheckStatus.SKIPPED_INELIGIBLE
            print(f"Warning: {reason}. Stored as ineligible.")
        store.upsert_order(order)
        print(f"Saved {order.doc_id} (channel={ch.value}, paid=${order.price_paid:.2f}, days_left={days_remaining(order.purchase_date, today, settings.price_adjustment_window_days)}).")
    elif args.cmd == "status":
        orders = sorted(store.list_orders(None if args.show_all else OrderStatus.ACTIVE), key=lambda o: (o.purchase_date, o.order_id))
        if not orders:
            print("No tracked orders found.")
            return 0
        print(f"{'ORDER ID':<16} {'CH':<9} {'ITEM #':<9} {'PURCHASED':<10} {'LEFT':>5} {'PAID':>9} {'LOWEST':>9} {'STATUS':<18} ITEM\n" + "-" * 105)
        for o in orders:
            left = days_remaining(o.purchase_date, today, settings.price_adjustment_window_days)
            low = f"${o.lowest_seen_price:.2f}" if o.lowest_seen_price is not None else "-"
            print(f"{o.order_id:<16} {o.channel.value:<9} {o.item_number:<9} {o.purchase_date.isoformat():<10} {(f'{left}d' if left >= 0 else 'EXP'):>5} ${o.price_paid:>8.2f} {low:>9} {(o.check_status.value if o.status == OrderStatus.ACTIVE else o.status.value):<18} {o.item_name[:30]}")
    elif args.cmd == "mark-claimed":
        for o in _find_or_exit(store, args.order_id, args.item_number):
            o.status = OrderStatus.CLAIMED
            store.upsert_order(o)
            print(f"Marked claimed: {o.doc_id}")
    elif args.cmd == "prepare-claim":
        for o in _find_or_exit(store, args.order_id, args.item_number):
            _launch_local_prepare_claim(o, settings)
    elif args.cmd == "open-pending":
        import webbrowser

        pending = [o for o in store.list_orders(OrderStatus.ACTIVE) if o.channel == Channel.ONLINE and o.check_status in (CheckStatus.MANUAL_CHECK_NEEDED, CheckStatus.MEMBER_ONLY)]
        for o in pending:
            url = resolve_product_url(o)
            print(f"Opening {o.item_name}: {url}")
            webbrowser.open(url)
        if not pending:
            print("No pending manual-check online items.")
    elif args.cmd == "log-price":
        obs, p_end = coerce_money(args.current_price), (date.fromisoformat(args.promo_end) if args.promo_end else None)
        for o in _find_or_exit(store, args.order_id, args.item_number):
            if o.channel != Channel.ONLINE:
                print(f"Skipping {o.doc_id}: warehouse items do not use online price logging.")
                continue
            res = PriceCheckResult(CheckStatus.OK, obs, p_end, reason="Manually verified", checked_at=utc_now())
            store.record_price_history(o.doc_id, res)
            o.last_checked_price, o.last_checked_at, o.promo_end_date = obs, res.checked_at, p_end
            if o.lowest_seen_price is None or obs < o.lowest_seen_price:  # type: ignore[operator]
                o.lowest_seen_price = obs
            store.upsert_order(o)
            refund = calculate_potential_refund(o.price_paid, obs, o.quantity)  # type: ignore[arg-type]
            print(f"Recorded ${obs:.2f} for {o.doc_id} (potential refund: ${refund:.2f}).")
            if refund >= settings.min_refund_threshold:
                title, body = format_online_price_drop_alert(o, obs, refund, days_remaining(o.purchase_date, today, settings.price_adjustment_window_days), deadline_date(o.purchase_date, settings.price_adjustment_window_days), settings.costco_price_adjustment_url, resolve_product_url(o), p_end)  # type: ignore[arg-type]
                print(f"\n{title}\n{body}")
    elif args.cmd == "check-promo":
        offers = extract_promo_offers_from_text(args.promo_file.read_text(encoding="utf-8"))
        matched = [o for o in store.list_orders(OrderStatus.ACTIVE) if o.item_number in offers]
        for o in matched:
            print(f"MATCH: {o.item_name} (Item #{o.item_number}, {o.channel.value}, Order {o.order_id}) -> ${offers[o.item_number]:.2f} off")
        if not matched:
            print(f"Scanned {len(offers)} promo offer(s); no active tracked items matched.")
    elif args.cmd == "scan-receipt":
        raw_text = ocr_receipt_image(args.receipt_file)
        min_p = coerce_money(args.min_price) if float(args.min_price) > 0 else coerce_money("0.01")
        scan = parse_receipt_text(
            raw_text,
            fallback_date=today,
            channel_override=Channel(args.channel) if args.channel else None,
            warehouse_override=args.warehouse_location,
            min_item_price=min_p,  # type: ignore[arg-type]
        )
        for o in scan.orders:
            store.upsert_order(o)
        print(
            f"Scanned {scan.channel.value} receipt ({scan.purchase_date.isoformat()}, "
            f"warehouse={scan.warehouse_location or 'N/A'}): added {len(scan.orders)} item(s), "
            f"applied {scan.discounts_applied} Instant Savings discount(s), skipped {scan.skipped_low_price} item(s) under ${args.min_price}."
        )
        for o in scan.orders:
            print(f"  + {o.doc_id}: {o.item_name} (${o.price_paid:.2f} x{o.quantity}) [{o.status.value}]")
    elif args.cmd == "draft-claim":
        for o in _find_or_exit(store, args.order_id, args.item_number):
            if o.channel != Channel.WAREHOUSE:
                cur = coerce_money(args.current_price) if args.current_price else o.last_checked_price
                if cur is None:
                    print(f"No current price recorded for {o.doc_id}. Pass --current-price <amount>.", file=sys.stderr)
                    return 1
                subj, body = build_claim_email_draft(o, cur, settings.costco_price_adjustment_url, o.promo_end_date)
                out_path = args.out or Path(f"drafts/claim_{o.order_id}_{o.item_number}.eml")
                write_eml_draft(out_path, subj, body)
                print(f"Saved editable email draft: {out_path}\n\nSubject: {subj}\n\n{body}\n\nMailto link:\n{build_mailto_url(subj, body)}")
            else:
                print(f"Warehouse item #{o.item_number}: Costco requires in-warehouse price adjustments at the Returns desk of {o.warehouse_location or 'your purchase warehouse'} (membership card only, no email).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
