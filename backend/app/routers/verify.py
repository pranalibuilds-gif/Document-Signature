"""Public document-integrity verification API routes."""

from __future__ import annotations

import hashlib

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import Document, DocumentStatus
from app.routers.documents import _read_bounded_upload
from app.schemas.verify import VerifyHashRequest, VerifyResponse
from app.core.config import settings
from app.core.rate_limit import rate_limit_dependency

router = APIRouter(prefix="/public/verify", tags=["public verification"])
verify_rate_limit = rate_limit_dependency(
    "public-verify",
    settings.public_rate_limit if settings.rate_limit_enabled and settings.environment != "test" else 0,
    settings.public_rate_limit_window_seconds,
)

VERIFICATION_NOTE = (
    "This result verifies SHA-256 integrity against a completed Papertrail record; "
    "it does not verify legal identity or certificate-backed PAdES signing."
)


def _verify_digest(db: Session, digest: str) -> VerifyResponse:
    # Public matches expose only status-level results, never document metadata.
    signed_document = db.scalar(
        select(Document).where(
            Document.signed_sha256 == digest,
            Document.status == DocumentStatus.SIGNED,
        )
    )
    if signed_document is not None:
        return VerifyResponse(
            matched=True,
            match_type="signed_bundle",
            status=signed_document.status,
            completed_at=signed_document.completed_at,
            verification_note=VERIFICATION_NOTE,
        )

    pre_certificate_document = db.scalar(
        select(Document).where(
            Document.pre_certificate_sha256 == digest,
            Document.status == DocumentStatus.SIGNED,
        )
    )
    if pre_certificate_document is not None:
        return VerifyResponse(
            matched=True,
            match_type="pre_certificate",
            status=pre_certificate_document.status,
            completed_at=pre_certificate_document.completed_at,
            verification_note=VERIFICATION_NOTE,
        )

    return VerifyResponse(
        matched=False,
        match_type="none",
        status=None,
        completed_at=None,
        verification_note=VERIFICATION_NOTE,
    )


@router.post("", response_model=VerifyResponse)
def verify_hash(payload: VerifyHashRequest, db: Session = Depends(get_db), _rate_limit: None = Depends(verify_rate_limit)) -> VerifyResponse:
    return _verify_digest(db, payload.sha256)


@router.post("/file", response_model=VerifyResponse)
async def verify_file(file: UploadFile = File(...), db: Session = Depends(get_db), _rate_limit: None = Depends(verify_rate_limit)) -> VerifyResponse:
    pdf_bytes, _ = await _read_bounded_upload(file)
    if not pdf_bytes.startswith(b"%PDF-"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Uploaded file is not a PDF",
        )
    # Hash the bounded upload in memory without persisting or exposing its contents.
    return _verify_digest(db, hashlib.sha256(pdf_bytes).hexdigest())
