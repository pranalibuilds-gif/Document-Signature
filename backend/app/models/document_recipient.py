"""Recipient routing and delivery database models."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.types import Uuid

from app.core.database import Base


class RecipientStatus(str, enum.Enum):
    WAITING = "WAITING"
    PENDING = "PENDING"
    SIGNED = "SIGNED"
    DECLINED = "DECLINED"


class DocumentRecipient(Base):
    __tablename__ = "document_recipients"
    __table_args__ = (
        UniqueConstraint(
            "document_id",
            "email",
            name="uq_document_recipients_doc_email",
        ),
        CheckConstraint(
            "signing_order >= 1",
            name="signing_order_positive",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    document_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("documents.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str] = mapped_column(String(320), nullable=False)
    signing_order: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1"
    )
    status: Mapped[RecipientStatus] = mapped_column(
        Enum(
            RecipientStatus,
            name="recipient_status",
            native_enum=False,
            create_constraint=True,
            values_callable=lambda enum_class: [member.value for member in enum_class],
        ),
        nullable=False,
        default=RecipientStatus.WAITING,
        server_default=RecipientStatus.WAITING.value,
    )
    decline_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    signed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    document: Mapped[Document] = relationship(back_populates="recipients")
    signature_fields: Mapped[list[SignatureField]] = relationship(
        back_populates="recipient", cascade="all, delete-orphan"
    )
    signing_tokens: Mapped[list[SigningToken]] = relationship(
        back_populates="recipient", cascade="all, delete-orphan"
    )


from app.models.document import Document
from app.models.signature_field import SignatureField
from app.models.signing_token import SigningToken
