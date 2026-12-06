"""Ultra-fast stdlib Costco.com public page checker (zero bs4/lxml/httpx overhead)."""

from __future__ import annotations

import html as html_lib
import json
import logging
import random
import re
import time
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Callable, Protocol
from urllib.parse import quote_plus

from costco_bot.core import CheckStatus, Order, PriceCheckResult, coerce_money, validate_costco_url

logger = logging.getLogger(__name__)
DEFAULT_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"

_BLOCK_RE = re.compile(
    r"(?i)<title>\s*access\s+denied\s*</title>|you\s+don't\s+have\s+permission\s+to\s+access"
    r"|verify\s+you\s+are\s+(?:a\s+)?human|pardon\s+our\s+interruption"
    r"|enable\s+javascript\s+and\s+cookies\s+to\s+continue|cf-challenge|challenge-platform|hcaptcha|g-recaptcha"
)
_MEMBER_ONLY_RE = re.compile(r"(?i)sign\s+in\s+to\s+(?:see|view)\s+price|member\s+only\s+item|price\s+available\s+to\s+members\s+only")
_JSON_LD_RE = re.compile(r'(?is)<script[^>]+type=["\']application/ld\+json["\'][^>]*>(.*?)</script>')
_META_PRICE_RE = re.compile(
    r'(?is)<meta[^>]+(?:(?:property|name|itemprop)=["\'](?:product:price:amount|og:price:amount|price|twitter:data1)["\'][^>]+content=["\']([^"\']+)["\']'
    r'|content=["\']([^"\']+)["\'][^>]+(?:property|name|itemprop)=["\'](?:product:price:amount|og:price:amount|price|twitter:data1)["\'])'
)
_HTML_PRICE_RE = re.compile(
    r'(?is)(?:automation-id=["\']productPriceOutput["\']|data-testid=["\'](?:product-)?price["\']|id=["\']pull-right-price["\']|class=["\'][^"\']*(?:your-price|price-value)[^"\']*["\'])[^>]*>([^<]{0,80})'
)
_TAG_STRIP_RE = re.compile(r"(?is)<script.*?</script>|<style.*?</style>|<[^>]+>")
_PRICE_RE = re.compile(r"\$?\s*([0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})")
_PROMO_RE = (
    re.compile(r"(?i)(?:valid\s+(?:\d{1,2}/\d{1,2}/\d{2,4}\s+)?(?:through|thru|until|-|to)|(?:offer|savings?|promo|promotion|deal)\s+(?:ends|valid\s+through|expires?)|expires?\s+on|ends\s+on|through|thru)\s*:?\s*(\d{1,2}/\d{1,2}/\d{2,4})"),
    re.compile(r"(?i)(?:valid\s+(?:through|thru|until)|(?:offer|savings?|promo|deal)\s+(?:ends|expires?)|expires?|ends|through|thru)\s*:?\s*((?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},?\s+\d{4})"),
)


class PriceChecker(Protocol):
    def check_order(self, order: Order) -> PriceCheckResult: ...
    def close(self) -> None: ...


def resolve_product_url(order: Order) -> str:
    return order.product_url.strip() if order.product_url and order.product_url.strip() else f"https://www.costco.com/CatalogSearch?keyword={quote_plus(order.item_number)}"


def _parse_money(raw: object) -> Decimal | None:
    if raw is None or isinstance(raw, bool):
        return None
    try:
        if isinstance(raw, (int, float)):
            return coerce_money(raw)
        m = _PRICE_RE.search(str(raw))
        return coerce_money(m.group(1).replace(",", "")) if m else None
    except ValueError:
        return None


def _parse_date(raw: str) -> date | None:
    text = re.sub(r"(?i)\bsept\.?\b", "Sep", raw.strip().rstrip("."))
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d, %Y", "%b %d %Y", "%B %d, %Y", "%B %d %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    try:
        return date.fromisoformat(text[:10]) if len(text) >= 10 else None
    except ValueError:
        return None


def extract_promo_end_date(text: str) -> tuple[date | None, str | None]:
    for rx in _PROMO_RE:
        if (m := rx.search(text)) and (parsed := _parse_date(m.group(1))):
            return parsed, m.group(0).strip()
    return None, None


def _extract_json_ld(html_text: str) -> tuple[Decimal | None, date | None, str | None]:
    for block in _JSON_LD_RE.findall(html_text):
        try:
            payload = json.loads(block)
        except json.JSONDecodeError:
            continue
        nodes = [x for n in (payload if isinstance(payload, list) else [payload]) if isinstance(n, dict) for x in (n["@graph"] if isinstance(n.get("@graph"), list) else [n]) if isinstance(x, dict)]
        for node in nodes:
            if "product" not in str(node.get("@type", "")).lower() and "offers" not in node:
                continue
            offers = node.get("offers")
            for offer in (offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])):
                if isinstance(offer, dict) and (price := _parse_money(offer.get("price") or offer.get("lowPrice"))):
                    p_end = _parse_date(str(offer["priceValidUntil"])) if offer.get("priceValidUntil") else None
                    return price, p_end, (f"Price valid until {p_end.isoformat()}" if p_end else None)
    return None, None, None


def parse_costco_product_html(html_text: str, http_status: int = 200) -> PriceCheckResult:
    now = datetime.now(timezone.utc)
    if _BLOCK_RE.search(html_text):
        return PriceCheckResult(CheckStatus.MANUAL_CHECK_NEEDED, http_status=http_status, reason="Page returned access-denied or human-verification gate", is_rate_limited_or_blocked=True, checked_at=now)
    price, promo_end, promo_label = _extract_json_ld(html_text)
    if price is None and (m := _META_PRICE_RE.search(html_text)):
        price = _parse_money(m.group(1) or m.group(2))
    if price is None and (m := _HTML_PRICE_RE.search(html_text)):
        price = _parse_money(m.group(1))
    visible = html_lib.unescape(_TAG_STRIP_RE.sub(" ", html_text))
    t_end, t_label = extract_promo_end_date(visible)
    if t_end is not None:
        promo_end, promo_label = t_end, t_label
    if price is not None:
        return PriceCheckResult(CheckStatus.OK, price, promo_end, promo_label, http_status, checked_at=now)
    if _MEMBER_ONLY_RE.search(visible):
        return PriceCheckResult(CheckStatus.MEMBER_ONLY, http_status=http_status, reason="Member-only pricing ('Sign in to see price' on Costco.com)", checked_at=now)
    return PriceCheckResult(CheckStatus.MANUAL_CHECK_NEEDED, http_status=http_status, reason="Price not found on public product page", checked_at=now)


class CostcoPublicPriceChecker:
    """Polite sequential stdlib HTTP checker (5-10s randomized delay, lazy urllib import)."""

    def __init__(
        self,
        delay_min: float = 5.0,
        delay_max: float = 10.0,
        timeout: float = 20.0,
        user_agent: str = DEFAULT_USER_AGENT,
        fetch_fn: Callable[[str, dict[str, str], float], tuple[int, str, dict[str, str]]] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._dmin, self._dmax, self._timeout = delay_min, max(delay_min, delay_max), timeout
        self._headers = {"User-Agent": user_agent, "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9", "Cache-Control": "no-cache"}
        self._fetch, self._sleep, self._rng, self._count = fetch_fn or self._default_fetch, sleep_fn, rng or random.Random(), 0

    @staticmethod
    def _default_fetch(url: str, headers: dict[str, str], timeout: float) -> tuple[int, str, dict[str, str]]:
        import urllib.error
        import urllib.request

        validate_costco_url(url)

        class _SafeCostcoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, hdrs, newurl):  # type: ignore[override]
                validate_costco_url(newurl)
                return super().redirect_request(req, fp, code, msg, hdrs, newurl)

        opener = urllib.request.build_opener(_SafeCostcoRedirect())
        try:
            with opener.open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", errors="ignore"), {k.lower(): v for k, v in r.headers.items()}
        except urllib.error.HTTPError as e:
            return e.code, (e.read().decode("utf-8", errors="ignore") if e.fp else ""), {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}

    def check_order(self, order: Order) -> PriceCheckResult:
        if self._count > 0 and self._dmax > 0:
            self._sleep(self._rng.uniform(self._dmin, self._dmax))
        self._count += 1
        now = datetime.now(timezone.utc)
        logger.info("Checking public Costco.com page for order=%s item=%s", order.order_id, order.item_number)
        try:
            code, body, hdrs = self._fetch(resolve_product_url(order), self._headers, self._timeout)
        except TimeoutError:
            return PriceCheckResult(CheckStatus.MANUAL_CHECK_NEEDED, reason="Request timed out", is_rate_limited_or_blocked=True, checked_at=now)
        except Exception as exc:
            return PriceCheckResult(CheckStatus.MANUAL_CHECK_NEEDED, reason=f"Network error: {exc.__class__.__name__}", checked_at=now)

        retry = int(hdrs["retry-after"]) if hdrs.get("retry-after", "").isdigit() else None
        if code in (401, 403, 429):
            return PriceCheckResult(CheckStatus.MANUAL_CHECK_NEEDED, http_status=code, reason=f"HTTP {code} (blocked/rate-limited)", is_rate_limited_or_blocked=True, retry_after_seconds=retry, checked_at=now)
        if code >= 500 or code == 404:
            return PriceCheckResult(CheckStatus.MANUAL_CHECK_NEEDED, http_status=code, reason=f"HTTP {code} returned by Costco.com", is_rate_limited_or_blocked=code >= 500, checked_at=now)
        return parse_costco_product_html(body, http_status=code)

    def close(self) -> None:
        pass
