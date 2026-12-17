"""Add v3 templates, rich fields, and automation foundations.

Revision ID: 0003_v3_templates_fields_automation
Revises: 0002_v2_multi_signer_and_lifecycle
"""

from __future__ import annotations

from typing import Sequence

from alembic import context, op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "0003_v3_templates_fields_automation"
down_revision: str | None = "0002_v2_multi_signer_and_lifecycle"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

V2_STATUSES = ("DRAFT", "PENDING", "ACTION_REQUIRED", "SIGNED", "REJECTED", "VOIDED")
V3_STATUSES = V2_STATUSES + ("EXPIRED",)


def _json_type() -> sa.types.TypeEngine:
    return sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _status_check(statuses: tuple[str, ...]) -> str:
    return "status IN (" + ", ".join(f"'{status}'" for status in statuses) + ")"


def upgrade() -> None:
    dialect = context.get_context().dialect.name
    if dialect == "sqlite":
        with op.batch_alter_table("documents", recreate="always") as batch_op:
            batch_op.drop_constraint(op.f("ck_documents_document_status"), type_="check")
            batch_op.create_check_constraint("document_status", _status_check(V3_STATUSES))
        with op.batch_alter_table("signature_fields", recreate="always") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "field_type",
                    sa.Enum(
                        "SIGNATURE", "INITIALS", "DATE_SIGNED", "FULL_NAME", "EMAIL", "TEXT", "CHECKBOX",
                        name="field_type", native_enum=False, create_constraint=False,
                    ),
                    server_default="SIGNATURE",
                    nullable=False,
                )
            )
            batch_op.add_column(sa.Column("validation_config", _json_type(), nullable=True))
        with op.batch_alter_table("signing_tokens", recreate="always") as batch_op:
            batch_op.add_column(sa.Column("reminder_sent_at", sa.DateTime(timezone=True), nullable=True))
            batch_op.add_column(sa.Column("reminder_count", sa.Integer(), server_default="0", nullable=False))
    else:
        op.drop_constraint(op.f("ck_documents_document_status"), "documents", type_="check")
        op.create_check_constraint(op.f("ck_documents_document_status"), "documents", _status_check(V3_STATUSES))
        op.add_column(
            "signature_fields",
            sa.Column(
                "field_type",
                sa.Enum(
                    "SIGNATURE", "INITIALS", "DATE_SIGNED", "FULL_NAME", "EMAIL", "TEXT", "CHECKBOX",
                    name="field_type", native_enum=False, create_constraint=False,
                ),
                server_default="SIGNATURE",
                nullable=False,
            ),
        )
        op.add_column("signature_fields", sa.Column("validation_config", _json_type(), nullable=True))
        op.add_column("signing_tokens", sa.Column("reminder_sent_at", sa.DateTime(timezone=True), nullable=True))
        op.add_column("signing_tokens", sa.Column("reminder_count", sa.Integer(), server_default="0", nullable=False))

    op.create_table(
        "templates",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("owner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("original_filename", sa.String(255), nullable=False),
        sa.Column("storage_key", sa.String(512), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("page_count", sa.Integer(), nullable=False),
        sa.Column("routing_mode", sa.String(10), server_default="PARALLEL", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE", name="fk_templates_owner_id_users"),
        sa.CheckConstraint("routing_mode IN ('PARALLEL', 'SEQUENTIAL')", name="template_routing_mode"),
        sa.PrimaryKeyConstraint("id", name="pk_templates"),
    )
    op.create_index("ix_templates_owner_id", "templates", ["owner_id"])

    op.create_table(
        "template_roles",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("template_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("role_name", sa.String(120), nullable=False),
        sa.Column("signing_order", sa.Integer(), server_default="1", nullable=False),
        sa.CheckConstraint("signing_order >= 1", name="template_role_signing_order_positive"),
        sa.ForeignKeyConstraint(["template_id"], ["templates.id"], ondelete="CASCADE", name="fk_template_roles_template_id_templates"),
        sa.PrimaryKeyConstraint("id", name="pk_template_roles"),
        sa.UniqueConstraint("template_id", "role_name", name="uq_template_roles_template_role"),
    )
    op.create_index("ix_template_roles_template_id", "template_roles", ["template_id"])

    op.create_table(
        "template_fields",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("template_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("role_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("field_type", sa.Enum("SIGNATURE", "INITIALS", "DATE_SIGNED", "FULL_NAME", "EMAIL", "TEXT", "CHECKBOX", name="field_type", native_enum=False, create_constraint=False), server_default="SIGNATURE", nullable=False),
        sa.Column("page_number", sa.Integer(), nullable=False),
        sa.Column("x_norm", sa.Float(), nullable=False),
        sa.Column("y_norm", sa.Float(), nullable=False),
        sa.Column("width_norm", sa.Float(), nullable=False),
        sa.Column("height_norm", sa.Float(), nullable=False),
        sa.Column("label", sa.String(120), nullable=False),
        sa.Column("required", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("validation_config", _json_type(), nullable=True),
        sa.CheckConstraint("page_number >= 1", name="template_field_page_positive"),
        sa.CheckConstraint("x_norm >= 0 AND x_norm <= 1", name="template_field_x_norm_bounds"),
        sa.CheckConstraint("y_norm >= 0 AND y_norm <= 1", name="template_field_y_norm_bounds"),
        sa.CheckConstraint("width_norm > 0 AND width_norm <= 1", name="template_field_width_norm_bounds"),
        sa.CheckConstraint("height_norm > 0 AND height_norm <= 1", name="template_field_height_norm_bounds"),
        sa.ForeignKeyConstraint(["template_id"], ["templates.id"], ondelete="CASCADE", name="fk_template_fields_template_id_templates"),
        sa.ForeignKeyConstraint(["role_id"], ["template_roles.id"], ondelete="CASCADE", name="fk_template_fields_role_id_template_roles"),
        sa.PrimaryKeyConstraint("id", name="pk_template_fields"),
    )
    op.create_index("ix_template_fields_template_id", "template_fields", ["template_id"])

    op.create_table(
        "field_submissions",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("field_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("recipient_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("field_type", sa.Enum("SIGNATURE", "INITIALS", "DATE_SIGNED", "FULL_NAME", "EMAIL", "TEXT", "CHECKBOX", name="field_type", native_enum=False, create_constraint=False), nullable=False),
        sa.Column("value_text", sa.Text(), nullable=True),
        sa.Column("value_bool", sa.Boolean(), nullable=True),
        sa.Column("submitted_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="CASCADE", name="fk_field_submissions_document_id_documents"),
        sa.ForeignKeyConstraint(["field_id"], ["signature_fields.id"], ondelete="CASCADE", name="fk_field_submissions_field_id_signature_fields"),
        sa.ForeignKeyConstraint(["recipient_id"], ["document_recipients.id"], ondelete="SET NULL", name="fk_field_submissions_recipient_id_document_recipients"),
        sa.PrimaryKeyConstraint("id", name="pk_field_submissions"),
        sa.UniqueConstraint("field_id", name="uq_field_submissions_field"),
    )
    op.create_index("ix_field_submissions_document_id", "field_submissions", ["document_id"])

    op.create_table(
        "webhook_endpoints",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("owner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("signing_secret", sa.String(255), nullable=False),
        sa.Column("events", _json_type(), nullable=False),
        sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE", name="fk_webhook_endpoints_owner_id_users"),
        sa.PrimaryKeyConstraint("id", name="pk_webhook_endpoints"),
    )
    op.create_index("ix_webhook_endpoints_owner_id", "webhook_endpoints", ["owner_id"])

    op.create_table(
        "webhook_deliveries",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("endpoint_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("payload_json", _json_type(), nullable=False),
        sa.Column("status", sa.Enum("PENDING", "DELIVERED", "FAILED", "EXHAUSTED", name="webhook_delivery_status", native_enum=False, create_constraint=True), server_default="PENDING", nullable=False),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("max_attempts", sa.Integer(), server_default="5", nullable=False),
        sa.Column("last_status_code", sa.Integer(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["endpoint_id"], ["webhook_endpoints.id"], ondelete="CASCADE", name="fk_webhook_deliveries_endpoint_id_webhook_endpoints"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="SET NULL", name="fk_webhook_deliveries_document_id_documents"),
        sa.PrimaryKeyConstraint("id", name="pk_webhook_deliveries"),
    )
    op.create_index("ix_webhook_deliveries_endpoint_id", "webhook_deliveries", ["endpoint_id"])
    op.create_index("ix_webhook_deliveries_next_retry_at", "webhook_deliveries", ["next_retry_at"])

    op.create_table(
        "bulk_send_batches",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("owner_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("template_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("status", sa.Enum("PENDING", "PROCESSING", "COMPLETED", "PARTIAL_FAILURE", "FAILED", name="bulk_batch_status", native_enum=False, create_constraint=True), server_default="PENDING", nullable=False),
        sa.Column("total_rows", sa.Integer(), nullable=False),
        sa.Column("succeeded_rows", sa.Integer(), server_default="0", nullable=False),
        sa.Column("failed_rows", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE", name="fk_bulk_send_batches_owner_id_users"),
        sa.ForeignKeyConstraint(["template_id"], ["templates.id"], ondelete="SET NULL", name="fk_bulk_send_batches_template_id_templates"),
        sa.PrimaryKeyConstraint("id", name="pk_bulk_send_batches"),
    )
    op.create_index("ix_bulk_send_batches_owner_id", "bulk_send_batches", ["owner_id"])

    op.create_table(
        "bulk_send_items",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("batch_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("row_number", sa.Integer(), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=True),
        sa.Column("recipient_summary_json", _json_type(), nullable=False),
        sa.Column("status", sa.Enum("PENDING", "DISPATCHED", "FAILED", name="bulk_item_status", native_enum=False, create_constraint=True), server_default="PENDING", nullable=False),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["bulk_send_batches.id"], ondelete="CASCADE", name="fk_bulk_send_items_batch_id_bulk_send_batches"),
        sa.ForeignKeyConstraint(["document_id"], ["documents.id"], ondelete="SET NULL", name="fk_bulk_send_items_document_id_documents"),
        sa.PrimaryKeyConstraint("id", name="pk_bulk_send_items"),
    )
    op.create_index("ix_bulk_send_items_batch_id", "bulk_send_items", ["batch_id"])


def downgrade() -> None:
    dialect = context.get_context().dialect.name
    for table, index in (
        ("bulk_send_items", "ix_bulk_send_items_batch_id"),
        ("bulk_send_batches", "ix_bulk_send_batches_owner_id"),
        ("webhook_deliveries", "ix_webhook_deliveries_next_retry_at"),
        ("webhook_deliveries", "ix_webhook_deliveries_endpoint_id"),
        ("webhook_endpoints", "ix_webhook_endpoints_owner_id"),
        ("field_submissions", "ix_field_submissions_document_id"),
        ("template_fields", "ix_template_fields_template_id"),
        ("template_roles", "ix_template_roles_template_id"),
        ("templates", "ix_templates_owner_id"),
    ):
        op.drop_index(index, table_name=table)
    for table in ("bulk_send_items", "bulk_send_batches", "webhook_deliveries", "webhook_endpoints", "field_submissions", "template_fields", "template_roles", "templates"):
        op.drop_table(table)
    if dialect == "sqlite":
        with op.batch_alter_table("signing_tokens", recreate="always") as batch_op:
            batch_op.drop_column("reminder_count")
            batch_op.drop_column("reminder_sent_at")
        with op.batch_alter_table("signature_fields", recreate="always") as batch_op:
            batch_op.drop_column("validation_config")
            batch_op.drop_column("field_type")
        with op.batch_alter_table("documents", recreate="always") as batch_op:
            batch_op.drop_constraint(op.f("ck_documents_document_status"), type_="check")
            batch_op.create_check_constraint("document_status", _status_check(V2_STATUSES))
    else:
        op.drop_column("signing_tokens", "reminder_count")
        op.drop_column("signing_tokens", "reminder_sent_at")
        op.drop_column("signature_fields", "validation_config")
        op.drop_column("signature_fields", "field_type")
        op.drop_constraint(op.f("ck_documents_document_status"), "documents", type_="check")
        op.create_check_constraint(op.f("ck_documents_document_status"), "documents", _status_check(V2_STATUSES))
