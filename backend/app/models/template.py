"""Reusable document-template database model."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, Enum, Float, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import Uuid

from app.core.database import Base
from app.models.document import RoutingMode
from app.models.signature_field import FieldType


class Template(Base):
    __tablename__ = "templates"

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    original_filename: Mapped[str] = mapped_column(String(255), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    page_count: Mapped[int] = mapped_column(Integer, nullable=False)
    routing_mode: Mapped[RoutingMode] = mapped_column(
        Enum(RoutingMode, name="routing_mode", native_enum=False, create_constraint=False, values_callable=lambda enum_class: [member.value for member in enum_class]),
        nullable=False,
        default=RoutingMode.PARALLEL,
        server_default=RoutingMode.PARALLEL.value,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class TemplateRole(Base):
    __tablename__ = "template_roles"
    __table_args__ = (
        UniqueConstraint("template_id", "role_name", name="uq_template_roles_template_role"),
        CheckConstraint("signing_order >= 1", name="template_role_signing_order_positive"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    template_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("templates.id", ondelete="CASCADE"), nullable=False, index=True)
    role_name: Mapped[str] = mapped_column(String(120), nullable=False)
    signing_order: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")


class TemplateField(Base):
    __tablename__ = "template_fields"
    __table_args__ = (
        CheckConstraint("page_number >= 1", name="template_field_page_positive"),
        CheckConstraint("x_norm >= 0 AND x_norm <= 1", name="template_field_x_norm_bounds"),
        CheckConstraint("y_norm >= 0 AND y_norm <= 1", name="template_field_y_norm_bounds"),
        CheckConstraint("width_norm > 0 AND width_norm <= 1", name="template_field_width_norm_bounds"),
        CheckConstraint("height_norm > 0 AND height_norm <= 1", name="template_field_height_norm_bounds"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    template_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("templates.id", ondelete="CASCADE"), nullable=False, index=True)
    role_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), ForeignKey("template_roles.id", ondelete="CASCADE"), nullable=False)
    field_type: Mapped[FieldType] = mapped_column(
        Enum(FieldType, name="field_type", native_enum=False, create_constraint=False, values_callable=lambda enum_class: [member.value for member in enum_class]),
        nullable=False,
        default=FieldType.SIGNATURE,
        server_default=FieldType.SIGNATURE.value,
    )
    page_number: Mapped[int] = mapped_column(Integer, nullable=False)
    x_norm = mapped_column(Float, nullable=False)
    y_norm = mapped_column(Float, nullable=False)
    width_norm = mapped_column(Float, nullable=False)
    height_norm = mapped_column(Float, nullable=False)
    label: Mapped[str] = mapped_column(String(120), nullable=False)
    required: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    validation_config = mapped_column(JSON().with_variant(JSONB(), "postgresql"), nullable=True)
