"""Pydantic schemas for document verification responses."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from app.models.document import DocumentStatus


SHA256_PATTERN = re.compile(r"^[0-9a-fA-F]{64}$")


class VerifyHashRequest(BaseModel):
    sha256: str = Field(min_length=64, max_length=64)

    @field_validator("sha256")
    @classmethod
    def validate_sha256(cls, value: str) -> str:
        if not SHA256_PATTERN.fullmatch(value):
            raise ValueError("SHA-256 digest must be exactly 64 hexadecimal characters")
        return value.lower()


class VerifyResponse(BaseModel):
    matched: bool
    match_type: Literal["signed_bundle", "pre_certificate", "none"]
    status: DocumentStatus | None = None
    completed_at: datetime | None = None
    verification_note: str
