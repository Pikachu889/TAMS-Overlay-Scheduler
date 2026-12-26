"""Bounded retry helper honoring provider retry_after and error retryability."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar

from tams.contracts import ProviderErrorCode, ProviderResult

T = TypeVar("T")

_NON_RETRYABLE_CODES: frozenset[ProviderErrorCode] = frozenset(
    {
        ProviderErrorCode.AUTH_ERROR,
        ProviderErrorCode.NOT_FOUND,
        ProviderErrorCode.PAYLOAD_TOO_LARGE,
        ProviderErrorCode.UNSUPPORTED,
        ProviderErrorCode.BAD_RESPONSE,
        ProviderErrorCode.CHECKSUM_MISMATCH,
    }
)


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Configuration for bounded async retries."""

    max_attempts: int = 4
    default_delay_s: float = 1.0
    max_delay_s: float = 30.0
    backoff_factor: float = 2.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("RetryPolicy.max_attempts must be >= 1.")
        if self.default_delay_s < 0:
            raise ValueError("RetryPolicy.default_delay_s must be >= 0.")
        if self.max_delay_s < self.default_delay_s:
            raise ValueError("RetryPolicy.max_delay_s must be >= default_delay_s.")


def is_retryable_result(result: ProviderResult[T]) -> bool:
    """Return True if a failed ``ProviderResult`` is safe to retry."""
    if result.ok:
        return False
    if result.is_rate_limited:
        return True
    if result.error is None:
        return False
    if result.error.code in _NON_RETRYABLE_CODES:
        return False
    return result.error.retryable


def compute_retry_delay(
    result: ProviderResult[T],
    attempt_number: int,
    policy: RetryPolicy,
) -> float:
    """Choose the sleep duration honoring provider ``retry_after`` first."""
    hint = result.retry_after
    if hint is not None and hint > 0:
        return min(hint, policy.max_delay_s)
    exp = policy.default_delay_s * (policy.backoff_factor ** max(0, attempt_number - 1))
    return min(exp, policy.max_delay_s)


async def execute_with_retry(
    operation: Callable[[], Awaitable[ProviderResult[T]]],
    *,
    policy: RetryPolicy | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> tuple[ProviderResult[T], int]:
    """Run ``operation`` with bounded retries and return ``(last_result, attempts)``."""
    cfg = policy or RetryPolicy()
    last_result: ProviderResult[T] | None = None
    for attempt in range(1, cfg.max_attempts + 1):
        result = await operation()
        last_result = result
        if result.ok or not is_retryable_result(result):
            return result, attempt
        if attempt < cfg.max_attempts:
            delay = compute_retry_delay(result, attempt, cfg)
            await sleep_fn(delay)
    assert last_result is not None
    return last_result, cfg.max_attempts
