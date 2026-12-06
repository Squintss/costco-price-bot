"""Polite, resilient public Costco.com product price checker.

Strictly adheres to privacy & compliance guardrails:
- Public product pages only (zero credentials, cookies, or login automation).
- Max 1 request at a time with randomized 5-10s delays between requests.
- Graceful detection of HTTP 403/429, verification interstitials, or member-only pricing
  gates -> records `manual_check_needed` / `member_only` with zero evasion attempts.
"""

from __future__ import annotations

import json
import logging
import random
import re
import time
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable, Protocol
from urllib.parse import quote_plus

import httpx
from bs4 import BeautifulSoup

from costco_bot.models import CheckStatus, Order, PriceCheckResult

logger = logging.getLogger(__name__)

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_BLOCK_INDICATORS = [
    re.compile(r"(?i)<title>\s*access\s+denied\s*</title>"),
    re.compile(r"(?i)you\s+don't\s+have\s+permission\s+to\s+access"),
    re.compile(r"(?i)verify\s+you\s+are\s+(?:a\s+)?human"),
    re.compile(r"(?i)pardon\s+our\s+interruption"),
    re.compile(r"(?i)enable\s+javascript\s+and\s+cookies\s+to\s+continue"),
    re.compile(r"(?i)cf-challenge|challenge-platform|hcaptcha|g-recaptcha"),
]

_MEMBER_ONLY_INDICATORS = [
    re.compile(r"(?i)sign\s+in\s+to\s+(?:see|view)\s+price"),
    re.compile(r"(?i)member\s+only\s+item"),
    re.compile(r"(?i)price\s+available\s+to\s+members\s+only"),
]

_PRICE_VALUE_RE = re.compile(r"\$?\s*([0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})")

# Matches Instant Savings / promo expiration dates such as:
# "Valid through 12/24/2026", "Valid 12/01/26 through 12/24/26", "Ends 12/24/2026", "Through Dec 24, 2026"
_PROMO_NUMERIC_DATE_PATTERNS = [
    re.compile(
        r"(?i)(?:valid\s+(?:\d{1,2}/\d{1,2}/\d{2,4}\s+)?(?:through|thru|until|-|to)|"
        r"(?:offer|savings?|promo|promotion|deal)\s+(?:ends|valid\s+through|expires?)|"
        r"expires?\s+on|ends\s+on|through|thru)\s*:?\s*(\d{1,2}/\d{1,2}/\d{2,4})"
    ),
]
_PROMO_MONTH_NAME_PATTERN = re.compile(
    r"(?i)(?:valid\s+(?:through|thru|until)|(?:offer|savings?|promo|deal)\s+(?:ends|expires?)|"
    r"expires?|ends|through|thru)\s*:?\s*"
    r"((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4})"
)


class PriceChecker(Protocol):
    """Interface for checking public Costco.com product prices."""

    def check_order(self, order: Order) -> PriceCheckResult: ...

    def close(self) -> None: ...


def resolve_product_url(order: Order) -> str:
    """Return the direct product URL if stored, else Costco's public item search URL."""
    if order.product_url and order.product_url.strip():
        return order.product_url.strip()
    return f"https://www.costco.com/CatalogSearch?keyword={quote_plus(order.item_number.strip())}"


def _parse_money(raw: str | int | float | None) -> Decimal | None:
    if raw is None:
        return None
    if isinstance(raw, (int, float)):
        try:
            val = Decimal(str(raw)).quantize(Decimal("0.01"))
            return val if val > 0 else None
        except InvalidOperation:
            return None
    match = _PRICE_VALUE_RE.search(str(raw))
    if not match:
        return None
    try:
        val = Decimal(match.group(1).replace(",", "")).quantize(Decimal("0.01"))
        return val if val > 0 else None
    except InvalidOperation:
        return None


def _parse_date_string(raw: str) -> date | None:
    text = raw.strip().rstrip(".")
    # Normalize "Sept" -> "Sep"
    text = re.sub(r"(?i)\bsept\.?\b", "Sep", text)
    formats = (
        "%Y-%m-%d",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%b %d, %Y",
        "%b %d %Y",
        "%B %d, %Y",
        "%B %d %Y",
    )
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    # ISO datetime prefix fallback (e.g. "2026-12-24T23:59:59Z")
    if len(text) >= 10:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            pass
    return None


def _extract_from_json_ld(soup: BeautifulSoup) -> tuple[Decimal | None, date | None, str | None]:
    """Parse standard schema.org/Product JSON-LD metadata if present."""
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text()
        if not raw or not raw.strip():
            continue
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            continue

        nodes = payload if isinstance(payload, list) else [payload]
        expanded: list[dict] = []
        for node in nodes:
            if isinstance(node, dict):
                if isinstance(node.get("@graph"), list):
                    expanded.extend([item for item in node["@graph"] if isinstance(item, dict)])
                else:
                    expanded.append(node)

        for node in expanded:
            node_type = str(node.get("@type", "")).lower()
            if "product" not in node_type and "offers" not in node:
                continue
            offers = node.get("offers")
            offer_list = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
            for offer in offer_list:
                if not isinstance(offer, dict):
                    continue
                price = _parse_money(offer.get("price") or offer.get("lowPrice"))
                if price is not None:
                    valid_until_raw = offer.get("priceValidUntil")
                    promo_end = _parse_date_string(str(valid_until_raw)) if valid_until_raw else None
                    promo_label = f"Price valid until {promo_end.isoformat()}" if promo_end else None
                    return price, promo_end, promo_label
    return None, None, None


def _extract_from_meta_tags(soup: BeautifulSoup) -> Decimal | None:
    meta_selectors = [
        ("meta", {"property": "product:price:amount"}),
        ("meta", {"property": "og:price:amount"}),
        ("meta", {"itemprop": "price"}),
        ("meta", {"name": "twitter:data1"}),
    ]
    for tag, attrs in meta_selectors:
        el = soup.find(tag, attrs=attrs)
        if el and el.get("content"):
            price = _parse_money(el["content"])
            if price is not None:
                return price
    return None


def _extract_from_html_selectors(soup: BeautifulSoup) -> Decimal | None:
    selectors = [
        '[automation-id="productPriceOutput"]',
        '[data-testid="product-price"]',
        '[data-testid="price"]',
        ".your-price .value",
        "#pull-right-price .value",
        "#pull-right-price",
        ".price-value",
    ]
    for selector in selectors:
        el = soup.select_one(selector)
        if el:
            price = _parse_money(el.get_text(" ", strip=True))
            if price is not None:
                return price
    return None


def extract_promo_end_date(text: str) -> tuple[date | None, str | None]:
    """Detect visible promo/instant-savings expiration dates from page text."""
    for pattern in _PROMO_NUMERIC_DATE_PATTERNS:
        match = pattern.search(text)
        if match:
            parsed = _parse_date_string(match.group(1))
            if parsed:
                return parsed, match.group(0).strip()

    month_match = _PROMO_MONTH_NAME_PATTERN.search(text)
    if month_match:
        parsed = _parse_date_string(month_match.group(1))
        if parsed:
            return parsed, month_match.group(0).strip()

    return None, None


def parse_costco_product_html(html: str, http_status: int = 200) -> PriceCheckResult:
    """Parse a public Costco.com product HTML page cleanly and safely."""
    now = datetime.now(timezone.utc)

    for block_re in _BLOCK_INDICATORS:
        if block_re.search(html):
            return PriceCheckResult(
                status=CheckStatus.MANUAL_CHECK_NEEDED,
                http_status=http_status,
                reason="Page returned access-denied or human-verification gate",
                is_rate_limited_or_blocked=True,
                checked_at=now,
            )

    soup = BeautifulSoup(html, "lxml")

    price, promo_end, promo_label = _extract_from_json_ld(soup)
    if price is None:
        price = _extract_from_meta_tags(soup)
    if price is None:
        price = _extract_from_html_selectors(soup)

    visible_text = soup.get_text(" ", strip=True)

    # Check explicit promo expiration text even if price came from JSON-LD/meta
    text_promo_end, text_promo_label = extract_promo_end_date(visible_text)
    if text_promo_end is not None:
        promo_end = text_promo_end
        promo_label = text_promo_label

    if price is not None:
        return PriceCheckResult(
            status=CheckStatus.OK,
            current_price=price,
            promo_end_date=promo_end,
            promo_label=promo_label,
            http_status=http_status,
            checked_at=now,
        )

    for member_re in _MEMBER_ONLY_INDICATORS:
        if member_re.search(visible_text):
            return PriceCheckResult(
                status=CheckStatus.MEMBER_ONLY,
                http_status=http_status,
                reason="Member-only pricing ('Sign in to see price' on Costco.com)",
                is_rate_limited_or_blocked=False,
                checked_at=now,
            )

    return PriceCheckResult(
        status=CheckStatus.MANUAL_CHECK_NEEDED,
        http_status=http_status,
        reason="Price not found on public product page (may require sign-in or dynamic render)",
        is_rate_limited_or_blocked=False,
        checked_at=now,
    )


class CostcoPublicPriceChecker:
    """Sequential, politely rate-limited Costco.com public page checker."""

    def __init__(
        self,
        delay_min: float = 5.0,
        delay_max: float = 10.0,
        timeout: float = 20.0,
        user_agent: str = DEFAULT_USER_AGENT,
        client: httpx.Client | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._delay_min = delay_min
        self._delay_max = max(delay_min, delay_max)
        self._sleep = sleep_fn
        self._rng = rng or random.Random()
        self._requests_made = 0
        self._owns_client = client is None
        self._client = client or httpx.Client(
            http2=True,
            follow_redirects=True,
            timeout=httpx.Timeout(timeout),
            headers={
                "User-Agent": user_agent,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Cache-Control": "no-cache",
            },
        )

    def _polite_wait(self) -> None:
        if self._requests_made > 0 and self._delay_max > 0:
            delay = self._rng.uniform(self._delay_min, self._delay_max)
            logger.info("Polite rate limit: sleeping %.2fs before next product check.", delay)
            self._sleep(delay)

    def check_order(self, order: Order) -> PriceCheckResult:
        url = resolve_product_url(order)
        self._polite_wait()
        self._requests_made += 1
        now = datetime.now(timezone.utc)

        logger.info("Checking public Costco.com page for order=%s item=%s", order.order_id, order.item_number)
        try:
            response = self._client.get(url)
        except httpx.TimeoutException:
            return PriceCheckResult(
                status=CheckStatus.MANUAL_CHECK_NEEDED,
                reason="Request timed out while loading public product page",
                is_rate_limited_or_blocked=True,
                checked_at=now,
            )
        except httpx.HTTPError as exc:
            return PriceCheckResult(
                status=CheckStatus.MANUAL_CHECK_NEEDED,
                reason=f"Network error: {exc.__class__.__name__}",
                is_rate_limited_or_blocked=False,
                checked_at=now,
            )

        status_code = response.status_code
        retry_after: int | None = None
        if "Retry-After" in response.headers:
            try:
                retry_after = int(response.headers["Retry-After"])
            except ValueError:
                retry_after = None

        if status_code in (401, 403, 429):
            return PriceCheckResult(
                status=CheckStatus.MANUAL_CHECK_NEEDED,
                http_status=status_code,
                reason=f"HTTP {status_code} (blocked or rate-limited on datacenter IP)",
                is_rate_limited_or_blocked=True,
                retry_after_seconds=retry_after,
                checked_at=now,
            )

        if status_code >= 500 or status_code == 404:
            return PriceCheckResult(
                status=CheckStatus.MANUAL_CHECK_NEEDED,
                http_status=status_code,
                reason=f"HTTP {status_code} returned by Costco.com",
                is_rate_limited_or_blocked=status_code >= 500,
                checked_at=now,
            )

        return parse_costco_product_html(response.text, http_status=status_code)

    def close(self) -> None:
        if self._owns_client:
            self._client.close()
