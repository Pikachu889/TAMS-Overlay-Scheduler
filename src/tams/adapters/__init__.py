"""Provider adapters for TAMS Phase 4+ (including optional Backend Relay)."""

from tams.adapters.discord_adapter import DiscordWebhookAdapter
from tams.adapters.r2_s3_adapter import CloudflareR2Adapter
from tams.adapters.relay_adapter import (
    RelayProviderAdapter,
    client_device_label,
    fetch_relay_admin_activity,
    fetch_relay_destinations,
    load_bundled_default_relay_url,
    relay_admin_login,
    report_relay_upload_metadata,
    validate_relay_url,
)
from tams.adapters.retry import RetryPolicy, execute_with_retry
from tams.adapters.telegram_adapter import TelegramBotAdapter

__all__ = [
    "CloudflareR2Adapter",
    "DiscordWebhookAdapter",
    "RelayProviderAdapter",
    "RetryPolicy",
    "TelegramBotAdapter",
    "client_device_label",
    "execute_with_retry",
    "fetch_relay_admin_activity",
    "fetch_relay_destinations",
    "load_bundled_default_relay_url",
    "relay_admin_login",
    "report_relay_upload_metadata",
    "validate_relay_url",
]
