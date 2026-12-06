"""Typed domain models for orders, price checks, alerts, and run summaries."""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from decimal import Decimal
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator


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


def build_doc_id(channel: Channel, order_id: str, item_number: str) -> str:
    """Create a deterministic, Firestore-safe document ID."""
    safe_order = re.sub(r"[^A-Za-z0-9_-]", "-", order_id.strip())
    safe_item = re.sub(r"[^A-Za-z0-9_-]", "-", item_number.strip())
    return f"{channel.value}_{safe_order}_{safe_item}"


class Order(BaseModel):
    """Tracked Costco purchase stored in Firestore (Native mode)."""

    doc_id: str = ""
    order_id: str
    item_number: str
    item_name: str
    channel: Channel
    purchase_date: date
    price_paid: Decimal
    quantity: int = Field(default=1, ge=1)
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
    last_notified_at: datetime | None = None
    warehouse_reminders_sent: list[int] = Field(default_factory=list)
    manual_escalations_sent: list[int] = Field(default_factory=list)

    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)

    @field_validator("price_paid", "last_checked_price", "lowest_seen_price", "last_notified_price", mode="before")
    @classmethod
    def _coerce_money(cls, value: Any) -> Decimal | None:
        if value is None or value == "":
            return None
        return Decimal(str(value)).quantize(Decimal("0.01"))

    def model_post_init(self, __context: Any) -> None:
        if not self.doc_id:
            self.doc_id = build_doc_id(self.channel, self.order_id, self.item_number)

    def to_firestore_dict(self) -> dict[str, Any]:
        """Serialize cleanly for Cloud Firestore (strings for Decimals & ISO dates)."""
        return {
            "doc_id": self.doc_id,
            "order_id": self.order_id,
            "item_number": self.item_number,
            "item_name": self.item_name,
            "channel": self.channel.value,
            "purchase_date": self.purchase_date.isoformat(),
            "price_paid": str(self.price_paid),
            "quantity": self.quantity,
            "product_url": self.product_url,
            "warehouse_location": self.warehouse_location,
            "shipping_status": self.shipping_status.value,
            "source": self.source,
            "is_reseller": self.is_reseller,
            "notes": self.notes,
            "status": self.status.value,
            "ineligible_reason": self.ineligible_reason,
            "check_status": self.check_status.value,
            "check_error": self.check_error,
            "last_checked_price": str(self.last_checked_price) if self.last_checked_price is not None else None,
            "lowest_seen_price": str(self.lowest_seen_price) if self.lowest_seen_price is not None else None,
            "promo_end_date": self.promo_end_date.isoformat() if self.promo_end_date else None,
            "promo_label": self.promo_label,
            "last_checked_at": self.last_checked_at,
            "last_notified_price": str(self.last_notified_price) if self.last_notified_price is not None else None,
            "last_notified_at": self.last_notified_at,
            "warehouse_reminders_sent": list(self.warehouse_reminders_sent),
            "manual_escalations_sent": list(self.manual_escalations_sent),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_firestore_dict(cls, data: dict[str, Any]) -> Order:
        return cls(**data)


class PriceCheckResult(BaseModel):
    """Outcome of a single public Costco.com price check."""

    status: CheckStatus
    current_price: Decimal | None = None
    promo_end_date: date | None = None
    promo_label: str | None = None
    http_status: int | None = None
    reason: str | None = None
    is_rate_limited_or_blocked: bool = False
    retry_after_seconds: int | None = None
    checked_at: datetime = Field(default_factory=utc_now)

    def to_history_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "current_price": str(self.current_price) if self.current_price is not None else None,
            "promo_end_date": self.promo_end_date.isoformat() if self.promo_end_date else None,
            "promo_label": self.promo_label,
            "http_status": self.http_status,
            "reason": self.reason,
            "checked_at": self.checked_at,
        }


class OnlinePriceDropAlert(BaseModel):
    """Copy-paste-ready alert matching all Costco.com Price Adjustment form fields."""

    order_id: str
    item_number: str
    item_name: str
    purchase_date: date
    price_paid: Decimal
    current_price: Decimal
    quantity: int
    potential_refund: Decimal
    shipping_status: ShippingStatus
    days_left: int
    deadline_date: date
    promo_end_date: date | None = None
    promo_label: str | None = None
    product_url: str | None = None
    price_adjustment_portal_url: str


class WarehouseReminderAlert(BaseModel):
    """Day 15 / Day 25 reminder for in-warehouse purchases (never cross-compared with online)."""

    order_id: str
    item_number: str
    item_name: str
    purchase_date: date
    price_paid: Decimal
    quantity: int
    warehouse_location: str | None
    milestone_day: int
    days_elapsed: int
    days_left: int
    deadline_date: date


class ManualCheckItem(BaseModel):
    """Uncheckable or member-only online item surfaced for quick human spot-checking."""

    order_id: str
    item_number: str
    item_name: str
    price_paid: Decimal
    days_left: int
    deadline_date: date
    product_url: str | None
    reason: str
    urgent: bool = False


class ManualCheckSummaryAlert(BaseModel):
    """Weekly summary (or Day 25/28 urgent escalation) of items needing manual check."""

    title: str
    is_urgent_escalation: bool = False
    items: list[ManualCheckItem]


class RunSummary(BaseModel):
    """Structured metrics recorded at the end of each Cloud Run Job execution."""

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
    alerts_rendered: list[str] = Field(default_factory=list)
