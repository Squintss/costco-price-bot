"""Optional LOCAL-ONLY human-in-the-loop Playwright helper for `prepare-claim`.

Security & compliance guardrails:
- Strictly refuses to execute in Cloud Run / container environments.
- Never stores or uploads Costco passwords, 2FA codes, or browser profiles to GCP.
- Opens a visible local browser window so YOU handle sign-in, any human verification,
  and reviewing fields, then pauses cleanly before YOU manually click Submit.
"""

from __future__ import annotations

import os
import webbrowser
from pathlib import Path

from rich.console import Console
from rich.panel import Panel

from costco_bot.config import BotSettings
from costco_bot.models import Channel, Order

console = Console()


def _assert_local_only() -> None:
    if os.environ.get("K_SERVICE") or os.environ.get("CLOUD_RUN_JOB"):
        raise RuntimeError(
            "Security guardrail: prepare-claim is strictly local-only and cannot run inside Google Cloud."
        )


def _render_claim_reference_panel(order: Order, portal_url: str) -> str:
    current = f"${order.last_checked_price:.2f}" if order.last_checked_price is not None else "Check current page"
    promo = order.promo_end_date.isoformat() if order.promo_end_date else "N/A"
    return (
        f"Order Number:     {order.order_id}\n"
        f"Item Number:      {order.item_number}\n"
        f"Item Name:        {order.item_name}\n"
        f"Purchase Date:    {order.purchase_date.isoformat()}\n"
        f"Quantity:         {order.quantity}\n"
        f"Price Paid:       ${order.price_paid:.2f}\n"
        f"Current Price:    {current}\n"
        f"Shipping Status:  {order.shipping_status.value}\n"
        f"Promo End Date:   {promo}\n"
        f"Portal URL:       {portal_url}"
    )


def launch_local_prepare_claim(order: Order, settings: BotSettings, profile_dir: Path | None = None) -> None:
    """Open Costco's online price adjustment page locally, assist pre-fill, and pause before Submit."""
    _assert_local_only()

    if order.channel != Channel.ONLINE:
        console.print(
            "[bold yellow]Warehouse Purchase Notice:[/bold yellow] Costco's online form is only for Costco.com orders.\n"
            f"For warehouse item #{order.item_number}, visit the Returns desk at "
            f"{order.warehouse_location or 'the exact purchase warehouse'} with your membership card only."
        )
        return

    portal_url = settings.costco_price_adjustment_url
    console.print(
        Panel(
            _render_claim_reference_panel(order, portal_url),
            title="Copy-Paste Claim Fields (Human-in-the-Loop)",
            border_style="cyan",
        )
    )

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        console.print(
            "[yellow]Playwright is not installed locally.[/yellow]\n"
            "Install the optional local-only extra to enable browser pre-fill:\n"
            "  uv pip install -e \".[local-claim]\"\n"
            "  playwright install chromium\n\n"
            "Opening the Costco Price Adjustment portal in your default browser instead..."
        )
        webbrowser.open(portal_url)
        return

    user_data_dir = profile_dir or (Path.cwd() / "local_browser_profile")
    user_data_dir.mkdir(parents=True, exist_ok=True)

    console.print(
        f"[green]Launching visible local Chromium with persistent local profile:[/green] {user_data_dir}\n"
        "[bold]Sign in and complete any verification directly in the browser window.[/bold]\n"
        "This helper will NEVER auto-click Submit."
    )

    with sync_playwright() as p:
        context = p.chromium.launch_persistent_context(
            user_data_dir=str(user_data_dir),
            headless=False,
        )
        page = context.pages[0] if context.pages else context.new_page()
        page.goto(portal_url, wait_until="domcontentloaded")

        console.print(
            "\nNavigate to the online Price Adjustment form (sign in if prompted), then press "
            "[bold cyan]Enter[/bold cyan] here to attempt best-effort field pre-fill (or type 'skip')."
        )
        action = input("> ").strip().lower()
        if action != "skip":
            _best_effort_prefill(page, order)

        console.print(
            "\n[bold green]Paused before Submit.[/bold green] Review all fields carefully in the browser "
            "and click Submit yourself.\nPress [bold cyan]Enter[/bold cyan] here when you are done to close the browser."
        )
        input()
        context.close()


def _best_effort_prefill(page, order: Order) -> None:
    """Fill matching standard form inputs on the visible page without ever clicking Submit."""
    field_candidates = [
        ('input[name*="order" i], input[id*="order" i], input[placeholder*="order" i]', order.order_id, "Order Number"),
        ('input[name*="item" i], input[id*="item" i], input[placeholder*="item" i]', order.item_number, "Item Number"),
        ('input[name*="date" i], input[id*="date" i]', order.purchase_date.strftime("%m/%d/%Y"), "Purchase Date"),
        ('input[name*="price" i], input[id*="price" i]', f"{order.price_paid:.2f}", "Price Paid"),
    ]
    filled = 0
    for selector, value, label in field_candidates:
        try:
            locator = page.locator(selector).first
            if locator.count() > 0 and locator.is_visible() and locator.is_editable():
                locator.fill(value)
                console.print(f"  [green]Pre-filled {label}[/green]")
                filled += 1
        except Exception:
            continue

    if filled == 0:
        console.print(
            "[yellow]No standard editable form fields detected on the current screen. "
            "Use the copy-paste panel above to complete the form manually.[/yellow]"
        )
