from __future__ import annotations

import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.core.config import BACKEND_DIR, settings


def test_v1_migration_backfills_recipients_and_downgrades(
    tmp_path: Path, monkeypatch
) -> None:
    database_url = f"sqlite:///{(tmp_path / 'migration.db').as_posix()}"
    monkeypatch.setattr(settings, "database_url", database_url)
    monkeypatch.setattr(settings, "migration_database_url", None)
    config = Config(str(BACKEND_DIR / "alembic.ini"))

    command.upgrade(config, "0001_initial_schema")

    user_id = uuid.uuid4()
    pending_id, rejected_id, signed_id, draft_id = [uuid.uuid4() for _ in range(4)]
    field_ids = [uuid.uuid4() for _ in range(4)]
    token_ids = [uuid.uuid4() for _ in range(4)]
    older_pending_token_id = uuid.uuid4()
    timestamp = "2026-01-01 00:00:00+00:00"
    completed_at = "2026-01-02 12:00:00+00:00"

    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, name, email, password_hash, created_at, updated_at) "
                "VALUES (:id, 'Sender', 'sender@example.com', 'hash', :created_at, :created_at)"
            ),
            {"id": user_id.hex, "created_at": timestamp},
        )
        for document_id, status, rejection_reason, done_at, signed_hash in (
            (pending_id, "PENDING", None, None, None),
            (rejected_id, "REJECTED", "Needs changes", None, None),
            (signed_id, "SIGNED", None, completed_at, "b" * 64),
            (draft_id, "DRAFT", None, None, None),
        ):
            connection.execute(
                text(
                    "INSERT INTO documents "
                    "(id, owner_id, title, original_filename, original_storage_key, "
                    "original_sha256, signed_storage_key, signed_sha256, page_count, "
                    "file_size_bytes, status, rejection_reason, completed_at, created_at, updated_at) "
                    "VALUES (:id, :owner_id, 'Agreement', 'agreement.pdf', 'original.pdf', "
                    "'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', "
                    ":signed_storage_key, :signed_sha256, 1, 100, :status, :rejection_reason, "
                    ":completed_at, :created_at, :created_at)"
                ),
                {
                    "id": document_id.hex,
                    "owner_id": user_id.hex,
                    "signed_storage_key": "signed.pdf" if signed_hash else None,
                    "signed_sha256": signed_hash,
                    "status": status,
                    "rejection_reason": rejection_reason,
                    "completed_at": done_at,
                    "created_at": timestamp,
                },
            )
        for document_id, field_id in zip(
            (pending_id, rejected_id, signed_id, draft_id), field_ids
        ):
            connection.execute(
                text(
                    "INSERT INTO signature_fields "
                    "(id, document_id, page_number, x_norm, y_norm, width_norm, "
                    "height_norm, label, required, created_at) "
                    "VALUES (:id, :document_id, 1, 0.1, 0.1, 0.3, 0.1, 'Sign', 1, :created_at)"
                ),
                {
                    "id": field_id.hex,
                    "document_id": document_id.hex,
                    "created_at": timestamp,
                },
            )

        token_data = [
            (token_ids[0], pending_id, "Current Recipient", "current@example.com", timestamp, None),
            (
                older_pending_token_id,
                pending_id,
                "Previous Recipient",
                "previous@example.com",
                "2025-12-31 00:00:00+00:00",
                timestamp,
            ),
            (token_ids[1], rejected_id, "Decliner", "decliner@example.com", timestamp, timestamp),
            (token_ids[2], signed_id, "Signer", "signer@example.com", timestamp, completed_at),
        ]
        for index, (token_id, document_id, name, email, created_at, used_at) in enumerate(
            token_data
        ):
            connection.execute(
                text(
                    "INSERT INTO signing_tokens "
                    "(id, document_id, recipient_name, recipient_email, token_hash, "
                    "delivery_status, expires_at, used_at, revoked_at, created_at) "
                    "VALUES (:id, :document_id, :name, :email, :token_hash, "
                    "'SENT', :expires_at, :used_at, NULL, :created_at)"
                ),
                {
                    "id": token_id.hex,
                    "document_id": document_id.hex,
                    "name": name,
                    "email": email,
                    "token_hash": f"{index + 1:064x}",
                    "expires_at": "2030-01-01 00:00:00+00:00",
                    "used_at": used_at,
                    "created_at": created_at,
                },
            )
    engine.dispose()

    command.upgrade(config, "head")

    engine = create_engine(database_url)
    with engine.connect() as connection:
        recipients = connection.execute(
            text(
                "SELECT document_id, name, email, status, decline_reason, signed_at "
                "FROM document_recipients"
            )
        ).mappings()
        by_document = {row["document_id"]: row for row in recipients}
        assert len(by_document) == 3
        assert by_document[pending_id.hex]["name"] == "Current Recipient"
        assert by_document[pending_id.hex]["status"] == "PENDING"
        assert by_document[rejected_id.hex]["status"] == "DECLINED"
        assert by_document[rejected_id.hex]["decline_reason"] == "Needs changes"
        assert by_document[signed_id.hex]["status"] == "SIGNED"
        assert by_document[signed_id.hex]["signed_at"] is not None

        pending_recipient_id = connection.execute(
            text(
                "SELECT id FROM document_recipients WHERE document_id = :document_id"
            ),
            {"document_id": pending_id.hex},
        ).scalar_one()
        assert connection.execute(
            text(
                "SELECT COUNT(*) FROM signing_tokens "
                "WHERE document_id = :document_id AND recipient_id = :recipient_id"
            ),
            {
                "document_id": pending_id.hex,
                "recipient_id": pending_recipient_id,
            },
        ).scalar_one() == 2
        assert connection.execute(
            text(
                "SELECT recipient_id FROM signature_fields WHERE id = :field_id"
            ),
            {"field_id": field_ids[0].hex},
        ).scalar_one() == pending_recipient_id
        assert connection.execute(
            text("SELECT recipient_id FROM signature_fields WHERE id = :field_id"),
            {"field_id": field_ids[3].hex},
        ).scalar_one() is None
        assert connection.execute(
            text("SELECT signed_sha256 FROM documents WHERE id = :document_id"),
            {"document_id": signed_id.hex},
        ).scalar_one() == "b" * 64
        assert connection.execute(
            text("SELECT routing_mode FROM documents WHERE id = :document_id"),
            {"document_id": pending_id.hex},
        ).scalar_one() == "PARALLEL"
    engine.dispose()

    command.downgrade(config, "0001_initial_schema")

    engine = create_engine(database_url)
    assert "document_recipients" not in inspect(engine).get_table_names()
    assert "recipient_id" not in {
        column["name"] for column in inspect(engine).get_columns("signature_fields")
    }
    engine.dispose()
