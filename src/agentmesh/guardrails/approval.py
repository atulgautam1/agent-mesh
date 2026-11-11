"""Approval grants: the thing that makes human sign-off unforgeable.

When a human calls the approve endpoint, the API mints an
:class:`~agentmesh.models.tickets.ApprovalGrant` and signs it with
``AGENTMESH_APPROVAL_SIGNING_KEY``. The ticketing MCP server verifies the
signature before it writes anything.

Why a signature rather than a boolean in the graph state:

* The graph state is partly populated from model output. A flag there can be
  set by anything that can write state.
* The signing key is read from the environment by the API process and the
  ticketing server. It is never placed in a prompt, a tool argument the model
  controls, or a log line. A model can emit a plausible-looking grant JSON
  blob, but not a valid MAC.
* The nonce is recorded on the ticket, and the ticketing server rejects a
  nonce it has already seen, so a replayed grant cannot create a second
  ticket for the same approval.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

from agentmesh.config import get_settings
from agentmesh.errors import SecurityViolation
from agentmesh.models.tickets import ApprovalGrant
from agentmesh.observability import get_logger

log = get_logger(__name__)

_GRANT_VERSION = "v1"


def _signing_key() -> bytes:
    return get_settings().approval_signing_key.get_secret_value().encode("utf-8")


def _payload(review_id: str, nonce: str, approved_by: str, issued_at: str, expires_at: str) -> bytes:
    # Field separator cannot appear in any field, so the payload is unambiguous.
    return "\x1f".join(
        [_GRANT_VERSION, review_id, nonce, approved_by, issued_at, expires_at]
    ).encode("utf-8")


def _sign(payload: bytes) -> str:
    return hmac.new(_signing_key(), payload, hashlib.sha256).hexdigest()


def issue_grant(review_id: str, approved_by: str, *, ttl_seconds: int | None = None) -> ApprovalGrant:
    """Mint a signed grant. Only ever called from the human approval endpoint."""
    settings = get_settings()
    ttl = ttl_seconds if ttl_seconds is not None else settings.approval_grant_ttl_seconds
    issued = datetime.now(UTC)
    expires = issued + timedelta(seconds=ttl)
    nonce = secrets.token_urlsafe(18)

    signature = _sign(
        _payload(review_id, nonce, approved_by, issued.isoformat(), expires.isoformat())
    )
    log.info("approval.grant.issued", review_id=review_id, nonce=nonce, approved_by=approved_by)
    return ApprovalGrant(
        review_id=review_id,
        nonce=nonce,
        approved_by=approved_by,
        issued_at=issued,
        expires_at=expires,
        signature=signature,
    )


def verify_grant(grant: ApprovalGrant, *, expected_review_id: str) -> None:
    """Raise :class:`SecurityViolation` unless the grant is valid for this review.

    Checks, in order: signature, review binding, expiry. Replay (nonce reuse)
    is checked by the ticket repository, which is the only component that
    knows which nonces have already been spent.
    """
    expected_sig = _sign(
        _payload(
            grant.review_id,
            grant.nonce,
            grant.approved_by,
            grant.issued_at.isoformat(),
            grant.expires_at.isoformat(),
        )
    )
    if not hmac.compare_digest(expected_sig, grant.signature):
        log.error(
            "approval.grant.bad_signature",
            review_id=expected_review_id,
            claimed_review_id=grant.review_id,
            nonce=grant.nonce,
        )
        raise SecurityViolation(
            "Approval grant signature is not valid",
            detail={"review_id": expected_review_id, "reason": "bad_signature"},
        )

    if grant.review_id != expected_review_id:
        log.error(
            "approval.grant.review_mismatch",
            review_id=expected_review_id,
            claimed_review_id=grant.review_id,
        )
        raise SecurityViolation(
            "Approval grant was issued for a different review",
            detail={
                "review_id": expected_review_id,
                "grant_review_id": grant.review_id,
                "reason": "review_mismatch",
            },
        )

    if grant.expires_at <= datetime.now(UTC):
        log.warning("approval.grant.expired", review_id=expected_review_id, nonce=grant.nonce)
        raise SecurityViolation(
            "Approval grant has expired",
            detail={"review_id": expected_review_id, "reason": "expired"},
        )

    log.info("approval.grant.verified", review_id=expected_review_id, nonce=grant.nonce)
