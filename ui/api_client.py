"""Thin HTTP client for the Streamlit app.

All business logic lives behind the API. This module only translates method
calls into requests and surfaces errors in a form the UI can display, so the
demo interface stays a view over the same API an external integrator would
use.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

import httpx

DEFAULT_BASE_URL = os.environ.get("AGENTMESH_API_BASE_URL", "http://127.0.0.1:8000")


@dataclass
class ApiError(Exception):
    status: int
    error: str
    message: str
    detail: dict[str, Any]

    def __str__(self) -> str:
        return f"{self.message} ({self.error})"


class AgentMeshClient:
    def __init__(self, base_url: str = DEFAULT_BASE_URL, timeout: float = 180.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, **kwargs) -> Any:
        try:
            with httpx.Client(base_url=self.base_url, timeout=self.timeout) as client:
                response = client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise ApiError(0, "unreachable", f"Cannot reach the API at {self.base_url}", {}) from exc

        if response.status_code >= 400:
            try:
                body = response.json()
            except ValueError:
                body = {}
            raise ApiError(
                response.status_code,
                body.get("error", f"http_{response.status_code}"),
                body.get("message", response.text[:200]),
                body.get("detail", {}),
            )
        return response.json() if response.content else None

    # -- reads --------------------------------------------------------------

    def health(self) -> dict:
        return self._request("GET", "/health")

    def stats(self) -> dict:
        return self._request("GET", "/api/v1/reviews/stats")

    def list_reviews(self, status: str | None = None, limit: int = 50) -> list[dict]:
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        return self._request("GET", "/api/v1/reviews", params=params)

    def get_review(self, review_id: str) -> dict:
        return self._request("GET", f"/api/v1/reviews/{review_id}")

    def review_audit(self, review_id: str) -> list[dict]:
        return self._request("GET", f"/api/v1/reviews/{review_id}/audit")

    def pending_approvals(self) -> list[dict]:
        return self._request("GET", "/api/v1/reviews/pending-approvals")

    def list_tickets(self, query: str | None = None, severity: str | None = None) -> dict:
        params: dict[str, Any] = {"limit": 100}
        if query:
            params["q"] = query
        if severity:
            params["severity"] = severity
        return self._request("GET", "/api/v1/tickets", params=params)

    def get_ticket(self, ticket_id: str) -> dict:
        return self._request("GET", f"/api/v1/tickets/{ticket_id}")

    def tool_permissions(self) -> dict:
        return self._request("GET", "/api/v1/tool-permissions")

    # -- writes --------------------------------------------------------------

    def submit_text(
        self,
        *,
        document_id: str,
        document_text: str,
        document_title: str = "",
        instructions: str = "",
        requested_by: str = "unknown",
    ) -> dict:
        return self._request(
            "POST",
            "/api/v1/reviews",
            json={
                "document_id": document_id,
                "document_text": document_text,
                "document_title": document_title,
                "instructions": instructions,
                "requested_by": requested_by,
            },
        )

    def submit_file(
        self,
        *,
        filename: str,
        content: bytes,
        content_type: str,
        instructions: str = "",
        document_id: str = "",
        requested_by: str = "unknown",
    ) -> dict:
        return self._request(
            "POST",
            "/api/v1/reviews/upload",
            files={"file": (filename, content, content_type)},
            data={
                "instructions": instructions,
                "document_id": document_id,
                "requested_by": requested_by,
            },
        )

    def approve(self, review_id: str, approved_by: str, note: str = "") -> dict:
        return self._request(
            "POST",
            f"/api/v1/reviews/{review_id}/approve",
            json={"approved_by": approved_by, "note": note},
        )

    def reject(self, review_id: str, rejected_by: str, reason: str) -> dict:
        return self._request(
            "POST",
            f"/api/v1/reviews/{review_id}/reject",
            json={"rejected_by": rejected_by, "reason": reason},
        )
