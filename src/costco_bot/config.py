"""Configuration & Secret Manager loader (zero hardcoded secrets or form URLs)."""

from __future__ import annotations

import json
import logging
import os
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from costco_bot.redaction import register_sensitive_value

logger = logging.getLogger(__name__)


class BotSettings(BaseSettings):
    """Non-secret runtime settings loaded from YAML + environment variables."""

    model_config = SettingsConfigDict(
        env_prefix="COSTCO_BOT_",
        env_file=None,  # Never silently pull .env files into cloud runtime
        extra="ignore",
    )

    storage_backend: Literal["json", "firestore"] = "json"
    data_file: str = "data/orders.json"

    gcp_project_id: str = ""
    gcp_region: str = "us-west1"
    timezone: str = "America/Los_Angeles"

    intake_mode: Literal["manual", "gmail"] = "manual"
    alert_channel: Literal["ntfy", "discord", "slack", "email", "console"] = "ntfy"

    notify_secret_name: str = "costco-notify-config"
    gmail_secret_name: str = "costco-gmail-token"

    min_refund_threshold: Decimal = Decimal("5.00")
    price_adjustment_window_days: int = 30
    warehouse_reminder_days: list[int] = Field(default_factory=lambda: [15, 25])
    manual_check_escalation_days: list[int] = Field(default_factory=lambda: [25, 28])
    weekly_digest_interval_days: int = 7

    costco_price_adjustment_url: str = (
        "https://customerservice.costco.com/app/answers/answer_view/a_id/628"
    )

    request_delay_min_seconds: float = 5.0
    request_delay_max_seconds: float = 10.0
    request_timeout_seconds: float = 20.0
    circuit_breaker_consecutive_blocks: int = 2

    firestore_database: str = "(default)"
    orders_collection: str = "orders"
    state_collection: str = "bot_state"

    log_level: str = "INFO"
    dry_run: bool = False

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, value: str) -> str:
        ZoneInfo(value)
        return value

    @field_validator("min_refund_threshold", mode="before")
    @classmethod
    def _coerce_decimal(cls, value: Any) -> Decimal:
        return Decimal(str(value)).quantize(Decimal("0.01"))

    @property
    def tzinfo(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)


class NotifySecretConfig(BaseModel):
    """Notification credentials loaded strictly from Google Cloud Secret Manager (or dry-run)."""

    # ntfy.sh
    ntfy_url: str | None = None
    ntfy_token: str | None = None

    # Discord / Slack webhooks
    discord_webhook_url: str | None = None
    slack_webhook_url: str | None = None

    # Isolated burner Email (SMTP App Password)
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 465
    smtp_username: str | None = None
    smtp_password: str | None = None
    email_from: str | None = None
    email_to: str | None = None


def _load_yaml_defaults(config_path: Path | None = None) -> dict[str, Any]:
    candidates: list[Path] = []
    if config_path is not None:
        candidates.append(config_path)
    else:
        cwd = Path.cwd()
        candidates.extend([cwd / "config.example.yaml", cwd / "config.yaml"])

    merged: dict[str, Any] = {}
    for candidate in candidates:
        if candidate.is_file():
            data = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
            if isinstance(data, dict):
                merged.update({k: v for k, v in data.items() if v not in ("", None)})
    return merged


def load_settings(config_path: Path | None = None) -> BotSettings:
    """Load settings with precedence: env vars > config.yaml > config.example.yaml > defaults."""
    yaml_data = _load_yaml_defaults(config_path)

    # Also honor standard GCP project env vars if COSTCO_BOT_GCP_PROJECT_ID is unset
    if not os.environ.get("COSTCO_BOT_GCP_PROJECT_ID"):
        fallback_project = (
            os.environ.get("GOOGLE_CLOUD_PROJECT")
            or os.environ.get("GCLOUD_PROJECT")
            or yaml_data.get("gcp_project_id", "")
        )
        if fallback_project:
            yaml_data["gcp_project_id"] = fallback_project

    # Let explicit COSTCO_BOT_* environment variables win over YAML files
    env_overrides: dict[str, Any] = {}
    for field_name in BotSettings.model_fields:
        env_key = f"COSTCO_BOT_{field_name.upper()}"
        if env_key in os.environ and os.environ[env_key] != "":
            raw = os.environ[env_key]
            if field_name in ("warehouse_reminder_days", "manual_check_escalation_days"):
                env_overrides[field_name] = [int(x.strip()) for x in raw.split(",") if x.strip()]
            else:
                env_overrides[field_name] = raw

    yaml_data.update(env_overrides)
    return BotSettings(**yaml_data)


def fetch_secret_payload(project_id: str, secret_name: str, version: str = "latest") -> str:
    """Fetch a secret payload from Google Cloud Secret Manager and register it for log redaction."""
    if not project_id:
        raise ValueError("gcp_project_id is required to read from Google Cloud Secret Manager.")

    from google.cloud import secretmanager

    client = secretmanager.SecretManagerServiceClient()
    resource_name = f"projects/{project_id}/secrets/{secret_name}/versions/{version}"
    logger.info("Loading secret '%s' (version=%s) from Secret Manager.", secret_name, version)
    response = client.access_secret_version(request={"name": resource_name})
    payload = response.payload.data.decode("utf-8").strip()
    register_sensitive_value(payload)
    return payload


def load_notify_secret(settings: BotSettings) -> NotifySecretConfig:
    """Load notification secret config from GitHub Secret env var or GCP Secret Manager."""
    if settings.dry_run or settings.alert_channel == "console":
        return NotifySecretConfig()

    # GitHub Actions / env-injected secret (never stored in repo or config files)
    env_payload = os.environ.get("COSTCO_BOT_NOTIFY_CONFIG", "").strip()
    if env_payload:
        register_sensitive_value(env_payload)
        raw = env_payload
    elif settings.storage_backend == "firestore":
        raw = fetch_secret_payload(settings.gcp_project_id, settings.notify_secret_name)
    else:
        raise ValueError(
            "Missing COSTCO_BOT_NOTIFY_CONFIG secret. Add it in GitHub Repo -> Settings -> "
            "Secrets and variables -> Actions (e.g. {\"ntfy_url\":\"https://ntfy.sh/your-private-topic\"})."
        )
    try:
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise ValueError("Notification secret must be a JSON object.")
    except json.JSONDecodeError:
        # Allow bare URL strings for convenience (e.g. an ntfy or webhook URL)
        if settings.alert_channel == "ntfy":
            parsed = {"ntfy_url": raw}
        elif settings.alert_channel == "discord":
            parsed = {"discord_webhook_url": raw}
        elif settings.alert_channel == "slack":
            parsed = {"slack_webhook_url": raw}
        else:
            raise ValueError(
                f"Secret '{settings.notify_secret_name}' for channel '{settings.alert_channel}' must be valid JSON."
            )

    cfg = NotifySecretConfig(**parsed)
    for sensitive in (
        cfg.ntfy_url,
        cfg.ntfy_token,
        cfg.discord_webhook_url,
        cfg.slack_webhook_url,
        cfg.smtp_password,
    ):
        register_sensitive_value(sensitive)
    return cfg
