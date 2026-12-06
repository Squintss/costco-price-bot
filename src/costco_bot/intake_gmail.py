"""Option A (Optional): Read-only Gmail API intake for an ISOLATED burner Gmail account.

Security guardrails:
- Strictly enforces `gmail.readonly` scope only (rejects broader OAuth scopes).
- Intended ONLY for a dedicated secondary Gmail account receiving auto-forwarded Costco emails.
- Never used in Option B (Zero-Email Manual Mode, the default).
- Also supports matching official Costco Instant Savings promo emails by item number (zero web scraping).
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from costco_bot.config import BotSettings, fetch_secret_payload
from costco_bot.models import Channel, Order, ShippingStatus

logger = logging.getLogger(__name__)

ALLOWED_GMAIL_SCOPES = frozenset({"https://www.googleapis.com/auth/gmail.readonly"})

_ORDER_NUM_RE = re.compile(r"(?i)order\s*(?:number|#|no\.?)\s*[:#]?\s*([0-9]{6,15})")
_PURCHASE_DATE_RE = re.compile(
    r"(?i)(?:order|purchase)\s*date\s*[:#]?\s*(\d{1,2}/\d{1,2}/\d{2,4}|\d{4}-\d{2}-\d{2})"
)
_ITEM_LINE_RE = re.compile(
    r"(?im)item\s*(?:#|number|no\.?)?\s*[:#]?\s*(\d{5,9})\b.*?\$([0-9]{1,4}(?:,[0-9]{3})*\.[0-9]{2})"
)
_PRODUCT_URL_RE = re.compile(r"https://www\.costco\.com/[A-Za-z0-9._~/%-]+\.product\.\d+\.html")
_PROMO_ITEM_OFF_RE = re.compile(
    r"(?im)item\s*(?:#|number)?\s*[:#]?\s*(\d{5,9})\b.*?\$([0-9]{1,4}(?:\.[0-9]{2})?)\s*off"
)


def _parse_date(raw: str) -> date | None:
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(raw.strip(), fmt).date()
        except ValueError:
            continue
    return None


def parse_costco_order_email(subject: str, body: str, fallback_date: date) -> list[Order]:
    """Extract online Order objects from a forwarded Costco.com confirmation email body."""
    combined = f"{subject}\n{body}"
    order_match = _ORDER_NUM_RE.search(combined)
    if not order_match:
        return []

    order_id = order_match.group(1)
    date_match = _PURCHASE_DATE_RE.search(combined)
    purchase_date = _parse_date(date_match.group(1)) if date_match else None
    purchase_date = purchase_date or fallback_date

    urls = _PRODUCT_URL_RE.findall(body)
    is_instacart = bool(re.search(r"(?i)\binstacart\b|same[\s-]?day\s+delivery", combined))
    shipping_status = ShippingStatus.PROCESSING
    if re.search(r"(?i)\bdelivered\b", combined):
        shipping_status = ShippingStatus.DELIVERED
    elif re.search(r"(?i)\bshipped\b", combined):
        shipping_status = ShippingStatus.SHIPPED

    orders: list[Order] = []
    for idx, match in enumerate(_ITEM_LINE_RE.finditer(body)):
        item_number = match.group(1)
        try:
            price_paid = Decimal(match.group(2).replace(",", "")).quantize(Decimal("0.01"))
        except InvalidOperation:
            continue

        # Grab a short item description from the same line or preceding line if available
        line_start = body.rfind("\n", 0, match.start()) + 1
        line_end = body.find("\n", match.end())
        line_text = body[line_start : (line_end if line_end != -1 else len(body))].strip()
        item_name = re.sub(r"\s+", " ", line_text)[:120] or f"Costco Item {item_number}"

        orders.append(
            Order(
                order_id=order_id,
                item_number=item_number,
                item_name=item_name,
                channel=Channel.ONLINE,
                purchase_date=purchase_date,
                price_paid=price_paid,
                quantity=1,
                product_url=urls[idx] if idx < len(urls) else None,
                shipping_status=shipping_status,
                source="instacart" if is_instacart else "gmail_burner",
            )
        )
    return orders


def extract_promo_offers_from_text(text: str) -> dict[str, Decimal]:
    """Extract {item_number: dollar_discount} pairs from official Costco promo email text (zero scraping)."""
    offers: dict[str, Decimal] = {}
    for match in _PROMO_ITEM_OFF_RE.finditer(text):
        item_num = match.group(1)
        try:
            discount = Decimal(match.group(2)).quantize(Decimal("0.01"))
            if discount > 0:
                offers[item_num] = discount
        except InvalidOperation:
            continue
    return offers


def _decode_gmail_body(payload: dict[str, Any]) -> str:
    parts = payload.get("parts") or []
    chunks: list[str] = []
    if not parts and payload.get("body", {}).get("data"):
        raw = base64.urlsafe_b64decode(payload["body"]["data"]).decode("utf-8", errors="ignore")
        chunks.append(raw)
    for part in parts:
        mime = part.get("mimeType", "")
        if mime in ("text/plain", "text/html") and part.get("body", {}).get("data"):
            raw = base64.urlsafe_b64decode(part["body"]["data"]).decode("utf-8", errors="ignore")
            chunks.append(raw)
        elif part.get("parts"):
            chunks.append(_decode_gmail_body(part))
    return "\n".join(chunks)


def ingest_from_burner_gmail(settings: BotSettings, today: date) -> tuple[list[Order], dict[str, Decimal]]:
    """Fetch recent forwarded Costco order & promo emails from the isolated burner Gmail account."""
    if settings.intake_mode != "gmail":
        return [], {}

    try:
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
    except ImportError as exc:
        raise RuntimeError(
            "Option A Gmail intake requires the optional [gmail] extra: install with `pip install .[gmail]`."
        ) from exc

    env_token = os.environ.get("COSTCO_BOT_GMAIL_TOKEN", "").strip()
    if env_token:
        raw_token = env_token
    else:
        raw_token = fetch_secret_payload(settings.gcp_project_id, settings.gmail_secret_name)
    token_data = json.loads(raw_token)
    scopes = set(token_data.get("scopes") or [])
    if not scopes or not scopes.issubset(ALLOWED_GMAIL_SCOPES):
        raise ValueError(
            f"Refusing to use Gmail OAuth token with scopes {sorted(scopes)}; "
            f"ONLY {sorted(ALLOWED_GMAIL_SCOPES)} is permitted on the isolated burner account."
        )

    creds = Credentials.from_authorized_user_info(token_data, scopes=list(ALLOWED_GMAIL_SCOPES))
    service = build("gmail", "v1", credentials=creds, cache_discovery=False)

    query = "newer_than:35d (costco OR \"Costco.com\" OR \"Instant Savings\")"
    response = service.users().messages().list(userId="me", q=query, maxResults=25).execute()
    messages = response.get("messages") or []

    parsed_orders: list[Order] = []
    promo_offers: dict[str, Decimal] = {}

    for msg_meta in messages:
        msg = service.users().messages().get(userId="me", id=msg_meta["id"], format="full").execute()
        headers = {
            h["name"].lower(): h["value"]
            for h in msg.get("payload", {}).get("headers", [])
            if "name" in h and "value" in h
        }
        subject = headers.get("subject", "")
        body = _decode_gmail_body(msg.get("payload", {}))

        parsed_orders.extend(parse_costco_order_email(subject, body, fallback_date=today))
        promo_offers.update(extract_promo_offers_from_text(f"{subject}\n{body}"))

    logger.info(
        "Burner Gmail intake scanned %d message(s): found %d order item(s) and %d promo offer(s).",
        len(messages),
        len(parsed_orders),
        len(promo_offers),
    )
    return parsed_orders, promo_offers
