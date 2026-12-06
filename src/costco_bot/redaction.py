"""Log redaction utilities to prevent membership numbers or secrets from leaking to logs."""

from __future__ import annotations

import logging
import re
from typing import Iterable

# Explicit labeled membership numbers (e.g., "Membership #: 111829304122", "member_id=1118-2930-4122")
_LABELED_MEMBERSHIP_RE = re.compile(
    r"(?i)\b(membership(?:[_\s-]*(?:number|num|no|id|#))?|member(?:[_\s-]*(?:number|num|no|id|#)))\s*([:=#]|\s)\s*(['\"]?)([0-9][0-9\s-]{6,18}[0-9])\3"
)

# Standalone 11- or 12-digit Costco US membership numbers (typically start with 11/12/13 or grouped 4-4-4)
_GROUPED_12_DIGIT_RE = re.compile(r"\b\d{4}[-\s]\d{4}[-\s]\d{4}\b")
_RAW_COSTCO_MEMBER_RE = re.compile(r"\b1[1-9]\d{9,10}\b")

# Webhook URLs & secret tokens
_DISCORD_WEBHOOK_RE = re.compile(r"https://(?:canary\.|ptb\.)?discord(?:app)?\.com/api/webhooks/[^\s\"'<>]+")
_SLACK_WEBHOOK_RE = re.compile(r"https://hooks\.slack\.com/services/[^\s\"'<>]+")
_BEARER_TOKEN_RE = re.compile(r"(?i)(Authorization\s*[:=]\s*Bearer\s+|Bearer\s+)([A-Za-z0-9._~+/=-]{8,})")
_JSON_SECRET_FIELD_RE = re.compile(
    r'(?i)("(?:refresh_token|access_token|client_secret|password|app_password|token|webhook_url)"\s*:\s*")([^"]+)(")'
)


def mask_membership_number(value: str | None) -> str:
    """Return a masked representation of a Costco membership number."""
    if not value:
        return "[NONE]"
    digits = re.sub(r"\D", "", value)
    if len(digits) >= 4:
        return f"****-****-{digits[-4:]}"
    return "[REDACTED_MEMBERSHIP]"


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub Costco membership numbers, webhooks, and tokens from text."""
    if not text:
        return text

    scrubbed = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            scrubbed = scrubbed.replace(secret, "[REDACTED]")

    scrubbed = _DISCORD_WEBHOOK_RE.sub("https://discord.com/api/webhooks/[REDACTED]", scrubbed)
    scrubbed = _SLACK_WEBHOOK_RE.sub("https://hooks.slack.com/services/[REDACTED]", scrubbed)
    scrubbed = _BEARER_TOKEN_RE.sub(r"\1[REDACTED_TOKEN]", scrubbed)
    scrubbed = _JSON_SECRET_FIELD_RE.sub(r"\1[REDACTED]\3", scrubbed)
    scrubbed = _LABELED_MEMBERSHIP_RE.sub(r"\1\2\3[REDACTED_MEMBERSHIP]\3", scrubbed)
    scrubbed = _GROUPED_12_DIGIT_RE.sub("[REDACTED_MEMBERSHIP]", scrubbed)
    scrubbed = _RAW_COSTCO_MEMBER_RE.sub("[REDACTED_MEMBERSHIP]", scrubbed)
    return scrubbed


class RedactingFilter(logging.Filter):
    """Logging filter that guarantees sensitive values are masked before emission."""

    def __init__(self, extra_secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self._extra_secrets: list[str] = [s for s in extra_secrets if s and len(s) >= 4]

    def register_secret(self, value: str | None) -> None:
        if value and len(value) >= 4 and value not in self._extra_secrets:
            self._extra_secrets.append(value)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
            record.msg = redact_text(rendered, self._extra_secrets)
            record.args = ()
            if record.exc_text:
                record.exc_text = redact_text(record.exc_text, self._extra_secrets)
        except Exception:
            # Never break logging, but fail closed on the message if formatting errors
            record.msg = "[REDACTED_LOG_ERROR]"
            record.args = ()
        return True


_ACTIVE_FILTER: RedactingFilter | None = None


def register_sensitive_value(value: str | None) -> None:
    """Register a runtime secret (e.g., webhook URL or local membership ID) for automatic log redaction."""
    if _ACTIVE_FILTER is not None:
        _ACTIVE_FILTER.register_secret(value)


def configure_logging(level: str = "INFO", extra_secrets: Iterable[str] = ()) -> RedactingFilter:
    """Configure root logging with mandatory membership & secret redaction."""
    global _ACTIVE_FILTER
    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    redactor = RedactingFilter(extra_secrets=extra_secrets)
    _ACTIVE_FILTER = redactor

    if not root.handlers:
        handler = logging.StreamHandler()
        formatter = logging.Formatter(
            fmt="%(asctime)s %(levelname)s [%(name)s] %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
        handler.setFormatter(formatter)
        root.addHandler(handler)

    for handler in root.handlers:
        # Remove any older redacting filter before adding the fresh instance
        handler.filters = [f for f in handler.filters if not isinstance(f, RedactingFilter)]
        handler.addFilter(redactor)

    # Keep verbose third-party HTTP libraries quiet so headers/URLs are not spammed
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return redactor
