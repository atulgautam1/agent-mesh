"""Shared response shapes for the MCP servers.

Every tool returns exactly one model, never a union. Two reasons:

* MCP derives the tool's output schema from the annotation. A union is
  expressed as a wrapper object, which pushes the real payload down a level
  and makes the contract awkward for callers to read.
* A tool that signals failure by raising gives the agent a stack trace. A tool
  that returns ``ok=false`` with a reason and a hint gives it something it can
  act on, which is what the document and graph servers do for bad arguments.

Genuine faults (a corrupt index, an unwritable database) still raise - those
are not the agent's problem to recover from.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class ToolResult(BaseModel):
    """Base for tool responses. ``ok=False`` means the request was rejected."""

    ok: bool = True
    error: str | None = Field(default=None, description="Machine-readable failure code")
    reason: str | None = Field(default=None, description="Why the request was rejected")
    hint: str | None = Field(default=None, description="What the caller should do instead")

    @classmethod
    def failure(cls, error: str, reason: str, hint: str = "", **kwargs):
        return cls(ok=False, error=error, reason=reason, hint=hint or None, **kwargs)


class GuardrailNote(BaseModel):
    """What the injection screener found in the text being returned."""

    screened: bool = True
    verdict: str = "clean"
    score: float = 0.0
    rules: list[str] = Field(default_factory=list)
    sanitised: bool = False
