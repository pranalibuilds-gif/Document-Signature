"""Submitted field-value database model."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, Enum, ForeignKey, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base
from app.models.signature_field import FieldType


class FieldSubmission(Base):
    __tablename__ = "field_submissions"
    __table_args__ = (
        UniqueConstraint("field_id", name="uq_field_submissions_field"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("documents.id", ondelete="CASCADE"), nullable=False, index=True)
    field_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("signature_fields.id", ondelete="CASCADE"), nullable=False)
    recipient_id: Mapped[uuid.UUID | None] = mapped_column(Uuid(as_uuid=True), ForeignKey("document_recipients.id", ondelete="SET NULL"), nullable=True)
    field_type: Mapped[FieldType] = mapped_column(
        Enum(FieldType, name="field_type", native_enum=False, create_constraint=False, values_callable=lambda enum_class: [member.value for member in enum_class]),
        nullable=False,
    )
    value_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    value_bool: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
