"""Structured logging and lightweight timing helpers.

Two rules the rest of the codebase relies on:

1. Every log line carries whatever is bound in the context var set
   (``review_id``, ``correlation_id``, ``agent``), so a review can be traced
   end to end by grepping one id.
2. Nothing in here ever receives raw document text or PII. Callers pass
   lengths, hashes and counts. The ``redacted_preview`` helper exists for the
   rare case where a snippet genuinely helps debugging.
"""

from __future__ import annotations

import hashlib
import logging
import sys
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import structlog
from structlog.contextvars import bind_contextvars, clear_contextvars, merge_contextvars

_configured = False


def configure_logging(level: str = "INFO", fmt: str = "console") -> None:
    global _configured
    if _configured:
        return

    # stderr, not stdout: the MCP servers speak JSON-RPC over stdout, and a log
    # line written there corrupts the protocol stream.
    logging.basicConfig(
        format="%(message)s",
        level=getattr(logging, level.upper(), logging.INFO),
        stream=sys.stderr,
    )
    # uvicorn's access log is noisy and duplicates our request middleware
    logging.getLogger("uvicorn.access").setLevel(logging.WARNING)
    logging.getLogger("presidio-analyzer").setLevel(logging.ERROR)

    renderer: Any = (
        structlog.processors.JSONRenderer()
        if fmt == "json"
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    structlog.configure(
        processors=[
            merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(
            getattr(logging, level.upper(), logging.INFO)
        ),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )
    _configured = True


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    if not _configured:
        configure_logging()
    return structlog.get_logger(name)


def new_correlation_id() -> str:
    return uuid.uuid4().hex[:16]


@contextmanager
def log_context(**values: Any) -> Iterator[None]:
    """Bind values for the duration of a block, then restore."""
    tokens = bind_contextvars(**{k: v for k, v in values.items() if v is not None})
    try:
        yield
    finally:
        structlog.contextvars.reset_contextvars(**tokens)


def reset_log_context() -> None:
    clear_contextvars()


@contextmanager
def timed(logger: structlog.stdlib.BoundLogger, event: str, **fields: Any) -> Iterator[dict]:
    """Log ``event`` once with a latency_ms field attached.

    Yields a mutable dict so the caller can add outcome fields discovered
    during the block.
    """
    extra: dict[str, Any] = {}
    started = time.perf_counter()
    try:
        yield extra
    except Exception as exc:
        logger.warning(
            event,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            outcome="error",
            error_type=type(exc).__name__,
            **fields,
            **extra,
        )
        raise
    else:
        logger.info(
            event,
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            outcome="ok",
            **fields,
            **extra,
        )


def content_fingerprint(text: str) -> str:
    """Stable short hash, safe to log in place of the content itself."""
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()[:12]


def redacted_preview(text: str, limit: int = 80) -> str:
    """Only ever call this on text that has already been through PII redaction."""
    collapsed = " ".join(text.split())
    return collapsed[:limit] + ("..." if len(collapsed) > limit else "")
