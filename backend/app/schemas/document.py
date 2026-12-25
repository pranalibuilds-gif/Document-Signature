"""Pydantic schemas for document records and self-signing."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from app.models.document import DocumentStatus, RoutingMode
from app.schemas.signing import SignatureSubmission


class DocumentResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str
    original_filename: str
    original_sha256: str
    signed_sha256: str | None
    pre_certificate_sha256: str | None
    routing_mode: RoutingMode
    is_self_signed: bool
    page_count: int
    file_size_bytes: int
    status: DocumentStatus
    rejection_reason: str | None
    completed_at: datetime | None
    created_at: datetime
    updated_at: datetime


class SelfSignRequest(BaseModel):
    signatures: list[SignatureSubmission] = Field(min_length=1, max_length=50)


class SelfSignResponse(BaseModel):
    document_id: uuid.UUID
    status: DocumentStatus
    pre_certificate_sha256: str
    signed_sha256: str
    file_url: str
    completed_at: datetime
