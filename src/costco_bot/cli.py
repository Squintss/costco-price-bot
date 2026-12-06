"""Local management CLI for Costco 30-Day Price Adjustment Bot (`costco-bot`)."""

from __future__ import annotations

import json
import subprocess
import webbrowser
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from costco_bot.checker import resolve_product_url
from costco_bot.config import load_settings
from costco_bot.intake_gmail import ALLOWED_GMAIL_SCOPES, extract_promo_offers_from_text
from costco_bot.local_claim import launch_local_prepare_claim
from costco_bot.models import (
    Channel,
    CheckStatus,
    OnlinePriceDropAlert,
    Order,
    OrderStatus,
    PriceCheckResult,
    ShippingStatus,
    utc_now,
)
from costco_bot.notifier import format_online_price_drop_alert
from costco_bot.policy import (
    calculate_potential_refund,
    days_remaining,
    deadline_date,
    detect_ineligibility,
)
from costco_bot.redaction import configure_logging
from costco_bot.storage import create_store

app = typer.Typer(
    name="costco-bot",
    help="Privacy-first Costco 30-Day Price Adjustment Bot CLI (GitHub private JSON store or Firestore).",
    no_args_is_help=True,
)
console = Console()


def _parse_iso_date(raw: str) -> date:
    try:
        return date.fromisoformat(raw.strip())
    except ValueError as exc:
        raise typer.BadParameter(f"Invalid date '{raw}'. Use YYYY-MM-DD (e.g., 2026-12-01).") from exc


@app.command("add-order")
def add_order(
    channel: Channel = typer.Option(..., "--channel", "-c", help="Purchase channel: 'online' or 'warehouse'."),
    order_id: str = typer.Option(..., "--order-id", "-o", help="Costco.com order number or warehouse receipt ID."),
    item_number: str = typer.Option(..., "--item-number", "-i", help="Costco item number (e.g., 1654321)."),
    item_name: str = typer.Option(..., "--item-name", "-n", help="Product name."),
    purchase_date: str = typer.Option(..., "--purchase-date", "-d", help="Purchase date (YYYY-MM-DD, NOT delivery date)."),
    price_paid: str = typer.Option(..., "--price-paid", "-p", help="Unit price paid (e.g., 249.99)."),
    quantity: int = typer.Option(1, "--quantity", "-q", min=1, help="Quantity purchased."),
    product_url: Optional[str] = typer.Option(None, "--url", help="Public Costco.com product URL (online orders only)."),
    warehouse_location: Optional[str] = typer.Option(
        None, "--warehouse-location", "-w", help="Exact Costco warehouse location (warehouse purchases)."
    ),
    shipping_status: ShippingStatus = typer.Option(
        ShippingStatus.DELIVERED, "--shipping-status", help="Shipping status for online orders."
    ),
    is_reseller: bool = typer.Option(False, "--reseller", help="Mark as reseller purchase (ineligible)."),
    notes: str = typer.Option("", "--notes", help="Optional notes (never include membership numbers)."),
) -> None:
    """Log an online or warehouse Costco purchase directly to Cloud Firestore (Option B Zero-Email Mode)."""
    settings = load_settings()
    configure_logging(settings.log_level)

    p_date = _parse_iso_date(purchase_date)
    paid = Decimal(price_paid).quantize(Decimal("0.01"))

    if channel == Channel.WAREHOUSE and product_url:
        console.print(
            "[yellow]Note:[/yellow] Ignoring --url for warehouse order (strict channel separation: "
            "warehouse purchases are never compared against Costco.com)."
        )
        product_url = None

    order = Order(
        order_id=order_id.strip(),
        item_number=item_number.strip(),
        item_name=item_name.strip(),
        channel=channel,
        purchase_date=p_date,
        price_paid=paid,
        quantity=quantity,
        product_url=product_url.strip() if product_url else None,
        warehouse_location=warehouse_location.strip() if warehouse_location else None,
        shipping_status=ShippingStatus.PICKED_UP if channel == Channel.WAREHOUSE else shipping_status,
        is_reseller=is_reseller,
        notes=notes,
        check_status=CheckStatus.SKIPPED_WAREHOUSE if channel == Channel.WAREHOUSE else CheckStatus.PENDING,
    )

    reason = detect_ineligibility(order)
    if reason:
        order.status = OrderStatus.INELIGIBLE
        order.ineligible_reason = reason
        order.check_status = CheckStatus.SKIPPED_INELIGIBLE
        console.print(f"[bold yellow]Warning:[/bold yellow] {reason}. Storing as ineligible (will be skipped).")

    store = create_store(settings)
    store.upsert_order(order)

    today = datetime.now(settings.tzinfo).date()
    left = days_remaining(order.purchase_date, today, settings.price_adjustment_window_days)
    deadline = deadline_date(order.purchase_date, settings.price_adjustment_window_days)
    console.print(
        f"[green]Saved order[/green] [bold]{order.doc_id}[/bold] "
        f"(channel={order.channel.value}, paid=${order.price_paid:.2f}, qty={order.quantity}, "
        f"days_left={left}, deadline={deadline.isoformat()})."
    )


@app.command("status")
def status(
    show_all: bool = typer.Option(False, "--all", "-a", help="Include archived, claimed, and ineligible orders."),
) -> None:
    """View tracked items from Firestore with days left and lowest seen prices."""
    settings = load_settings()
    configure_logging(settings.log_level)

    store = create_store(settings)
    orders = store.list_orders(status=None if show_all else OrderStatus.ACTIVE)
    orders.sort(key=lambda o: (o.purchase_date, o.order_id))

    if not orders:
        console.print("[yellow]No tracked orders found.[/yellow]")
        return

    today = datetime.now(settings.tzinfo).date()
    table = Table(title=f"Costco 30-Day Price Adjustment Tracker ({today.isoformat()} {settings.timezone})")
    table.add_column("Order ID", style="cyan")
    table.add_column("Channel")
    table.add_column("Item #")
    table.add_column("Item Name", max_width=32)
    table.add_column("Purchased")
    table.add_column("Days Left", justify="right")
    table.add_column("Paid", justify="right")
    table.add_column("Lowest Seen", justify="right")
    table.add_column("Pot. Refund", justify="right")
    table.add_column("Status")

    for order in orders:
        left = days_remaining(order.purchase_date, today, settings.price_adjustment_window_days)
        lowest_str = f"${order.lowest_seen_price:.2f}" if order.lowest_seen_price is not None else "-"
        refund_str = "-"
        if order.channel == Channel.ONLINE and order.lowest_seen_price is not None:
            refund = calculate_potential_refund(order.price_paid, order.lowest_seen_price, order.quantity)
            if refund > 0:
                refund_str = f"[bold green]${refund:.2f}[/bold green]"
            else:
                refund_str = "$0.00"

        state_label = order.status.value
        if order.status == OrderStatus.ACTIVE:
            state_label = order.check_status.value
            if order.promo_end_date:
                state_label += f" (sale ends {order.promo_end_date.isoformat()})"

        table.add_row(
            order.order_id,
            order.channel.value,
            order.item_number,
            order.item_name,
            order.purchase_date.isoformat(),
            f"{left}d" if left >= 0 else "EXPIRED",
            f"${order.price_paid:.2f}",
            lowest_str,
            refund_str,
            state_label,
        )

    console.print(table)


@app.command("mark-claimed")
def mark_claimed(
    order_id: str = typer.Argument(..., help="Order ID (or full doc_id) to mark as claimed."),
    item_number: Optional[str] = typer.Option(None, "--item-number", "-i", help="Optional item number if order has multiple items."),
) -> None:
    """Mark an order as claimed in Firestore so the bot stops tracking it."""
    settings = load_settings()
    configure_logging(settings.log_level)

    store = create_store(settings)
    matches = store.find_orders_by_order_id(order_id)
    if item_number:
        matches = [m for m in matches if m.item_number == item_number.strip()]

    if not matches:
        console.print(f"[red]No matching order found for '{order_id}'.[/red]")
        raise typer.Exit(code=1)

    for order in matches:
        order.status = OrderStatus.CLAIMED
        store.upsert_order(order)
        console.print(f"[green]Marked claimed:[/green] {order.doc_id} ({order.item_name})")


@app.command("prepare-claim")
def prepare_claim(
    order_id: str = typer.Argument(..., help="Order ID (or doc_id) to pre-fill locally."),
    item_number: Optional[str] = typer.Option(None, "--item-number", "-i", help="Optional item number if order has multiple items."),
) -> None:
    """Local-only browser helper that pre-fills Costco's online form and pauses before Submit."""
    settings = load_settings()
    configure_logging(settings.log_level)

    store = create_store(settings)
    matches = store.find_orders_by_order_id(order_id)
    if item_number:
        matches = [m for m in matches if m.item_number == item_number.strip()]

    if not matches:
        console.print(f"[red]No matching order found for '{order_id}'.[/red]")
        raise typer.Exit(code=1)

    for order in matches:
        launch_local_prepare_claim(order, settings)


@app.command("open-pending")
def open_pending() -> None:
    """Open product URLs of manual_check_needed / member_only online items in your desktop browser."""
    settings = load_settings()
    configure_logging(settings.log_level)

    store = create_store(settings)
    orders = [
        o
        for o in store.list_orders(status=OrderStatus.ACTIVE)
        if o.channel == Channel.ONLINE
        and o.check_status in (CheckStatus.MANUAL_CHECK_NEEDED, CheckStatus.MEMBER_ONLY)
    ]

    if not orders:
        console.print("[green]No pending manual-check online items.[/green]")
        return

    for order in orders:
        url = resolve_product_url(order)
        console.print(f"Opening [cyan]{order.item_name}[/cyan] (Order {order.order_id}): {url}")
        webbrowser.open(url)

    console.print(
        "\nAfter checking prices in your browser, log any lower price with:\n"
        "  [bold]costco-bot log-price <order_id> <current_price>[/bold]"
    )


@app.command("log-price")
def log_price(
    order_id: str = typer.Argument(..., help="Online Order ID (or doc_id)."),
    current_price: str = typer.Argument(..., help="Current Costco.com price you observed (e.g., 199.99)."),
    item_number: Optional[str] = typer.Option(None, "--item-number", "-i", help="Optional item number."),
    promo_end: Optional[str] = typer.Option(None, "--promo-end", help="Optional promo end date (YYYY-MM-DD)."),
) -> None:
    """Manually record a Costco.com price you checked in your own browser and compute any refund."""
    settings = load_settings()
    configure_logging(settings.log_level)

    observed = Decimal(current_price).quantize(Decimal("0.01"))
    promo_end_date = _parse_iso_date(promo_end) if promo_end else None

    store = create_store(settings)
    matches = store.find_orders_by_order_id(order_id)
    if item_number:
        matches = [m for m in matches if m.item_number == item_number.strip()]

    if not matches:
        console.print(f"[red]No matching order found for '{order_id}'.[/red]")
        raise typer.Exit(code=1)

    today = datetime.now(settings.tzinfo).date()
    for order in matches:
        if order.channel != Channel.ONLINE:
            console.print(f"[yellow]Skipping {order.doc_id}: warehouse items do not use online price logging.[/yellow]")
            continue

        result = PriceCheckResult(
            status=CheckStatus.OK,
            current_price=observed,
            promo_end_date=promo_end_date,
            reason="Manually verified in user's browser",
            checked_at=utc_now(),
        )
        store.record_price_history(order.doc_id, result)
        order.last_checked_price = observed
        order.last_checked_at = result.checked_at
        order.promo_end_date = promo_end_date
        if order.lowest_seen_price is None or observed < order.lowest_seen_price:
            order.lowest_seen_price = observed
        store.upsert_order(order)

        refund = calculate_potential_refund(order.price_paid, observed, order.quantity)
        console.print(
            f"[green]Recorded ${observed:.2f}[/green] for {order.doc_id}. "
            f"Potential refund: [bold]${refund:.2f}[/bold]."
        )
        if refund >= settings.min_refund_threshold:
            alert = OnlinePriceDropAlert(
                order_id=order.order_id,
                item_number=order.item_number,
                item_name=order.item_name,
                purchase_date=order.purchase_date,
                price_paid=order.price_paid,
                current_price=observed,
                quantity=order.quantity,
                potential_refund=refund,
                shipping_status=order.shipping_status,
                days_left=days_remaining(order.purchase_date, today, settings.price_adjustment_window_days),
                deadline_date=deadline_date(order.purchase_date, settings.price_adjustment_window_days),
                promo_end_date=promo_end_date,
                product_url=resolve_product_url(order),
                price_adjustment_portal_url=settings.costco_price_adjustment_url,
            )
            title, body = format_online_price_drop_alert(alert)
            console.print(f"\n[bold cyan]{title}[/bold cyan]\n{body}")


@app.command("check-promo")
def check_promo(
    promo_file: Path = typer.Argument(..., exists=True, readable=True, help="Text file with Costco Instant Savings / promo copy."),
) -> None:
    """Cross-reference local Costco promo text against active orders by item number (zero web requests)."""
    settings = load_settings()
    configure_logging(settings.log_level)

    offers = extract_promo_offers_from_text(promo_file.read_text(encoding="utf-8"))
    if not offers:
        console.print("[yellow]No 'Item #... $XX off' promo offers detected in file.[/yellow]")
        return

    store = create_store(settings)
    active = store.list_orders(status=OrderStatus.ACTIVE)
    matched = 0
    for order in active:
        discount = offers.get(order.item_number)
        if discount is not None:
            matched += 1
            console.print(
                f"[bold green]MATCH:[/bold green] {order.item_name} (Item #{order.item_number}, "
                f"Channel={order.channel.value}, Order={order.order_id}) -> [bold]${discount:.2f} off[/bold]"
            )
    if matched == 0:
        console.print(f"Scanned {len(offers)} promo offer(s); no active tracked items matched.")


@app.command("auth-burner-gmail")
def auth_burner_gmail(
    client_secrets_file: Path = typer.Option(..., "--client-secrets", exists=True, help="OAuth desktop client JSON for your ISOLATED burner Gmail."),
    output_file: Path = typer.Option(Path("secrets/burner_gmail_token.json"), "--output", help="Local gitignored output path for token JSON."),
) -> None:
    """Option A helper: authorize read-only Gmail OAuth strictly for a dedicated secondary burner account."""
    console.print(
        "[bold red]SECURITY REMINDER:[/bold red] ONLY sign in with your dedicated secondary BURNER Gmail account "
        "(never your primary Gmail). Requested scope is strictly `gmail.readonly`."
    )
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError:
        console.print("Install Option A dependencies first: `uv pip install -e \".[gmail]\"`")
        raise typer.Exit(code=1)

    flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets_file), scopes=list(ALLOWED_GMAIL_SCOPES))
    creds = flow.run_local_server(port=0)

    output_file.parent.mkdir(parents=True, exist_ok=True)
    payload = json.loads(creds.to_json())
    payload["scopes"] = list(ALLOWED_GMAIL_SCOPES)
    output_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    console.print(
        f"[green]Saved read-only burner token to {output_file}[/green] (gitignored).\n"
        "Upload it to Google Cloud Secret Manager with:\n"
        f"  gcloud secrets versions add costco-gmail-token --data-file={output_file}"
    )


@app.command("sync")
def sync(
    message: str = typer.Option("Update tracked Costco orders", "--message", "-m", help="Git commit message."),
) -> None:
    """Pull latest updates and push local data/orders.json to your private GitHub repo."""
    settings = load_settings()
    if settings.storage_backend != "json":
        console.print("[yellow]sync is only needed when storage_backend='json' (GitHub Actions mode).[/yellow]")
        return

    data_file = settings.data_file
    subprocess.run(["git", "pull", "--rebase", "--autostash"], check=True)
    subprocess.run(["git", "add", data_file], check=True)
    diff = subprocess.run(["git", "diff", "--cached", "--quiet", data_file])
    if diff.returncode == 0:
        console.print("[green]Already up to date with GitHub.[/green]")
        return
    subprocess.run(["git", "commit", "-m", message], check=True)
    subprocess.run(["git", "push"], check=True)
    console.print(f"[green]Synced {data_file} to your private GitHub repo.[/green]")


@app.command("dry-run")
def dry_run() -> None:
    """Run an offline end-to-end dry-run with mock online & warehouse orders and print all alerts."""
    from costco_bot.dry_run_runner import execute_local_dry_run

    summary = execute_local_dry_run()
    console.print(
        f"[bold green]Dry-run completed cleanly with zero errors:[/bold green] "
        f"evaluated={summary.active_evaluated}, online_checked={summary.online_checked}, "
        f"online_drops={summary.online_drops_alerted}, warehouse_reminders={summary.warehouse_reminders_sent}, "
        f"manual_flagged={summary.manual_checks_flagged}, ineligible={summary.flagged_ineligible}, "
        f"archived={summary.archived_expired}."
    )


if __name__ == "__main__":
    app()
