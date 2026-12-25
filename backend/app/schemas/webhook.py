"""Pydantic schemas for webhook configuration."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator

from app.models.webhook import WebhookDeliveryStatus


class WebhookEndpointCreate(BaseModel):
    url: HttpUrl
    signing_secret: str = Field(min_length=16, max_length=255)
    events: list[str] = Field(min_length=1, max_length=20)
    is_active: bool = True


class WebhookEndpointPatch(BaseModel):
    url: HttpUrl | None = None
    signing_secret: str | None = Field(default=None, min_length=16, max_length=255)
    events: list[str] | None = Field(default=None, min_length=1, max_length=20)
    is_active: bool | None = None


class WebhookEndpointResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    url: str
    signing_secret: str
    events: list[str]
    is_active: bool
    created_at: datetime
    updated_at: datetime


class WebhookDeliveryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    endpoint_id: uuid.UUID
    event_type: str
    document_id: uuid.UUID | None
    payload_json: dict[str, Any]
    status: WebhookDeliveryStatus
    attempt_count: int
    max_attempts: int
    last_status_code: int | None
    last_error: str | None
    next_retry_at: datetime | None
    delivered_at: datetime | None
    created_at: datetime
