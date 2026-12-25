"""Bulk-send campaign database models."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import DateTime, Enum, ForeignKey, Integer, JSON, Text, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base


class BulkBatchStatus(str, enum.Enum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    PARTIAL_FAILURE = "PARTIAL_FAILURE"
    FAILED = "FAILED"


class BulkItemStatus(str, enum.Enum):
    PENDING = "PENDING"
    DISPATCHED = "DISPATCHED"
    FAILED = "FAILED"


class BulkSendBatch(Base):
    __tablename__ = "bulk_send_batches"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    template_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("templates.id", ondelete="SET NULL"), nullable=True)
    status: Mapped[BulkBatchStatus] = mapped_column(
        Enum(BulkBatchStatus, name="bulk_batch_status", native_enum=False, create_constraint=True, values_callable=lambda enum_class: [member.value for member in enum_class]),
        nullable=False,
        default=BulkBatchStatus.PENDING,
        server_default=BulkBatchStatus.PENDING.value,
    )
    total_rows: Mapped[int] = mapped_column(Integer, nullable=False)
    succeeded_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    failed_rows: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class BulkSendItem(Base):
    __tablename__ = "bulk_send_items"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    batch_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("bulk_send_batches.id", ondelete="CASCADE"), nullable=False, index=True)
    row_number: Mapped[int] = mapped_column(Integer, nullable=False)
    document_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("documents.id", ondelete="SET NULL"), nullable=True)
    recipient_summary_json = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=False)
    status: Mapped[BulkItemStatus] = mapped_column(
        Enum(BulkItemStatus, name="bulk_item_status", native_enum=False, create_constraint=True, values_callable=lambda enum_class: [member.value for member in enum_class]),
        nullable=False,
        default=BulkItemStatus.PENDING,
        server_default=BulkItemStatus.PENDING.value,
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
