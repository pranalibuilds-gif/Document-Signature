"""Add multi-recipient signing and envelope lifecycle support.

Revision ID: 0002_v2_multi_signer_and_lifecycle
Revises: 0001_initial_schema
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Sequence

from alembic import context, op
import sqlalchemy as sa

revision: str = "0002_v2_multi_signer_and_lifecycle"
down_revision: str | None = "0001_initial_schema"
branch_labels: Sequence[str] | None = None
depends_on: Sequence[str] | None = None

_DOCUMENT_STATUSES = (
    "DRAFT",
    "PENDING",
    "ACTION_REQUIRED",
    "SIGNED",
    "REJECTED",
    "VOIDED",
)
_LEGACY_DOCUMENT_STATUSES = ("DRAFT", "PENDING", "SIGNED", "REJECTED")
_V1_DOCUMENT_STATUS_CONSTRAINT = "ck_documents_document_status"


def _update_document_constraints(*, downgrade: bool = False) -> None:
    statuses = _LEGACY_DOCUMENT_STATUSES if downgrade else _DOCUMENT_STATUSES
    status_check = "status IN (" + ", ".join(f"'{value}'" for value in statuses) + ")"
    if context.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("documents", recreate="always") as batch_op:
            batch_op.drop_constraint(
                op.f(_V1_DOCUMENT_STATUS_CONSTRAINT), type_="check"
            )
            if not downgrade:
                batch_op.create_check_constraint(
                    "routing_mode", "routing_mode IN ('PARALLEL', 'SEQUENTIAL')"
                )
            else:
                batch_op.drop_constraint(
                    op.f("ck_documents_routing_mode"), type_="check"
                )
            batch_op.create_check_constraint("document_status", status_check)
    else:
        op.drop_constraint(
            op.f(_V1_DOCUMENT_STATUS_CONSTRAINT), "documents", type_="check"
        )
        op.create_check_constraint(
            op.f("ck_documents_document_status"), "documents", status_check
        )
        if downgrade:
            op.drop_constraint(
                op.f("ck_documents_routing_mode"), "documents", type_="check"
            )
        else:
            op.create_check_constraint(
                op.f("ck_documents_routing_mode"),
                "documents",
                "routing_mode IN ('PARALLEL', 'SEQUENTIAL')",
            )


def _backfill_online(connection: sa.Connection) -> None:
    documents = connection.execute(
        sa.text(
            "SELECT id, status, rejection_reason, completed_at, created_at "
            "FROM documents ORDER BY id"
        )
    ).mappings().all()
    tokens = connection.execute(
        sa.text(
            "SELECT id, document_id, recipient_name, recipient_email, used_at, created_at "
            "FROM signing_tokens ORDER BY document_id, created_at DESC, id DESC"
        )
    ).mappings().all()
    latest_token: dict[uuid.UUID, dict[str, object]] = {}
    for token in tokens:
        token_data = dict(token)
        document_id = uuid.UUID(str(token_data["document_id"]))
        token_data["document_id"] = document_id
        latest_token.setdefault(document_id, token_data)

    recipient_ids: dict[uuid.UUID, uuid.UUID] = {}

    def as_datetime(value: object) -> datetime | None:
        if value is None or isinstance(value, datetime):
            return value
        return datetime.fromisoformat(str(value))

    recipient_insert = sa.text(
        "INSERT INTO document_recipients "
        "(id, document_id, name, email, signing_order, status, decline_reason, signed_at, created_at) "
        "VALUES (:id, :document_id, :name, :email, 1, :status, :decline_reason, :signed_at, :created_at)"
    ).bindparams(
        sa.bindparam("id", type_=sa.Uuid(as_uuid=True)),
        sa.bindparam("document_id", type_=sa.Uuid(as_uuid=True)),
    )
    field_update = sa.text(
        "UPDATE signature_fields SET recipient_id = :recipient_id "
        "WHERE document_id = :document_id"
    ).bindparams(
        sa.bindparam("recipient_id", type_=sa.Uuid(as_uuid=True)),
        sa.bindparam("document_id", type_=sa.Uuid(as_uuid=True)),
    )
    token_update = sa.text(
        "UPDATE signing_tokens SET recipient_id = :recipient_id "
        "WHERE document_id = :document_id"
    ).bindparams(
        sa.bindparam("recipient_id", type_=sa.Uuid(as_uuid=True)),
        sa.bindparam("document_id", type_=sa.Uuid(as_uuid=True)),
    )

    for document in documents:
        document_id = uuid.UUID(str(document["id"]))
        token = latest_token.get(document_id)
        status = document["status"]
        should_create = status != "DRAFT" or token is not None
        if not should_create:
            continue
        if token is None:
            raise RuntimeError(
                f"Cannot backfill document {document_id} (status {status}): "
                "non-draft document has no signing token"
            )

        recipient_status = {
            "SIGNED": "SIGNED",
            "REJECTED": "DECLINED",
            "PENDING": "PENDING",
            "DRAFT": "WAITING",
        }[status]
        recipient_id = uuid.uuid4()
        recipient_ids[document_id] = recipient_id
        connection.execute(
            recipient_insert,
            {
                "id": recipient_id,
                "document_id": document_id,
                "name": token["recipient_name"],
                "email": token["recipient_email"],
                "status": recipient_status,
                "decline_reason": (
                    document["rejection_reason"] if status == "REJECTED" else None
                ),
                "signed_at": (
                    as_datetime(document["completed_at"])
                    or as_datetime(token["used_at"])
                    if status == "SIGNED"
                    else None
                ),
                "created_at": as_datetime(document["created_at"]),
            },
        )

    for document_id, recipient_id in recipient_ids.items():
        connection.execute(
            field_update, {"recipient_id": recipient_id, "document_id": document_id}
        )
        connection.execute(
            token_update, {"recipient_id": recipient_id, "document_id": document_id}
        )


def _validate_backfill_source(connection: sa.Connection) -> None:
    document_id = connection.execute(
        sa.text(
            "SELECT d.id FROM documents d "
            "WHERE d.status <> 'DRAFT' "
            "AND NOT EXISTS ("
            "SELECT 1 FROM signing_tokens t WHERE t.document_id = d.id"
            ") LIMIT 1"
        )
    ).scalar_one_or_none()
    if document_id is not None:
        raise RuntimeError(
            f"Cannot backfill document {document_id}: non-draft document has no signing token"
        )


def _backfill_offline_postgresql() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1
                FROM documents d
                WHERE d.status <> 'DRAFT'
                  AND NOT EXISTS (
                      SELECT 1 FROM signing_tokens t WHERE t.document_id = d.id
                  )
            ) THEN
                RAISE EXCEPTION
                    'Cannot backfill a non-draft document without a signing token';
            END IF;
        END
        $$;
        """
    )
    op.execute(
        """
        INSERT INTO document_recipients
            (id, document_id, name, email, signing_order, status,
             decline_reason, signed_at, created_at)
        SELECT
            gen_random_uuid(),
            d.id,
            latest.recipient_name,
            latest.recipient_email,
            1,
            CASE d.status
                WHEN 'SIGNED' THEN 'SIGNED'
                WHEN 'REJECTED' THEN 'DECLINED'
                WHEN 'PENDING' THEN 'PENDING'
                ELSE 'WAITING'
            END,
            CASE WHEN d.status = 'REJECTED' THEN d.rejection_reason ELSE NULL END,
            CASE WHEN d.status = 'SIGNED'
                 THEN COALESCE(d.completed_at, latest.used_at)
                 ELSE NULL
            END,
            d.created_at
        FROM documents d
        JOIN LATERAL (
            SELECT t.recipient_name, t.recipient_email, t.used_at
            FROM signing_tokens t
            WHERE t.document_id = d.id
            ORDER BY t.created_at DESC, t.id DESC
            LIMIT 1
        ) latest ON TRUE
        WHERE d.status <> 'DRAFT'
           OR EXISTS (
               SELECT 1 FROM signing_tokens t WHERE t.document_id = d.id
           );
        """
    )
    op.execute(
        """
        UPDATE signature_fields AS f
        SET recipient_id = r.id
        FROM document_recipients AS r
        WHERE r.document_id = f.document_id;
        """
    )
    op.execute(
        """
        UPDATE signing_tokens AS t
        SET recipient_id = r.id
        FROM document_recipients AS r
        WHERE r.document_id = t.document_id;
        """
    )


def upgrade() -> None:
    migration_context = context.get_context()
    if not migration_context.as_sql:
        _validate_backfill_source(migration_context.connection)

    if context.get_context().dialect.name == "sqlite":
        with op.batch_alter_table("documents", recreate="always") as batch_op:
            batch_op.add_column(
                sa.Column(
                    "routing_mode",
                    sa.String(length=10),
                    server_default="PARALLEL",
                    nullable=False,
                )
            )
            batch_op.add_column(
                sa.Column(
                    "is_self_signed",
                    sa.Boolean(),
                    server_default=sa.false(),
                    nullable=False,
                )
            )
            batch_op.add_column(
                sa.Column("pre_certificate_sha256", sa.String(length=64), nullable=True)
            )
            batch_op.drop_constraint(
                op.f(_V1_DOCUMENT_STATUS_CONSTRAINT), type_="check"
            )
            batch_op.create_check_constraint(
                "document_status",
                "status IN ('DRAFT', 'PENDING', 'ACTION_REQUIRED', 'SIGNED', 'REJECTED', 'VOIDED')",
            )
            batch_op.create_check_constraint(
                "routing_mode", "routing_mode IN ('PARALLEL', 'SEQUENTIAL')"
            )
    else:
        op.add_column(
            "documents",
            sa.Column(
                "routing_mode",
                sa.String(length=10),
                server_default="PARALLEL",
                nullable=False,
            ),
        )
        op.add_column(
            "documents",
            sa.Column(
                "is_self_signed",
                sa.Boolean(),
                server_default=sa.false(),
                nullable=False,
            ),
        )
        op.add_column(
            "documents",
            sa.Column("pre_certificate_sha256", sa.String(length=64), nullable=True),
        )
        _update_document_constraints()

    op.create_table(
        "document_recipients",
        sa.Column("id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("document_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("email", sa.String(length=320), nullable=False),
        sa.Column("signing_order", sa.Integer(), server_default="1", nullable=False),
        sa.Column(
            "status",
            sa.Enum(
                "WAITING",
                "PENDING",
                "SIGNED",
                "DECLINED",
                name="recipient_status",
                native_enum=False,
                create_constraint=True,
            ),
            server_default="WAITING",
            nullable=False,
        ),
        sa.Column("decline_reason", sa.Text(), nullable=True),
        sa.Column("signed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.CheckConstraint(
            "signing_order >= 1",
            name="signing_order_positive",
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["documents.id"],
            ondelete="CASCADE",
            name="fk_document_recipients_document_id_documents",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_document_recipients"),
        sa.UniqueConstraint(
            "document_id",
            "email",
            name="uq_document_recipients_doc_email",
        ),
    )
    op.create_index(
        "ix_document_recipients_document_id",
        "document_recipients",
        ["document_id"],
    )
    if context.get_context().dialect.name == "sqlite":
        for table_name in ("signature_fields", "signing_tokens"):
            with op.batch_alter_table(table_name, recreate="always") as batch_op:
                batch_op.add_column(
                    sa.Column("recipient_id", sa.Uuid(as_uuid=True), nullable=True)
                )
                batch_op.create_foreign_key(
                    f"fk_{table_name}_recipient_id_document_recipients",
                    "document_recipients",
                    ["recipient_id"],
                    ["id"],
                    ondelete="CASCADE",
                )
                batch_op.create_index(
                    f"ix_{table_name}_recipient_id", ["recipient_id"]
                )
    else:
        op.add_column(
            "signature_fields",
            sa.Column("recipient_id", sa.Uuid(as_uuid=True), nullable=True),
        )
        op.create_foreign_key(
            "fk_signature_fields_recipient_id_document_recipients",
            "signature_fields",
            "document_recipients",
            ["recipient_id"],
            ["id"],
            ondelete="CASCADE",
        )
        op.create_index(
            "ix_signature_fields_recipient_id", "signature_fields", ["recipient_id"]
        )
        op.add_column(
            "signing_tokens",
            sa.Column("recipient_id", sa.Uuid(as_uuid=True), nullable=True),
        )
        op.create_foreign_key(
            "fk_signing_tokens_recipient_id_document_recipients",
            "signing_tokens",
            "document_recipients",
            ["recipient_id"],
            ["id"],
            ondelete="CASCADE",
        )
        op.create_index(
            "ix_signing_tokens_recipient_id", "signing_tokens", ["recipient_id"]
        )

    if migration_context.as_sql:
        if migration_context.dialect.name != "postgresql":
            raise RuntimeError(
                "Offline v2 backfill SQL generation currently requires PostgreSQL"
            )
        _backfill_offline_postgresql()
    else:
        _backfill_online(migration_context.connection)


def _guard_downgrade(connection: sa.Connection) -> None:
    v2_documents = connection.execute(
        sa.text(
            "SELECT COUNT(*) FROM documents "
            "WHERE status IN ('ACTION_REQUIRED', 'VOIDED') "
            "OR routing_mode <> 'PARALLEL' "
            "OR is_self_signed = :true_value "
            "OR pre_certificate_sha256 IS NOT NULL"
        ),
        {"true_value": True},
    ).scalar_one()
    multiple_recipients = connection.execute(
        sa.text(
            "SELECT COUNT(*) FROM ("
            "SELECT document_id FROM document_recipients "
            "GROUP BY document_id HAVING COUNT(*) > 1"
            ")"
        )
    ).scalar_one()
    unlinked_tokens = connection.execute(
        sa.text(
            "SELECT COUNT(*) FROM document_recipients r "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM signing_tokens t WHERE t.recipient_id = r.id"
            ")"
        )
    ).scalar_one()
    if v2_documents or multiple_recipients or unlinked_tokens:
        raise RuntimeError(
            "Cannot downgrade v2 schema while v2-only document or recipient data exists"
        )


def downgrade() -> None:
    migration_context = context.get_context()
    if not migration_context.as_sql:
        _guard_downgrade(migration_context.connection)

    if migration_context.dialect.name == "sqlite":
        for table_name in ("signing_tokens", "signature_fields"):
            with op.batch_alter_table(table_name, recreate="always") as batch_op:
                batch_op.drop_index(f"ix_{table_name}_recipient_id")
                batch_op.drop_constraint(
                    f"fk_{table_name}_recipient_id_document_recipients",
                    type_="foreignkey",
                )
                batch_op.drop_column("recipient_id")
    else:
        op.drop_index("ix_signing_tokens_recipient_id", table_name="signing_tokens")
        op.drop_constraint(
            "fk_signing_tokens_recipient_id_document_recipients",
            "signing_tokens",
            type_="foreignkey",
        )
        op.drop_column("signing_tokens", "recipient_id")
        op.drop_index("ix_signature_fields_recipient_id", table_name="signature_fields")
        op.drop_constraint(
            "fk_signature_fields_recipient_id_document_recipients",
            "signature_fields",
            type_="foreignkey",
        )
        op.drop_column("signature_fields", "recipient_id")
    op.drop_index(
        "ix_document_recipients_document_id", table_name="document_recipients"
    )
    op.drop_table("document_recipients")

    if migration_context.dialect.name == "sqlite":
        with op.batch_alter_table("documents", recreate="always") as batch_op:
            batch_op.drop_constraint(
                op.f("ck_documents_routing_mode"), type_="check"
            )
            batch_op.drop_constraint(
                op.f("ck_documents_document_status"), type_="check"
            )
            batch_op.drop_column("pre_certificate_sha256")
            batch_op.drop_column("is_self_signed")
            batch_op.drop_column("routing_mode")
            batch_op.create_check_constraint(
                "document_status",
                "status IN ('DRAFT', 'PENDING', 'SIGNED', 'REJECTED')",
            )
    else:
        op.drop_constraint(op.f("ck_documents_routing_mode"), "documents", type_="check")
        op.drop_constraint(
            op.f("ck_documents_document_status"), "documents", type_="check"
        )
        op.drop_column("documents", "pre_certificate_sha256")
        op.drop_column("documents", "is_self_signed")
        op.drop_column("documents", "routing_mode")
        op.create_check_constraint(
            op.f("ck_documents_document_status"),
            "documents",
            "status IN ('DRAFT', 'PENDING', 'SIGNED', 'REJECTED')",
        )
