"""Pydantic schemas for signature-field placement and sending."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    field_validator,
    model_validator,
)

from app.models.document import DocumentStatus, RoutingMode
from app.models.signing_token import DeliveryStatus
from app.models.signature_field import FieldType
from app.schemas.recipient import RecipientInput


class SignatureFieldInput(BaseModel):
    recipient_id: uuid.UUID | None = None
    field_type: FieldType = FieldType.SIGNATURE
    validation_config: dict[str, object] | None = None
    page_number: int = Field(ge=1)
    x_norm: float = Field(ge=0.0, lt=1.0)
    y_norm: float = Field(ge=0.0, lt=1.0)
    width_norm: float = Field(gt=0.0, le=1.0)
    height_norm: float = Field(gt=0.0, le=1.0)
    label: str = Field(default="Signature", min_length=1, max_length=120)
    required: bool = True

    @field_validator("label", mode="before")
    @classmethod
    def strip_label(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def ensure_bounds_fit_page(self) -> SignatureFieldInput:
        if self.x_norm + self.width_norm > 1.0:
            raise ValueError("Signature field exceeds the page's right edge")
        if self.y_norm + self.height_norm > 1.0:
            raise ValueError("Signature field exceeds the page's bottom edge")
        return self


class SignatureFieldSaveRequest(BaseModel):
    fields: list[SignatureFieldInput] = Field(min_length=1, max_length=50)


class SignatureFieldResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID
    recipient_id: uuid.UUID | None
    field_type: FieldType = FieldType.SIGNATURE
    validation_config: dict[str, object] | None = None
    page_number: int
    x_norm: float
    y_norm: float
    width_norm: float
    height_norm: float
    label: str
    required: bool
    created_at: datetime


class SendDocumentRequest(BaseModel):
    recipient_name: str | None = Field(default=None, min_length=1, max_length=120)
    recipient_email: EmailStr | None = None
    recipients: list[RecipientInput] | None = Field(
        default=None, min_length=1, max_length=20
    )
    routing_mode: RoutingMode | None = None

    @field_validator("recipient_name", mode="before")
    @classmethod
    def strip_recipient_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("recipient_email", mode="before")
    @classmethod
    def normalize_recipient_email(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value

    @model_validator(mode="after")
    def require_legacy_recipient_pair(self) -> SendDocumentRequest:
        if (self.recipient_name is None) != (self.recipient_email is None):
            raise ValueError("recipient_name and recipient_email must be provided together")
        if self.recipients is not None:
            emails = [str(recipient.email).lower() for recipient in self.recipients]
            if len(set(emails)) != len(emails):
                raise ValueError("Recipient emails must be unique within a document")
        return self


class SendDocumentResponse(BaseModel):
    document_id: uuid.UUID
    status: DocumentStatus
    recipient_name: str
    recipient_email: EmailStr
    delivery_status: DeliveryStatus
    last_delivery_error: str | None
    expires_at: datetime
    signing_url: str
