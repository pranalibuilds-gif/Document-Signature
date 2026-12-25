"""Pydantic schemas for bulk-send operations."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.models.bulk_send import BulkBatchStatus, BulkItemStatus


class BulkSendItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    row_number: int
    document_id: uuid.UUID | None
    recipient_summary_json: dict[str, Any]
    status: BulkItemStatus
    error_message: str | None
    created_at: datetime


class BulkSendBatchResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    template_id: uuid.UUID | None
    status: BulkBatchStatus
    total_rows: int
    succeeded_rows: int
    failed_rows: int
    created_at: datetime
    completed_at: datetime | None
    items: list[BulkSendItemResponse] = []
