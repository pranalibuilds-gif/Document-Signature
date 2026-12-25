"""Pydantic schemas for recipients, routing, and dispatch."""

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
from app.models.document_recipient import RecipientStatus
from app.models.signing_token import DeliveryStatus


class RecipientInput(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    email: EmailStr
    signing_order: int = Field(default=1, ge=1)

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value


class RecipientResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    document_id: uuid.UUID
    name: str
    email: EmailStr
    signing_order: int
    status: RecipientStatus
    decline_reason: str | None
    signed_at: datetime | None
    created_at: datetime


class RecipientsSaveRequest(BaseModel):
    routing_mode: RoutingMode = RoutingMode.PARALLEL
    recipients: list[RecipientInput] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def ensure_unique_emails_and_valid_order(self) -> RecipientsSaveRequest:
        emails = [str(recipient.email).lower() for recipient in self.recipients]
        if len(set(emails)) != len(emails):
            raise ValueError("Recipient emails must be unique within a document")
        if self.routing_mode == RoutingMode.SEQUENTIAL:
            orders = [recipient.signing_order for recipient in self.recipients]
            if sorted(orders) != list(range(1, len(self.recipients) + 1)):
                raise ValueError(
                    "Sequential signing orders must be a unique, gap-free sequence from 1 to N"
                )
        return self


class RecipientDispatchResult(BaseModel):
    recipient_id: uuid.UUID
    recipient_name: str
    recipient_email: EmailStr
    signing_order: int
    status: RecipientStatus
    delivery_status: DeliveryStatus
    last_delivery_error: str | None
    expires_at: datetime
    signing_url: str


class MultiSendResponse(BaseModel):
    document_id: uuid.UUID
    status: DocumentStatus
    routing_mode: RoutingMode
    dispatched_recipients: list[RecipientDispatchResult]


class VoidDocumentRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=1000)

    @field_validator("reason", mode="before")
    @classmethod
    def strip_reason(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value


class VoidDocumentResponse(BaseModel):
    document_id: uuid.UUID
    status: DocumentStatus
    reason: str | None


class ReissueRecipientRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    email: EmailStr | None = None

    @field_validator("name", mode="before")
    @classmethod
    def strip_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value


class ReminderResponse(BaseModel):
    document_id: uuid.UUID
    status: DocumentStatus
    dispatched_recipients: list[RecipientDispatchResult]
