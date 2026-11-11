"""Bounded retry with exponential backoff.

Only transient failures are retried: timeouts, rate limits, 5xx. A 400 from a
provider means the request is wrong and retrying it just burns quota, so those
surface immediately.
"""

from __future__ import annotations

import asyncio
import contextlib
import random
from collections.abc import Awaitable, Callable
from typing import TypeVar

from agentmesh.errors import ProviderError, ProviderTimeout
from agentmesh.observability import get_logger

log = get_logger(__name__)

T = TypeVar("T")

BASE_DELAY_SECONDS = 0.5
MAX_DELAY_SECONDS = 8.0


def backoff_delay(attempt: int, *, jitter: bool = True) -> float:
    """Delay before ``attempt`` (1-based). Full jitter, capped."""
    raw = min(BASE_DELAY_SECONDS * (2 ** (attempt - 1)), MAX_DELAY_SECONDS)
    return random.uniform(0, raw) if jitter else raw


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, ProviderTimeout | asyncio.TimeoutError):
        return True
    if isinstance(exc, ProviderError):
        return bool(exc.detail.get("retryable"))
    return False


async def with_retries(
    operation: Callable[[], Awaitable[T]],
    *,
    max_attempts: int = 3,
    label: str = "operation",
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> T:
    """Run ``operation`` up to ``max_attempts`` times.

    ``sleep`` is injectable so tests do not actually wait.
    """
    attempts = max(1, max_attempts)
    last: BaseException | None = None

    for attempt in range(1, attempts + 1):
        try:
            result = await operation()
        except Exception as exc:  # noqa: BLE001 - classified below
            last = exc
            retryable = is_retryable(exc)
            log.warning(
                "retry.attempt_failed",
                label=label,
                attempt=attempt,
                max_attempts=attempts,
                error_type=type(exc).__name__,
                retryable=retryable,
            )
            if not retryable or attempt == attempts:
                raise
            await sleep(backoff_delay(attempt))
        else:
            if attempt > 1:
                log.info("retry.succeeded", label=label, attempts=attempt)
            if hasattr(result, "attempts"):
                # Frozen or slotted results simply keep their default count.
                with contextlib.suppress(AttributeError, TypeError):
                    result.attempts = attempt  # type: ignore[attr-defined]
            return result

    assert last is not None  # unreachable: loop either returns or raises
    raise last
