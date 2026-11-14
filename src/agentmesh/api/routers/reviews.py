"""Review endpoints, including the human approval pair."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status

from agentmesh.api.deps import get_service, settings_dep
from agentmesh.api.schemas import (
    ApprovalRequest,
    CreateReviewRequest,
    DashboardStats,
    DecisionResponse,
    ErrorResponse,
    PendingApproval,
    RejectionRequest,
    ReviewAccepted,
    ReviewDetail,
    ReviewSummary,
)
from agentmesh.api.service import ReviewService
from agentmesh.config import Settings
from agentmesh.errors import ValidationFailure
from agentmesh.models.common import ReviewStatus
from agentmesh.observability import get_logger

log = get_logger(__name__)

router = APIRouter(prefix="/api/v1/reviews", tags=["reviews"])

COMMON_ERRORS: dict[int | str, dict[str, Any]] = {
    404: {"model": ErrorResponse, "description": "Review not found"},
    409: {"model": ErrorResponse, "description": "Review is not in a state that allows this"},
    422: {"model": ErrorResponse, "description": "Request failed validation"},
}


@router.post(
    "",
    response_model=ReviewAccepted,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a document for compliance review",
    responses={422: COMMON_ERRORS[422]},
)
async def create_review(
    request: CreateReviewRequest,
    service: ReviewService = Depends(get_service),
) -> ReviewAccepted:
    """Start a review from JSON.

    The workflow runs synchronously up to the human-approval interrupt, so the
    response already tells you whether a ticket is waiting for sign-off.
    """
    return await service.submit(request)


@router.post(
    "/upload",
    response_model=ReviewAccepted,
    status_code=status.HTTP_201_CREATED,
    summary="Submit a PDF or text document for review",
    responses={413: {"model": ErrorResponse}, 415: {"model": ErrorResponse}, 422: COMMON_ERRORS[422]},
)
async def create_review_from_upload(
    file: UploadFile = File(..., description="PDF, TXT or MD file"),
    instructions: str = Form("", max_length=4000),
    document_id: str = Form(""),
    requested_by: str = Form("unknown"),
    jurisdiction: str = Form("IN"),
    service: ReviewService = Depends(get_service),
    settings: Settings = Depends(settings_dep),
) -> ReviewAccepted:
    """Upload a document. Size and extension are checked before anything is read."""
    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in settings.allowed_upload_suffixes:
        raise ValidationFailure(
            f"Unsupported file type {suffix or '(none)'}",
            detail={
                "allowed": list(settings.allowed_upload_suffixes),
                "filename": file.filename,
            },
        )

    raw = await file.read(settings.max_upload_bytes + 1)
    if len(raw) > settings.max_upload_bytes:
        raise ValidationFailure(
            "Uploaded file exceeds the size limit",
            detail={
                "max_bytes": settings.max_upload_bytes,
                "filename": file.filename,
            },
        )

    text = _extract_text(raw, suffix, file.filename or "upload")
    if len(text.strip()) < 20:
        raise ValidationFailure(
            "No extractable text found in the uploaded file",
            detail={"filename": file.filename, "extracted_chars": len(text)},
        )

    return await service.submit(
        CreateReviewRequest(
            document_id=document_id.strip() or Path(file.filename or "upload").stem,
            document_title=file.filename or "",
            document_text=text,
            instructions=instructions,
            requested_by=requested_by,
            jurisdiction=jurisdiction,
        )
    )


@router.get(
    "/pending-approvals",
    response_model=list[PendingApproval],
    summary="Reviews waiting for a human decision",
)
async def pending_approvals(
    limit: int = Query(50, ge=1, le=200),
    service: ReviewService = Depends(get_service),
) -> list[PendingApproval]:
    """List reviews parked at the approval interrupt.

    Built from the checkpointer rather than the status column, so a stale row
    cannot make a review look approvable.
    """
    return await service.pending_approvals(limit=limit)


@router.get("/stats", response_model=DashboardStats, summary="Dashboard counters")
async def stats(service: ReviewService = Depends(get_service)) -> DashboardStats:
    return service.stats()


@router.get("", response_model=list[ReviewSummary], summary="List reviews")
async def list_reviews(
    status_filter: ReviewStatus | None = Query(None, alias="status"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    service: ReviewService = Depends(get_service),
) -> list[ReviewSummary]:
    return service.list_reviews(status=status_filter, limit=limit, offset=offset)


@router.get(
    "/{review_id}",
    response_model=ReviewDetail,
    summary="Get a review with its findings",
    responses={404: COMMON_ERRORS[404]},
)
async def get_review(
    review_id: str,
    service: ReviewService = Depends(get_service),
) -> ReviewDetail:
    return await service.get(review_id)


@router.get(
    "/{review_id}/audit",
    summary="Audit trail for one review",
    responses={404: COMMON_ERRORS[404]},
)
async def review_audit(
    review_id: str,
    limit: int = Query(200, ge=1, le=1000),
    service: ReviewService = Depends(get_service),
) -> list[dict]:
    service.reviews.require(review_id)
    return service.audit_trail(review_id=review_id, limit=limit)


@router.post(
    "/{review_id}/approve",
    response_model=DecisionResponse,
    summary="Approve a review and create its ticket",
    responses=COMMON_ERRORS,
)
async def approve_review(
    review_id: str,
    request: ApprovalRequest,
    service: ReviewService = Depends(get_service),
) -> DecisionResponse:
    """Approve the proposed ticket.

    This mints the signed approval grant and resumes the paused workflow. It
    is the only path by which a ticket can be created.
    """
    return await service.approve(review_id, request)


@router.post(
    "/{review_id}/reject",
    response_model=DecisionResponse,
    summary="Reject a review without creating a ticket",
    responses=COMMON_ERRORS,
)
async def reject_review(
    review_id: str,
    request: RejectionRequest,
    service: ReviewService = Depends(get_service),
) -> DecisionResponse:
    """Reject the proposal. No grant is minted, so no ticket can be written."""
    return await service.reject(review_id, request)


def _extract_text(raw: bytes, suffix: str, filename: str) -> str:
    if suffix == ".pdf":
        return _extract_pdf(raw, filename)
    for encoding in ("utf-8", "utf-16", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise ValidationFailure(
        "Could not decode the uploaded text file",
        detail={"filename": filename},
    )


def _extract_pdf(raw: bytes, filename: str) -> str:
    import io

    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = [(page.extract_text() or "") for page in reader.pages]
    except (PdfReadError, ValueError, OSError) as exc:
        raise ValidationFailure(
            "The uploaded PDF could not be read",
            detail={"filename": filename, "error": type(exc).__name__},
        ) from exc

    text = "\n\n".join(p for p in pages if p.strip())
    if not text.strip():
        raise ValidationFailure(
            "The PDF contains no extractable text (it may be a scan)",
            detail={"filename": filename, "pages": len(pages)},
        )
    return text
