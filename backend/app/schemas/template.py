"""Pydantic schemas for reusable document templates."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator, model_validator

from app.models.document import RoutingMode
from app.models.signature_field import FieldType


class TemplateRoleInput(BaseModel):
    role_name: str = Field(min_length=1, max_length=120)
    signing_order: int = Field(default=1, ge=1)

    @field_validator("role_name", mode="before")
    @classmethod
    def strip_role_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class TemplateRoleResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    template_id: uuid.UUID
    role_name: str
    signing_order: int


class TemplateFieldInput(BaseModel):
    role_name: str | None = Field(default=None, min_length=1, max_length=120)
    role_id: uuid.UUID | None = None
    field_type: FieldType = FieldType.SIGNATURE
    page_number: int = Field(ge=1)
    x_norm: float = Field(ge=0, lt=1)
    y_norm: float = Field(ge=0, lt=1)
    width_norm: float = Field(gt=0, le=1)
    height_norm: float = Field(gt=0, le=1)
    label: str = Field(min_length=1, max_length=120)
    required: bool = True
    validation_config: dict[str, Any] | None = None

    @field_validator("role_name", mode="before")
    @classmethod
    def strip_role_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_bounds_and_role(self) -> "TemplateFieldInput":
        if self.x_norm + self.width_norm > 1:
            raise ValueError("x_norm + width_norm must be <= 1")
        if self.y_norm + self.height_norm > 1:
            raise ValueError("y_norm + height_norm must be <= 1")
        if (self.role_name is None) == (self.role_id is None):
            raise ValueError("Provide exactly one of role_name or role_id")
        return self


class TemplateFieldResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    template_id: uuid.UUID
    role_id: uuid.UUID
    field_type: FieldType
    page_number: int
    x_norm: float
    y_norm: float
    width_norm: float
    height_norm: float
    label: str
    required: bool
    validation_config: dict[str, Any] | None


class TemplateResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    original_filename: str
    sha256: str
    page_count: int
    routing_mode: RoutingMode
    roles: list[TemplateRoleResponse]
    fields: list[TemplateFieldResponse]
    created_at: datetime
    updated_at: datetime


class TemplateRolesSaveRequest(BaseModel):
    roles: list[TemplateRoleInput] = Field(min_length=1, max_length=20)

    @model_validator(mode="after")
    def validate_roles(self) -> "TemplateRolesSaveRequest":
        names = [role.role_name for role in self.roles]
        if len(set(names)) != len(names):
            raise ValueError("Role names must be unique")
        return self


class TemplateFieldsSaveRequest(BaseModel):
    fields: list[TemplateFieldInput] = Field(min_length=0, max_length=50)


class RoleAssignmentInput(BaseModel):
    role_name: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=255)
    email: EmailStr

    @field_validator("role_name", "name", mode="before")
    @classmethod
    def strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("email", mode="before")
    @classmethod
    def normalize_email(cls, value: object) -> object:
        return value.strip().lower() if isinstance(value, str) else value


class CreateEnvelopeFromTemplateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=255)
    role_assignments: list[RoleAssignmentInput] = Field(min_length=1, max_length=20)
    dispatch: bool = False
