"""Provider adapters for TAMS Phase 4+ (including optional Backend Relay)."""

from tams.adapters.discord_adapter import DiscordWebhookAdapter
from tams.adapters.r2_s3_adapter import CloudflareR2Adapter
from tams.adapters.relay_adapter import (
    RelayProviderAdapter,
    fetch_relay_destinations,
    load_bundled_default_relay_url,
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
    "execute_with_retry",
    "fetch_relay_destinations",
    "load_bundled_default_relay_url",
    "validate_relay_url",
]
