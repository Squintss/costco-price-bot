"""Firestore Native persistence layer plus an in-memory store for dry-runs and tests."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from costco_bot.config import BotSettings
from costco_bot.models import Order, OrderStatus, PriceCheckResult

logger = logging.getLogger(__name__)


class OrderStore(Protocol):
    """Abstract persistence interface (Cloud Firestore in production, InMemoryStore in dry-run)."""

    def upsert_order(self, order: Order) -> None: ...

    def get_order(self, doc_id: str) -> Order | None: ...

    def find_orders_by_order_id(self, order_id: str) -> list[Order]: ...

    def list_orders(self, status: OrderStatus | None = None) -> list[Order]: ...

    def record_price_history(self, doc_id: str, result: PriceCheckResult) -> None: ...

    def get_state(self, key: str) -> dict[str, Any]: ...

    def set_state(self, key: str, data: dict[str, Any]) -> None: ...


class FirestoreStore:
    """Google Cloud Firestore (Native mode, default database) persistence backend."""

    def __init__(self, settings: BotSettings) -> None:
        from google.cloud import firestore

        project = settings.gcp_project_id or None
        self._client = firestore.Client(project=project, database=settings.firestore_database)
        self._orders_col = settings.orders_collection
        self._state_col = settings.state_collection
        logger.info(
            "Connected to Cloud Firestore (database=%s, collection=%s).",
            settings.firestore_database,
            self._orders_col,
        )

    def upsert_order(self, order: Order) -> None:
        order.updated_at = datetime.now(timezone.utc)
        ref = self._client.collection(self._orders_col).document(order.doc_id)
        ref.set(order.to_firestore_dict(), merge=True)

    def get_order(self, doc_id: str) -> Order | None:
        snap = self._client.collection(self._orders_col).document(doc_id).get()
        if not snap.exists:
            return None
        return Order.from_firestore_dict(snap.to_dict() or {})

    def find_orders_by_order_id(self, order_id: str) -> list[Order]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        query = self._client.collection(self._orders_col).where(
            filter=FieldFilter("order_id", "==", order_id.strip())
        )
        return [Order.from_firestore_dict(doc.to_dict() or {}) for doc in query.stream()]

    def list_orders(self, status: OrderStatus | None = None) -> list[Order]:
        col = self._client.collection(self._orders_col)
        if status is not None:
            from google.cloud.firestore_v1.base_query import FieldFilter

            docs = col.where(filter=FieldFilter("status", "==", status.value)).stream()
        else:
            docs = col.stream()
        return [Order.from_firestore_dict(doc.to_dict() or {}) for doc in docs]

    def record_price_history(self, doc_id: str, result: PriceCheckResult) -> None:
        stamp = result.checked_at.strftime("%Y%m%dT%H%M%SZ")
        ref = (
            self._client.collection(self._orders_col)
            .document(doc_id)
            .collection("price_history")
            .document(stamp)
        )
        ref.set(result.to_history_dict())

    def get_state(self, key: str) -> dict[str, Any]:
        snap = self._client.collection(self._state_col).document(key).get()
        if not snap.exists:
            return {}
        return dict(snap.to_dict() or {})

    def set_state(self, key: str, data: dict[str, Any]) -> None:
        self._client.collection(self._state_col).document(key).set(data, merge=True)


class InMemoryStore:
    """Ephemeral in-memory store for offline dry-runs and automated tests (zero SQLite)."""

    def __init__(self, initial_orders: list[Order] | None = None) -> None:
        self._orders: dict[str, Order] = {}
        self._history: dict[str, list[dict[str, Any]]] = {}
        self._state: dict[str, dict[str, Any]] = {}
        for order in initial_orders or []:
            self.upsert_order(order)

    def upsert_order(self, order: Order) -> None:
        order.updated_at = datetime.now(timezone.utc)
        self._orders[order.doc_id] = order.model_copy(deep=True)

    def get_order(self, doc_id: str) -> Order | None:
        found = self._orders.get(doc_id)
        return found.model_copy(deep=True) if found else None

    def find_orders_by_order_id(self, order_id: str) -> list[Order]:
        target = order_id.strip()
        return [
            o.model_copy(deep=True)
            for o in self._orders.values()
            if o.order_id == target or o.doc_id == target
        ]

    def list_orders(self, status: OrderStatus | None = None) -> list[Order]:
        orders = list(self._orders.values())
        if status is not None:
            orders = [o for o in orders if o.status == status]
        return [o.model_copy(deep=True) for o in orders]

    def record_price_history(self, doc_id: str, result: PriceCheckResult) -> None:
        self._history.setdefault(doc_id, []).append(result.to_history_dict())

    def get_price_history(self, doc_id: str) -> list[dict[str, Any]]:
        return list(self._history.get(doc_id, []))

    def get_state(self, key: str) -> dict[str, Any]:
        return dict(self._state.get(key, {}))

    def set_state(self, key: str, data: dict[str, Any]) -> None:
        current = self._state.get(key, {})
        current.update(data)
        self._state[key] = current


def _json_default(obj: Any) -> Any:
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


class JsonFileStore:
    """Atomic JSON-file persistence backend for private GitHub Actions repos (zero cloud card needed)."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._data: dict[str, Any] = {"orders": {}, "price_history": {}, "state": {}}
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        raw = self._path.read_text(encoding="utf-8").strip()
        if not raw:
            return
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            self._data["orders"] = dict(parsed.get("orders") or {})
            self._data["price_history"] = dict(parsed.get("price_history") or {})
            self._data["state"] = dict(parsed.get("state") or {})

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        serialized = json.dumps(self._data, indent=2, sort_keys=True, default=_json_default) + "\n"
        tmp_path.write_text(serialized, encoding="utf-8")
        os.replace(tmp_path, self._path)

    def upsert_order(self, order: Order) -> None:
        order.updated_at = datetime.now(timezone.utc)
        self._data["orders"][order.doc_id] = order.to_firestore_dict()
        self._save()

    def get_order(self, doc_id: str) -> Order | None:
        raw = self._data["orders"].get(doc_id)
        return Order.from_firestore_dict(raw) if raw else None

    def find_orders_by_order_id(self, order_id: str) -> list[Order]:
        target = order_id.strip()
        matches: list[Order] = []
        for raw in self._data["orders"].values():
            if raw.get("order_id") == target or raw.get("doc_id") == target:
                matches.append(Order.from_firestore_dict(raw))
        return matches

    def list_orders(self, status: OrderStatus | None = None) -> list[Order]:
        orders = [Order.from_firestore_dict(raw) for raw in self._data["orders"].values()]
        if status is not None:
            orders = [o for o in orders if o.status == status]
        return orders

    def record_price_history(self, doc_id: str, result: PriceCheckResult) -> None:
        history = self._data["price_history"].setdefault(doc_id, [])
        history.append(result.to_history_dict())
        # Keep the latest 45 daily snapshots per order so the JSON stays tiny
        if len(history) > 45:
            self._data["price_history"][doc_id] = history[-45:]
        self._save()

    def get_state(self, key: str) -> dict[str, Any]:
        return dict(self._data["state"].get(key) or {})

    def set_state(self, key: str, data: dict[str, Any]) -> None:
        current = dict(self._data["state"].get(key) or {})
        current.update(data)
        self._data["state"][key] = current
        self._save()


def create_store(settings: BotSettings) -> OrderStore:
    """Instantiate the configured persistence backend (JSON for GitHub Actions or Firestore for GCP)."""
    if settings.storage_backend == "firestore":
        return FirestoreStore(settings)
    return JsonFileStore(Path(settings.data_file))
