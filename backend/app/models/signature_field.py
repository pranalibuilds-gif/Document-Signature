"""Signature-field placement database model."""

from __future__ import annotations

import uuid
import enum
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Enum, Float, ForeignKey, JSON, String, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.core.database import Base


class FieldType(str, enum.Enum):
    SIGNATURE = "SIGNATURE"
    INITIALS = "INITIALS"
    DATE_SIGNED = "DATE_SIGNED"
    FULL_NAME = "FULL_NAME"
    EMAIL = "EMAIL"
    TEXT = "TEXT"
    CHECKBOX = "CHECKBOX"


class SignatureField(Base):
    __tablename__ = "signature_fields"
    __table_args__ = (
        CheckConstraint("page_number >= 1", name="page_positive"),
        CheckConstraint("x_norm >= 0 AND x_norm <= 1", name="x_norm_bounds"),
        CheckConstraint("y_norm >= 0 AND y_norm <= 1", name="y_norm_bounds"),
        CheckConstraint("width_norm > 0 AND width_norm <= 1", name="width_norm_bounds"),
        CheckConstraint("height_norm > 0 AND height_norm <= 1", name="height_norm_bounds"),
        CheckConstraint("x_norm + width_norm <= 1", name="x_norm_extent"),
        CheckConstraint("y_norm + height_norm <= 1", name="y_norm_extent"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    recipient_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("document_recipients.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    field_type: Mapped[FieldType] = mapped_column(
        Enum(
            FieldType,
            name="field_type",
            native_enum=False,
            create_constraint=True,
            values_callable=lambda enum_class: [member.value for member in enum_class],
        ),
        nullable=False,
        default=FieldType.SIGNATURE,
        server_default=FieldType.SIGNATURE.value,
    )
    validation_config = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
    page_number: Mapped[int] = mapped_column(nullable=False)
    x_norm: Mapped[float] = mapped_column(Float, nullable=False)
    y_norm: Mapped[float] = mapped_column(Float, nullable=False)
    width_norm: Mapped[float] = mapped_column(Float, nullable=False)
    height_norm: Mapped[float] = mapped_column(Float, nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False, default="Signature", server_default="Signature")
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    document: Mapped[Document] = relationship(back_populates="signature_fields")
    recipient: Mapped[DocumentRecipient | None] = relationship(
        back_populates="signature_fields"
    )


from app.models.document_recipient import DocumentRecipient
from app.models.document import Document
