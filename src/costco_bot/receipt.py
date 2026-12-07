"""Seamless Costco receipt scanner (text + photo OCR + Instant Savings math) & claim email draft generator."""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from email.message import EmailMessage
from pathlib import Path
from urllib.parse import quote

from costco_bot.core import (
    Channel,
    CheckStatus,
    Order,
    OrderStatus,
    ShippingStatus,
    calculate_potential_refund,
    coerce_money,
    detect_ineligibility,
    redact_text,
)

# Costco warehouse & online receipt regexes
_DATE_RE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})\b")
_WH_LOC_RE = re.compile(r"(?im)^[ \t]*([A-Z][A-Z0-9 .'#-]{2,32}#[ \t]*\d{2,5})[ \t]*$")
_ONLINE_ORDER_RE = re.compile(r"(?i)\border\s*(?:number|#|no\.?)\s*[:#]?\s*([0-9]{6,15})")
_COSTCO_URL_RE = re.compile(r"https://(?:www\.)?costco\.com/[A-Za-z0-9._~/%-]+\.product\.\d+\.html")

# Instant Savings / coupon discount line on Costco receipts:
# e.g. "0000342100 /1782491   50.00-" or "0000342100 / 1782491  -50.00" or "INSTANT SAVINGS -20.00"
_DISCOUNT_LINE_RE = re.compile(
    r"(?i)(?:/\s*(\d{5,9}))?.*?(?:-\s*\$?([0-9]{1,4}(?:,[0-9]{3})*\.[0-9]{2})|\$?([0-9]{1,4}(?:,[0-9]{3})*\.[0-9]{2})\s*-)\s*[A-Z]?\s*$"
)
# Standard Costco warehouse receipt item line:
# e.g. "E 1640228 DYSON V15 DETECT 599.99 Y" or "1782491 LG 27 MONITOR 269.99" or "Item #1782491 LG Monitor $269.99"
_ITEM_LINE_RE = re.compile(
    r"(?i)^\s*(?:[EA*]\s+)?(?:item\s*(?:#|no\.?|number)?\s*[:#]?\s*)?(\d{5,9})\s+(.+?)\s+\$?([0-9]{1,4}(?:,[0-9]{3})*\.[0-9]{2})\s*(?:[YNATFE*])?\s*$"
)
_SKIP_LINE_RE = re.compile(
    r"(?i)\b(subtotal|sub\s*total|tax|total|change|visa|mastercard|amex|debit|cash|approved|auth|member(?:ship)?|aid|tvr|tsi|inst\s+sav|total\s+number\s+of\s+items)\b"
)


@dataclass(slots=True)
class ReceiptScanResult:
    channel: Channel
    purchase_date: date
    order_id: str
    warehouse_location: str | None
    orders: list[Order]
    skipped_low_price: int = 0
    discounts_applied: int = 0


def _parse_date(raw: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(raw.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _parse_decimal(raw: str) -> Decimal | None:
    try:
        val = Decimal(raw.replace(",", "")).quantize(Decimal("0.01"))
        return val if val > 0 else None
    except InvalidOperation:
        return None


def parse_receipt_text(
    raw_text: str,
    *,
    fallback_date: date,
    channel_override: Channel | None = None,
    warehouse_override: str | None = None,
    min_item_price: Decimal = Decimal("15.00"),
) -> ReceiptScanResult:
    """Parse an entire Costco warehouse or Costco.com receipt into tracked Order objects.

    - Scrubs membership numbers before any processing.
    - Subtracts Costco Instant Savings discount lines (e.g. `50.00-` / `/1782491`) for exact net price paid.
    - Aggregates duplicate identical items on the same receipt into `quantity`.
    - Filters cheap grocery lines below `min_item_price` automatically.
    """
    scrubbed = redact_text(raw_text)
    lines = [ln.strip() for ln in scrubbed.splitlines() if ln.strip()]

    # Detect purchase date
    purchase_date = fallback_date
    for ln in lines:  # Costco prints the date at the bottom of warehouse receipts
        if m := _DATE_RE.search(ln):
            if parsed := _parse_date(m.group(1)):
                purchase_date = parsed
                break

    # Detect channel (warehouse vs online)
    online_match = _ONLINE_ORDER_RE.search(scrubbed)
    wh_match = _WH_LOC_RE.search(scrubbed)
    if channel_override is not None:
        channel = channel_override
    elif online_match and ("costco.com" in scrubbed.lower() or "shipping" in scrubbed.lower()):
        channel = Channel.ONLINE
    else:
        channel = Channel.WAREHOUSE

    wh_loc = warehouse_override or (wh_match.group(1).strip() if wh_match else None)
    base_order_id = (
        online_match.group(1)
        if (channel == Channel.ONLINE and online_match)
        else f"WH-{purchase_date.strftime('%Y%m%d')}"
    )
    urls = _COSTCO_URL_RE.findall(scrubbed)

    # First pass: collect raw items & apply Costco Instant Savings negative lines
    raw_items: list[dict] = []
    discounts_applied = 0
    is_instacart = bool(re.search(r"(?i)\binstacart\b|same[\s-]?day\s+delivery", scrubbed))

    for ln in lines:
        # Check negative discount / Instant Savings line BEFORE generic item regex
        if (dm := _DISCOUNT_LINE_RE.search(ln)) and ("-" in ln):
            amt_str = dm.group(2) or dm.group(3)
            disc = _parse_decimal(amt_str) if amt_str else None
            ref_item = dm.group(1)
            if disc and raw_items:
                target = None
                if ref_item:
                    for it in reversed(raw_items):
                        if it["item_number"] == ref_item:
                            target = it
                            break
                if target is None:
                    target = raw_items[-1]
                net = (target["price_paid"] - disc).quantize(Decimal("0.01"))
                if net > 0:
                    target["price_paid"] = net
                    discounts_applied += 1
            continue

        if _SKIP_LINE_RE.search(ln):
            continue

        im = _ITEM_LINE_RE.match(ln)
        if not im:
            continue
        item_num = im.group(1).strip()
        item_name = re.sub(r"\s+", " ", im.group(2)).strip(" -:$")[:120]
        price = _parse_decimal(im.group(3))
        if not item_name or price is None:
            continue
        raw_items.append({"item_number": item_num, "item_name": item_name, "price_paid": price})

    # Second pass: aggregate identical (item_number, net_price) entries and filter by min_item_price
    grouped: dict[tuple[str, Decimal], dict] = {}
    skipped_low_price = 0
    for item in raw_items:
        if item["price_paid"] < min_item_price:
            skipped_low_price += 1
            continue
        key = (item["item_number"], item["price_paid"])
        if key in grouped:
            grouped[key]["quantity"] += 1
        else:
            grouped[key] = {**item, "quantity": 1}

    orders: list[Order] = []
    for idx, item in enumerate(grouped.values()):
        order_id = base_order_id if channel == Channel.ONLINE else f"{base_order_id}-{item['item_number']}"
        order = Order(
            order_id=order_id,
            item_number=item["item_number"],
            item_name=item["item_name"],
            channel=channel,
            purchase_date=purchase_date,
            price_paid=coerce_money(item["price_paid"]),  # type: ignore[arg-type]
            quantity=item["quantity"],
            product_url=(urls[idx] if (channel == Channel.ONLINE and idx < len(urls)) else None),
            warehouse_location=wh_loc if channel == Channel.WAREHOUSE else None,
            shipping_status=ShippingStatus.PICKED_UP if channel == Channel.WAREHOUSE else ShippingStatus.DELIVERED,
            source="instacart" if is_instacart else "receipt_scan",
            check_status=CheckStatus.SKIPPED_WAREHOUSE if channel == Channel.WAREHOUSE else CheckStatus.PENDING,
        )
        if reason := detect_ineligibility(order):
            order.status = OrderStatus.INELIGIBLE
            order.ineligible_reason = reason
            order.check_status = CheckStatus.SKIPPED_INELIGIBLE
        orders.append(order)

    return ReceiptScanResult(
        channel=channel,
        purchase_date=purchase_date,
        order_id=base_order_id,
        warehouse_location=wh_loc,
        orders=orders,
        skipped_low_price=skipped_low_price,
        discounts_applied=discounts_applied,
    )


def ocr_receipt_image(image_path: Path) -> str:
    """Extract text from a Costco receipt photo/screenshot using zero-cost OCR backends.

    Order of preference:
    1. Gemini Vision API (if GEMINI_API_KEY env var is set - free Google AI Studio tier)
    2. Local `tesseract` CLI (if installed)
    3. Windows built-in WinRT OCR (`Windows.Media.Ocr`, Windows 10/11 native, zero install)
    """
    if not image_path.is_file():
        raise FileNotFoundError(f"Receipt file not found: {image_path}")

    if image_path.suffix.lower() in (".txt", ".md", ".eml"):
        return image_path.read_text(encoding="utf-8", errors="ignore")

    # 1. Gemini Vision API (optional free key, works on GitHub Actions & local PC)
    if api_key := os.environ.get("GEMINI_API_KEY", "").strip():
        import urllib.request

        mime = mimetypes.guess_type(str(image_path))[0] or "image/jpeg"
        b64 = base64.b64encode(image_path.read_bytes()).decode("ascii")
        payload = {
            "contents": [
                {
                    "parts": [
                        {
                            "text": (
                                "Transcribe every line of this Costco receipt verbatim as plain text. "
                                "Include warehouse name/#, purchase date, item numbers, item names, "
                                "prices, and any negative Instant Savings lines (e.g. 50.00-). "
                                "Do NOT include any Costco membership number; replace it with [REDACTED]."
                            )
                        },
                        {"inline_data": {"mime_type": mime, "data": b64}},
                    ]
                }
            ]
        }
        req = urllib.request.Request(
            "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        parts = data.get("candidates", [{}])[0].get("content", {}).get("parts", [])
        text = "\n".join(p.get("text", "") for p in parts if isinstance(p, dict)).strip()
        if text:
            return redact_text(text)

    # 2. Local tesseract CLI
    if tesseract := shutil.which("tesseract"):
        proc = subprocess.run([tesseract, str(image_path), "stdout", "--psm", "6"], capture_output=True, text=True, check=True)
        return redact_text(proc.stdout)

    # 3. Windows native WinRT OCR (zero third-party install on Windows 10/11)
    if os.name == "nt":
        ps_script = (
            "Add-Type -AssemblyName System.Runtime.WindowsRuntime; "
            "$null = [Windows.Storage.StorageFile,Windows.Storage,ContentType=WindowsRuntime]; "
            "$null = [Windows.Graphics.Imaging.BitmapDecoder,Windows.Graphics.Imaging,ContentType=WindowsRuntime]; "
            "$null = [Windows.Media.Ocr.OcrEngine,Windows.Media.Ocr,ContentType=WindowsRuntime]; "
            "$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]; "
            "function Await($op, $t) { $m = $asTask.MakeGenericMethod($t); $task = $m.Invoke($null, @($op)); $task.Wait(); return $task.Result }; "
            "$file = Await ([Windows.Storage.StorageFile]::GetFileFromPathAsync($env:RECEIPT_IMG_PATH)) ([Windows.Storage.StorageFile]); "
            "$stream = Await ($file.OpenAsync([Windows.Storage.FileAccessMode]::Read)) ([Windows.Storage.Streams.IRandomAccessStream]); "
            "$decoder = Await ([Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)) ([Windows.Graphics.Imaging.BitmapDecoder]); "
            "$bmp = Await ($decoder.GetSoftwareBitmapAsync()) ([Windows.Graphics.Imaging.SoftwareBitmap]); "
            "$engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages(); "
            "$res = Await ($engine.RecognizeAsync($bmp)) ([Windows.Media.Ocr.OcrResult]); "
            "($res.Lines | ForEach-Object { $_.Text }) -join \"`n\""
        )
        env = {**os.environ, "RECEIPT_IMG_PATH": str(image_path.resolve())}
        proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], capture_output=True, text=True, env=env, check=True)
        if proc.stdout.strip():
            return redact_text(proc.stdout)

    raise RuntimeError(
        "No OCR backend available for image files. Pass a .txt file (e.g., from iPhone Live Text), "
        "set GEMINI_API_KEY, or install tesseract."
    )


# ---------------------------------------------------------------------------
# Ready-to-Send Claim Email Draft Generator (Human-in-the-Loop, Never Auto-Sent)
# ---------------------------------------------------------------------------

def build_claim_email_draft(
    order: Order,
    current_price: Decimal,
    portal_url: str,
    promo_end_date: date | None = None,
    to_address: str = "",
) -> tuple[str, str]:
    """Generate a ready-to-review Subject and Body for a Costco.com 30-day Price Adjustment request."""
    refund = calculate_potential_refund(order.price_paid, current_price, order.quantity)
    subject = f"Costco.com 30-Day Price Adjustment Request - Order #{order.order_id} (Item #{order.item_number})"
    promo_line = (
        f"Sale Expiration Date: {promo_end_date.isoformat()} (requesting while sale is active)\n"
        if promo_end_date
        else ""
    )
    body = (
        "Hello Costco Customer Service,\n\n"
        "I am requesting a 30-day price adjustment for an item purchased on Costco.com that is currently "
        "advertised at a lower price.\n\n"
        f"Order Number:       {order.order_id}\n"
        f"Purchase Date:      {order.purchase_date.isoformat()}\n"
        f"Item Number:        {order.item_number}\n"
        f"Item Description:   {order.item_name}\n"
        f"Quantity:           {order.quantity}\n"
        f"Original Price Paid:${order.price_paid:.2f}\n"
        f"Current Sale Price: ${current_price:.2f}\n"
        f"Adjustment Amount:  ${refund:.2f}\n"
        f"Shipping Status:    {order.shipping_status.value}\n"
        f"{promo_line}"
        f"Product URL:        {order.product_url or 'N/A'}\n\n"
        "Please credit the price difference back to my original form of payment.\n\n"
        "Thank you!\n\n"
        f"---\n"
        f"Online Price Adjustment Form: {portal_url}\n"
        f"(Review all details carefully before submitting — never auto-submitted.)"
    )
    return redact_text(subject), redact_text(body)


def build_mailto_url(subject: str, body: str, to_address: str = "") -> str:
    """Create a one-tap mailto: URL that opens a pre-filled draft in iPhone Mail / Gmail / Outlook."""
    return f"mailto:{quote(to_address)}?subject={quote(subject)}&body={quote(body)}"


def write_eml_draft(output_path: Path, subject: str, body: str, to_address: str = "") -> Path:
    """Write a standard RFC 5322 .eml draft file (marked X-Unsent: 1 so Mail/Outlook opens it as an editable draft)."""
    msg = EmailMessage()
    msg["Subject"] = redact_text(subject)
    if to_address:
        msg["To"] = to_address
    msg["X-Unsent"] = "1"
    msg.set_content(redact_text(body))
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(msg.as_bytes())
    return output_path
