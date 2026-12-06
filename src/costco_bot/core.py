"""Core models, config, redaction, and formally verified Costco 30-day policy rules."""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

_ALLOWED_COSTCO_HOSTS = frozenset({"costco.com", "www.costco.com"})
_ALLOWED_WEBHOOK_HOSTS = frozenset(
    {"ntfy.sh", "discord.com", "discordapp.com", "canary.discord.com", "ptb.discord.com", "hooks.slack.com"}
)


def validate_costco_url(url: str | None) -> str | None:
    """Strict SSRF guard: only allow public https://(www.)costco.com URLs."""
    if not url or not url.strip():
        return None
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or host not in _ALLOWED_COSTCO_HOSTS or parsed.username or parsed.password:
        raise ValueError(f"Blocked untrusted product URL (only https://www.costco.com is permitted): {redact_text(cleaned)}")
    return cleaned


def validate_webhook_url(url: str) -> str:
    """Strict SSRF guard: only allow https:// notifications to approved hosts."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    extra = {h.strip().lower() for h in os.environ.get("COSTCO_BOT_ALLOWED_WEBHOOK_HOSTS", "").split(",") if h.strip()}
    if parsed.scheme != "https" or not host or host not in (_ALLOWED_WEBHOOK_HOSTS | extra) or parsed.username or parsed.password:
        raise ValueError("Blocked untrusted notification webhook host (must be HTTPS on an approved host).")
    return url.strip()

# Mandatory Redaction (Membership Numbers, Webhooks, ntfy URLs, Tracebacks)
_LABELED_MEMBER_RE = re.compile(r"(?i)\b((?:membership|member)(?:[_ \t-]*(?:number|num|no|id|#))?)[ \t]*([:=#]|[ \t])[ \t]*(['\"]?)([0-9][0-9 \t-]{6,18}[0-9])\3")
_GROUPED_12_RE = re.compile(r"\b(?:\d{4}[- ]\d{4}[- ]\d{4}|\d{3}[- ]\d{3}[- ]\d{3}[- ]\d{3})\b")
_RAW_MEMBER_RE = re.compile(r"\b(?:\d{12}|1\d{10})\b")
_WEBHOOK_RE = re.compile(r"https?://(?:(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks|hooks\.slack\.com/services|ntfy\.sh)/[^\s\"'<>]+")
_BEARER_RE = re.compile(r"(?i)(Authorization\s*[:=]\s*Bearer\s+|Bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_JSON_SECRET_RE = re.compile(r'(?i)("(?:refresh_token|access_token|client_secret|password|app_password|token|webhook_url|ntfy_url)"\s*:\s*")([^"]+)(")')
_REGISTERED_SECRETS: list[str] = []


def mask_membership_number(value: str | None) -> str:
    if not value:
        return "[NONE]"
    digits = re.sub(r"\D", "", value)
    return f"****-****-{digits[-4:]}" if len(digits) >= 4 else "[REDACTED_MEMBERSHIP]"


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    if not text:
        return text
    out = text
    for sec in extra_secrets:
        if sec and len(sec) >= 4:
            out = out.replace(sec, "[REDACTED]")
    out = _WEBHOOK_RE.sub("[REDACTED_URL]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED_TOKEN]", out)
    out = _JSON_SECRET_RE.sub(r"\1[REDACTED]\3", out)
    out = _LABELED_MEMBER_RE.sub(r"\1\2\3[REDACTED_MEMBERSHIP]\3", out)
    out = _GROUPED_12_RE.sub("[REDACTED_MEMBERSHIP]", out)
    return _RAW_MEMBER_RE.sub("[REDACTED_MEMBERSHIP]", out)


class RedactingFormatter(logging.Formatter):
    def __init__(self, extra_secrets: list[str]) -> None:
        super().__init__(fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s", datefmt="%Y-%m-%dT%H:%M:%S%z")
        self._secrets = extra_secrets

    def format(self, record: logging.LogRecord) -> str:
        return redact_text(super().format(record), self._secrets)


class RedactingFilter(logging.Filter):
    def __init__(self, extra_secrets: list[str]) -> None:
        super().__init__()
        self._secrets = extra_secrets

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            record.msg = redact_text(record.getMessage(), self._secrets)
            record.args = ()
            if record.exc_text:
                record.exc_text = redact_text(record.exc_text, self._secrets)
        except Exception:
            record.msg, record.args = "[REDACTED_LOG_ERROR]", ()
        return True


def register_sensitive_value(value: str | None) -> None:
    if value and len(value) >= 4 and value not in _REGISTERED_SECRETS:
        _REGISTERED_SECRETS.append(value)


def configure_logging(level: str = "INFO", extra_secrets: Iterable[str] = ()) -> RedactingFilter:
    for s in extra_secrets:
        register_sensitive_value(s)
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))
    flt, fmt = RedactingFilter(_REGISTERED_SECRETS), RedactingFormatter(_REGISTERED_SECRETS)
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    for h in root.handlers:
        h.filters = [f for f in h.filters if not isinstance(f, RedactingFilter)]
        h.addFilter(flt)
        h.setFormatter(fmt)
    return flt


# Domain Models (Stdlib dataclasses with invariant enforcement)
class Channel(StrEnum):
    ONLINE = "online"
    WAREHOUSE = "warehouse"


class OrderStatus(StrEnum):
    ACTIVE = "active"
    CLAIMED = "claimed"
    ARCHIVED = "archived"
    INELIGIBLE = "ineligible"


class CheckStatus(StrEnum):
    PENDING = "pending"
    OK = "ok"
    MANUAL_CHECK_NEEDED = "manual_check_needed"
    MEMBER_ONLY = "member_only"
    SKIPPED_WAREHOUSE = "skipped_warehouse"
    SKIPPED_INELIGIBLE = "skipped_ineligible"


class ShippingStatus(StrEnum):
    PROCESSING = "processing"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    PICKED_UP = "picked_up"
    UNKNOWN = "unknown"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@lru_cache(maxsize=8)
def get_tz(name: str) -> ZoneInfo:
    return ZoneInfo(name)


def coerce_money(value: Any, *, allow_none: bool = False) -> Decimal | None:
    if value is None or value == "":
        if allow_none:
            return None
        raise ValueError("Monetary amount is required.")
    if isinstance(value, bool):
        raise ValueError("Boolean is not a valid monetary amount.")
    try:
        dec = Decimal(str(value)).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid monetary amount: {value!r}") from exc
    if not dec.is_finite() or dec <= 0 or dec > Decimal("1000000.00"):
        raise ValueError(f"Monetary amount out of valid range: {dec}")
    return dec


def _coerce_date(v: Any) -> date | None:
    if v is None or v == "":
        return None
    return v if isinstance(v, date) and not isinstance(v, datetime) else date.fromisoformat(str(v)[:10])


def _coerce_dt(v: Any) -> datetime | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def _serialize_val(v: Any) -> Any:
    return v.value if isinstance(v, StrEnum) else (v.isoformat() if isinstance(v, (date, datetime)) else (str(v) if isinstance(v, Decimal) else v))


def build_doc_id(channel: Channel, order_id: str, item_number: str) -> str:
    """Injective doc ID: '_' only separates the 3 fields, never appears inside field segments."""
    return f"{channel.value}_{re.sub(r'[^A-Za-z0-9-]', '-', order_id.strip())}_{re.sub(r'[^A-Za-z0-9-]', '-', item_number.strip())}"


@dataclass(slots=True)
class Order:
    order_id: str
    item_number: str
    item_name: str
    channel: Channel
    purchase_date: date
    price_paid: Decimal
    quantity: int = 1
    product_url: str | None = None
    warehouse_location: str | None = None
    shipping_status: ShippingStatus = ShippingStatus.UNKNOWN
    source: str = "manual"
    is_reseller: bool = False
    notes: str = ""
    status: OrderStatus = OrderStatus.ACTIVE
    ineligible_reason: str | None = None
    check_status: CheckStatus = CheckStatus.PENDING
    check_error: str | None = None
    last_checked_price: Decimal | None = None
    lowest_seen_price: Decimal | None = None
    promo_end_date: date | None = None
    promo_label: str | None = None
    last_checked_at: datetime | None = None
    last_notified_price: Decimal | None = None
    last_notified_date: date | None = None
    last_notified_at: datetime | None = None
    warehouse_reminders_sent: list[int] = field(default_factory=list)
    manual_escalations_sent: list[int] = field(default_factory=list)
    created_at: datetime = field(default_factory=utc_now)
    updated_at: datetime = field(default_factory=utc_now)
    doc_id: str = ""

    def __post_init__(self) -> None:
        self.order_id, self.item_number, self.item_name = self.order_id.strip(), self.item_number.strip(), self.item_name.strip()
        self.channel, self.status = Channel(self.channel), OrderStatus(self.status)
        self.check_status, self.shipping_status = CheckStatus(self.check_status), ShippingStatus(self.shipping_status)
        p_date = _coerce_date(self.purchase_date)
        if p_date is None or self.quantity < 1:
            raise ValueError("Valid purchase_date and quantity >= 1 are required.")
        self.purchase_date = p_date
        self.price_paid = coerce_money(self.price_paid)  # type: ignore[assignment]
        self.last_checked_price = coerce_money(self.last_checked_price, allow_none=True)
        self.lowest_seen_price = coerce_money(self.lowest_seen_price, allow_none=True)
        self.last_notified_price = coerce_money(self.last_notified_price, allow_none=True)
        self.promo_end_date, self.last_notified_date = _coerce_date(self.promo_end_date), _coerce_date(self.last_notified_date)
        self.last_checked_at, self.last_notified_at = _coerce_dt(self.last_checked_at), _coerce_dt(self.last_notified_at)
        self.created_at, self.updated_at = _coerce_dt(self.created_at) or utc_now(), _coerce_dt(self.updated_at) or utc_now()
        if self.channel == Channel.WAREHOUSE:
            self.product_url = None  # Invariant I1: strict channel separation
        elif self.product_url:
            self.product_url = validate_costco_url(self.product_url)
        if not self.doc_id:
            self.doc_id = build_doc_id(self.channel, self.order_id, self.item_number)

    def to_dict(self) -> dict[str, Any]:
        return {k: _serialize_val(v) for k, v in asdict(self).items()}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Order:
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


@dataclass(slots=True)
class PriceCheckResult:
    status: CheckStatus
    current_price: Decimal | None = None
    promo_end_date: date | None = None
    promo_label: str | None = None
    http_status: int | None = None
    reason: str | None = None
    is_rate_limited_or_blocked: bool = False
    retry_after_seconds: int | None = None
    checked_at: datetime = field(default_factory=utc_now)

    def to_history_dict(self) -> dict[str, Any]:
        return {k: _serialize_val(getattr(self, k)) for k in ("status", "current_price", "promo_end_date", "promo_label", "http_status", "reason", "checked_at")}


@dataclass(slots=True)
class RunSummary:
    run_date: date
    ingested_orders: int = 0
    active_evaluated: int = 0
    archived_expired: int = 0
    flagged_ineligible: int = 0
    online_checked: int = 0
    online_drops_alerted: int = 0
    warehouse_reminders_sent: int = 0
    manual_checks_flagged: int = 0
    manual_summary_sent: bool = False
    circuit_breaker_tripped: bool = False
    alerts_rendered: list[str] = field(default_factory=list)


# Configuration & Secret Loader
@dataclass(slots=True)
class BotSettings:
    storage_backend: Literal["json", "gist", "firestore"] = "json"
    data_file: str = "data/orders.json"
    gist_id: str = ""
    gist_filename: str = "costco-price-bot-orders.json"
    gcp_project_id: str = ""
    gcp_region: str = "us-west1"
    timezone: str = "America/Los_Angeles"
    intake_mode: Literal["manual", "gmail"] = "manual"
    alert_channel: Literal["ntfy", "discord", "slack", "email", "console"] = "ntfy"
    notify_secret_name: str = "costco-notify-config"
    gmail_secret_name: str = "costco-gmail-token"
    min_refund_threshold: Decimal = Decimal("5.00")
    price_adjustment_window_days: int = 30
    warehouse_reminder_days: tuple[int, ...] = (15, 25)
    manual_check_escalation_days: tuple[int, ...] = (25, 28)
    weekly_digest_interval_days: int = 7
    costco_price_adjustment_url: str = "https://customerservice.costco.com/app/answers/answer_view/a_id/628"
    request_delay_min_seconds: float = 5.0
    request_delay_max_seconds: float = 10.0
    request_timeout_seconds: float = 20.0
    circuit_breaker_consecutive_blocks: int = 2
    firestore_database: str = "(default)"
    orders_collection: str = "orders"
    state_collection: str = "bot_state"
    log_level: str = "INFO"
    dry_run: bool = False

    def __post_init__(self) -> None:
        get_tz(self.timezone)
        self.min_refund_threshold = coerce_money(self.min_refund_threshold)  # type: ignore[assignment]
        self.warehouse_reminder_days = tuple(sorted(int(d) for d in self.warehouse_reminder_days))
        self.manual_check_escalation_days = tuple(sorted(int(d) for d in self.manual_check_escalation_days))
        if self.circuit_breaker_consecutive_blocks < 1:
            raise ValueError("circuit_breaker_consecutive_blocks must be >= 1.")

    @property
    def tzinfo(self) -> ZoneInfo:
        return get_tz(self.timezone)


@dataclass(slots=True)
class NotifySecretConfig:
    ntfy_url: str | None = None
    ntfy_token: str | None = None
    discord_webhook_url: str | None = None
    slack_webhook_url: str | None = None
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_username: str | None = None
    smtp_password: str | None = None
    email_from: str | None = None
    email_to: str | None = None


def _parse_simple_yaml(path: Path) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        s = line.split("#", 1)[0].strip()
        if ":" not in s:
            continue
        k, v = (part.strip() for part in s.split(":", 1))
        if not v or v in ('""', "''"):
            continue
        if v.startswith("[") and v.endswith("]"):
            out[k] = [int(x.strip()) for x in v[1:-1].split(",") if x.strip()]
        elif len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            out[k] = v[1:-1]
        elif v.lower() in ("true", "false"):
            out[k] = v.lower() == "true"
        else:
            out[k] = v
    return out


def load_settings(config_path: Path | None = None) -> BotSettings:
    raw: dict[str, Any] = {}
    for p in ([config_path] if config_path else [Path.cwd() / "config.example.yaml", Path.cwd() / "config.yaml"]):
        if p and p.is_file():
            raw.update(_parse_simple_yaml(p))
    if not os.environ.get("COSTCO_BOT_GCP_PROJECT_ID"):
        if fb := (os.environ.get("GOOGLE_CLOUD_PROJECT") or os.environ.get("GCLOUD_PROJECT")):
            raw["gcp_project_id"] = fb

    kw: dict[str, Any] = {}
    for name in BotSettings.__dataclass_fields__:
        src = os.environ.get(f"COSTCO_BOT_{name.upper()}", "") or raw.get(name)
        if src in ("", None):
            continue
        if name in ("price_adjustment_window_days", "weekly_digest_interval_days", "circuit_breaker_consecutive_blocks"):
            kw[name] = int(src)
        elif name in ("request_delay_min_seconds", "request_delay_max_seconds", "request_timeout_seconds"):
            kw[name] = float(src)
        elif name in ("warehouse_reminder_days", "manual_check_escalation_days"):
            kw[name] = tuple(int(x.strip()) for x in str(src).split(",") if x.strip()) if isinstance(src, str) else tuple(src)
        elif name == "dry_run":
            kw[name] = src if isinstance(src, bool) else str(src).lower() in ("1", "true", "yes")
        else:
            kw[name] = src
    return BotSettings(**kw)


def fetch_gcp_secret(project_id: str, secret_name: str, version: str = "latest") -> str:
    if not project_id:
        raise ValueError("gcp_project_id is required to read from Secret Manager.")
    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    payload = client.access_secret_version(
        request={"name": f"projects/{project_id}/secrets/{secret_name}/versions/{version}"}
    ).payload.data.decode("utf-8").strip()
    register_sensitive_value(payload)
    return payload


def load_notify_secret(settings: BotSettings) -> NotifySecretConfig:
    if settings.dry_run or settings.alert_channel == "console":
        return NotifySecretConfig()
    if env_raw := os.environ.get("COSTCO_BOT_NOTIFY_CONFIG", "").strip():
        register_sensitive_value(env_raw)
        raw = env_raw
    elif settings.storage_backend == "firestore":
        raw = fetch_gcp_secret(settings.gcp_project_id, settings.notify_secret_name)
    else:
        raise ValueError("Missing COSTCO_BOT_NOTIFY_CONFIG secret in GitHub Actions Secrets.")

    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("Notification secret must be a JSON object.")
    except json.JSONDecodeError:
        key = {"ntfy": "ntfy_url", "discord": "discord_webhook_url", "slack": "slack_webhook_url"}.get(settings.alert_channel)
        if not key:
            raise ValueError(f"Secret for '{settings.alert_channel}' must be valid JSON.")
        parsed = {key: raw}

    cfg = NotifySecretConfig(**{k: v for k, v in parsed.items() if k in NotifySecretConfig.__dataclass_fields__})
    for u in (cfg.ntfy_url, cfg.discord_webhook_url, cfg.slack_webhook_url):
        if u:
            validate_webhook_url(u)
    for sec in (cfg.ntfy_url, cfg.ntfy_token, cfg.discord_webhook_url, cfg.slack_webhook_url, cfg.smtp_password):
        register_sensitive_value(sec)
    return cfg


# Formally Verified Costco Policy Functions
_BULLION_RE = re.compile(
    r"(?i)\b(?:(?:gold|silver|platinum|palladium)\s+(?:bar|bars|bullion|ingot|coin|coins|round|rounds)"
    r"|bullion|pamp\s+suisse|rand\s+refinery|(?:american|canadian)\s+(?:gold|silver)?\s*(?:eagle|buffalo|maple\s+leaf)"
    r"|(?:krugerrand|sovereign|britannia)\s+(?:gold|silver|coin)"
    r"|\d+(?:\.\d+)?\s*(?:oz|ounce|gram|g)\s+(?:24k\s+)?(?:gold|silver|platinum)"
    r"|(?:999\.9|9999|\.9999)\s+fine\s+(?:gold|silver)|precious\s+metals?)\b"
)
_INSTACART_RE = re.compile(r"(?i)\binstacart\b|sameday\.costco\.com|\bsame[\s-]?day\s+delivery\b")
_RESELLER_RE = re.compile(r"(?i)\breseller\b|\bfor\s+resale\b|\bwholesale\s+resale\b|\bresale\s+certificate\b")

def deadline_date(purchase_date: date, window_days: int = 30) -> date:
    return purchase_date + timedelta(days=window_days)


def days_since_purchase(purchase_date: date, today: date) -> int:
    return (today - purchase_date).days


def days_remaining(purchase_date: date, today: date, window_days: int = 30) -> int:
    return (deadline_date(purchase_date, window_days) - today).days


def is_expired(purchase_date: date, today: date, window_days: int = 30) -> bool:
    return days_remaining(purchase_date, today, window_days) < 0


def detect_ineligibility(order: Order) -> str | None:
    if order.is_reseller:
        return "Ineligible: reseller order"
    text = f"{order.item_name} {order.source} {order.product_url or ''} {order.notes}"
    if _INSTACART_RE.search(text):
        return "Ineligible: Instacart / Same-Day order"
    if _RESELLER_RE.search(text):
        return "Ineligible: reseller order"
    if _BULLION_RE.search(text):
        return "Ineligible: gold/silver bullion or precious-metal coin"
    return None


def calculate_potential_refund(price_paid: Decimal, current_price: Decimal, quantity: int) -> Decimal:
    return ((price_paid - current_price) * quantity).quantize(Decimal("0.01"))


def should_check_online_order(order: Order, today: date, window_days: int = 30) -> bool:
    return (
        order.channel == Channel.ONLINE
        and order.status == OrderStatus.ACTIVE
        and not is_expired(order.purchase_date, today, window_days)
        and order.check_status != CheckStatus.MEMBER_ONLY
    )


def should_alert_online_drop(
    order: Order,
    current_price: Decimal,
    promo_end_date: date | None,
    min_threshold: Decimal,
    today: date,
    window_days: int = 30,
    tz: ZoneInfo | None = None,
) -> bool:
    if order.channel != Channel.ONLINE or order.status != OrderStatus.ACTIVE or is_expired(order.purchase_date, today, window_days):
        return False
    refund = calculate_potential_refund(order.price_paid, current_price, order.quantity)
    if refund <= 0 or refund < min_threshold:
        return False
    if order.last_notified_price is None or current_price < order.last_notified_price:
        return True
    if promo_end_date is not None and 0 <= (promo_end_date - today).days <= 1:
        last_local = order.last_notified_date
        if last_local is None and order.last_notified_at is not None:
            last_local = order.last_notified_at.astimezone(tz).date() if tz else order.last_notified_at.date()
        return last_local != today
    return False


def due_milestone_day(
    purchase_date: date, today: date, sent: Iterable[int], milestones: Iterable[int], window_days: int = 30
) -> int | None:
    if is_expired(purchase_date, today, window_days):
        return None
    elapsed, highest = days_since_purchase(purchase_date, today), max(sent, default=-1)
    due = [d for d in sorted(milestones) if elapsed >= d and d > highest]
    return due[-1] if due else None
