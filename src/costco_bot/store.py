"""Persistence backends: atomic JsonFileStore (GitHub Actions), InMemoryStore, and lazy FirestoreStore."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol

from costco_bot.core import BotSettings, Order, OrderStatus, PriceCheckResult, register_sensitive_value


class OrderStore(Protocol):
    def upsert_order(self, order: Order) -> None: ...
    def get_order(self, doc_id: str) -> Order | None: ...
    def find_orders_by_order_id(self, order_id: str) -> list[Order]: ...
    def list_orders(self, status: OrderStatus | None = None) -> list[Order]: ...
    def record_price_history(self, doc_id: str, result: PriceCheckResult) -> None: ...
    def get_state(self, key: str) -> dict[str, Any]: ...
    def set_state(self, key: str, data: dict[str, Any]) -> None: ...


class InMemoryStore:
    """Fast dict-backed store (also subclassed by atomic JsonFileStore)."""

    def __init__(self, initial_orders: list[Order] | None = None) -> None:
        self._data: dict[str, dict[str, Any]] = {"orders": {}, "price_history": {}, "state": {}}
        for o in initial_orders or []:
            self.upsert_order(o)

    def _flush(self) -> None:
        pass

    def upsert_order(self, order: Order) -> None:
        order.updated_at = datetime.now(timezone.utc)
        self._data["orders"][order.doc_id] = order.to_dict()
        self._flush()

    def get_order(self, doc_id: str) -> Order | None:
        raw = self._data["orders"].get(doc_id)
        return Order.from_dict(raw) if raw else None

    def find_orders_by_order_id(self, order_id: str) -> list[Order]:
        t = order_id.strip()
        return [Order.from_dict(r) for r in self._data["orders"].values() if r.get("order_id") == t or r.get("doc_id") == t]

    def list_orders(self, status: OrderStatus | None = None) -> list[Order]:
        orders = [Order.from_dict(r) for r in self._data["orders"].values()]
        return [o for o in orders if o.status == status] if status is not None else orders

    def record_price_history(self, doc_id: str, result: PriceCheckResult) -> None:
        hist = self._data["price_history"].setdefault(doc_id, [])
        hist.append(result.to_history_dict())
        if len(hist) > 45:
            self._data["price_history"][doc_id] = hist[-45:]
        self._flush()

    def get_state(self, key: str) -> dict[str, Any]:
        return dict(self._data["state"].get(key) or {})

    def set_state(self, key: str, data: dict[str, Any]) -> None:
        self._data["state"].setdefault(key, {}).update(data)
        self._flush()


class JsonFileStore(InMemoryStore):
    """Atomic JSON persistence for private GitHub Actions repos."""

    def __init__(self, path: Path) -> None:
        self._path = path
        super().__init__()
        if path.is_file() and (raw := path.read_text(encoding="utf-8").strip()):
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                for k in ("orders", "price_history", "state"):
                    self._data[k] = dict(parsed.get(k) or {})

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self._path)


class FirestoreStore:
    """Optional Google Cloud Firestore Native backend (lazy-imported only when configured)."""

    def __init__(self, settings: BotSettings) -> None:
        from google.cloud import firestore

        self._client = firestore.Client(project=settings.gcp_project_id or None, database=settings.firestore_database)
        self._orders, self._state = settings.orders_collection, settings.state_collection

    def upsert_order(self, order: Order) -> None:
        order.updated_at = datetime.now(timezone.utc)
        self._client.collection(self._orders).document(order.doc_id).set(order.to_dict(), merge=True)

    def get_order(self, doc_id: str) -> Order | None:
        snap = self._client.collection(self._orders).document(doc_id).get()
        return Order.from_dict(snap.to_dict() or {}) if snap.exists else None

    def find_orders_by_order_id(self, order_id: str) -> list[Order]:
        from google.cloud.firestore_v1.base_query import FieldFilter

        return [Order.from_dict(d.to_dict() or {}) for d in self._client.collection(self._orders).where(filter=FieldFilter("order_id", "==", order_id.strip())).stream()]

    def list_orders(self, status: OrderStatus | None = None) -> list[Order]:
        col = self._client.collection(self._orders)
        if status is not None:
            from google.cloud.firestore_v1.base_query import FieldFilter

            docs = col.where(filter=FieldFilter("status", "==", status.value)).stream()
        else:
            docs = col.stream()
        return [Order.from_dict(d.to_dict() or {}) for d in docs]

    def record_price_history(self, doc_id: str, result: PriceCheckResult) -> None:
        stamp = result.checked_at.strftime("%Y%m%dT%H%M%SZ")
        self._client.collection(self._orders).document(doc_id).collection("price_history").document(stamp).set(result.to_history_dict())

    def get_state(self, key: str) -> dict[str, Any]:
        snap = self._client.collection(self._state).document(key).get()
        return dict(snap.to_dict() or {}) if snap.exists else {}

    def set_state(self, key: str, data: dict[str, Any]) -> None:
        self._client.collection(self._state).document(key).set(data, merge=True)


class GistStore(InMemoryStore):
    """Private (secret) GitHub Gist persistence so your main bot repo can safely be 100% PUBLIC."""

    def __init__(self, gist_id: str, token: str, filename: str = "costco-price-bot-orders.json") -> None:
        if not gist_id.strip() or not token.strip():
            raise ValueError("COSTCO_BOT_GIST_ID and COSTCO_BOT_GIST_TOKEN are required for gist storage.")
        self._gist_id = gist_id.strip()
        self._token = token.strip()
        self._filename = filename
        register_sensitive_value(self._token)
        register_sensitive_value(self._gist_id)
        super().__init__()
        self._load_remote()

    def _api_request(self, method: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        import urllib.request

        url = f"https://api.github.com/gists/{self._gist_id}"
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "costco-price-bot/0.3",
        }
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def _load_remote(self) -> None:
        doc = self._api_request("GET")
        content = (doc.get("files") or {}).get(self._filename, {}).get("content", "").strip()
        if content:
            parsed = json.loads(content)
            if isinstance(parsed, dict):
                for k in ("orders", "price_history", "state"):
                    self._data[k] = dict(parsed.get(k) or {})

    def _flush(self) -> None:
        body = json.dumps(self._data, indent=2, sort_keys=True) + "\n"
        self._api_request("PATCH", {"files": {self._filename: {"content": body}}})


def create_store(settings: BotSettings) -> OrderStore:
    if settings.storage_backend == "firestore":
        return FirestoreStore(settings)
    if settings.storage_backend == "gist":
        gist_id = settings.gist_id or os.environ.get("COSTCO_BOT_GIST_ID", "")
        token = os.environ.get("COSTCO_BOT_GIST_TOKEN", "")
        return GistStore(gist_id=gist_id, token=token, filename=settings.gist_filename)
    return JsonFileStore(Path(settings.data_file))
