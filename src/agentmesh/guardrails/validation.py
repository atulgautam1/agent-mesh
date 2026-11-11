"""Turning model output into validated objects.

Models return JSON that is *nearly* right often enough that a bare
``model_validate_json`` throws away usable work: fenced code blocks, a leading
sentence, trailing commentary. :func:`parse_model_json` strips those
mechanically. What it does not do is guess at missing fields or coerce a
wrong-shaped payload into the schema - if the content is wrong, the caller
gets a :class:`ValidationFailure` and decides whether to retry or fail the
review.
"""

from __future__ import annotations

import json
import re
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from agentmesh.errors import ValidationFailure
from agentmesh.observability import get_logger

log = get_logger(__name__)

T = TypeVar("T", bound=BaseModel)

_FENCE = re.compile(r"```(?:json|JSON)?\s*(.*?)```", re.DOTALL)


def extract_json_block(raw: str) -> str:
    """Pull the JSON object out of a model response.

    Handles three common shapes: a bare object, an object inside a fenced code
    block, and an object preceded or followed by prose.
    """
    text = raw.strip()
    if not text:
        raise ValidationFailure("Model returned an empty response")

    fenced = _FENCE.search(text)
    if fenced:
        text = fenced.group(1).strip()

    if text.startswith(("{", "[")):
        return text

    # Fall back to the outermost brace pair.
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1 or end <= start:
        raise ValidationFailure(
            "Model response contained no JSON object",
            detail={"response_chars": len(raw)},
        )
    return text[start : end + 1]


def parse_model_json(raw: str, schema: type[T], *, context: str = "") -> T:
    """Parse and validate, with errors that say which field was wrong."""
    block = extract_json_block(raw)

    try:
        data = json.loads(block)
    except json.JSONDecodeError as exc:
        log.warning("validation.json_decode_failed", context=context, error=str(exc)[:200])
        raise ValidationFailure(
            "Model response was not valid JSON",
            detail={"context": context, "position": exc.pos},
        ) from exc

    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        issues = summarise_errors(exc)
        log.warning(
            "validation.schema_failed",
            context=context,
            schema=schema.__name__,
            issues=issues[:6],
        )
        raise ValidationFailure(
            f"Model output did not match {schema.__name__}",
            detail={"context": context, "issues": issues[:10]},
        ) from exc


def summarise_errors(exc: ValidationError) -> list[str]:
    """Compact, log-safe error list. Never echoes the offending value."""
    out: list[str] = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err["loc"]) or "<root>"
        out.append(f"{loc}: {err['msg']}")
    return out


def validate_or_fail(data: object, schema: type[T], *, context: str = "") -> T:
    """Validate an already-decoded payload (for example an A2A data part)."""
    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        issues = summarise_errors(exc)
        log.warning(
            "validation.schema_failed",
            context=context,
            schema=schema.__name__,
            issues=issues[:6],
        )
        raise ValidationFailure(
            f"Payload did not match {schema.__name__}",
            detail={"context": context, "issues": issues[:10]},
        ) from exc


def schema_hint(schema: type[BaseModel], *, drop: tuple[str, ...] = ()) -> str:
    """A trimmed JSON schema to paste into a prompt.

    Pydantic's full schema is verbose and burns tokens on ``title`` and
    ``description`` keys the model does not need.
    """
    raw = schema.model_json_schema()
    return json.dumps(_trim(raw, drop), separators=(",", ":"))


def _trim(node, drop: tuple[str, ...]):
    if isinstance(node, dict):
        return {
            k: _trim(v, drop)
            for k, v in node.items()
            if k not in {"title", "additionalProperties", *drop}
        }
    if isinstance(node, list):
        return [_trim(v, drop) for v in node]
    return node
