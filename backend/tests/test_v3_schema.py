from __future__ import annotations

import subprocess
import sys
import uuid
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.core.config import BACKEND_DIR


def test_v3_models_constraints_and_defaults(tmp_path: Path) -> None:
    engine = create_engine(f"sqlite:///{(tmp_path / 'v3-models.sqlite').as_posix()}")
    from app.core.database import Base
    import app.models  # noqa: F401

    Base.metadata.create_all(engine)
    inspector = inspect(engine)
    assert "templates" in inspector.get_table_names()
    assert "field_submissions" in inspector.get_table_names()
    assert "webhook_endpoints" in inspector.get_table_names()
    assert "bulk_send_batches" in inspector.get_table_names()

    signature_field_columns = {
        column["name"]: column for column in inspector.get_columns("signature_fields")
    }
    assert "field_type" in signature_field_columns
    assert "validation_config" in signature_field_columns
    engine.dispose()


def test_sqlite_migrations_0001_through_0003(tmp_path: Path, monkeypatch) -> None:
    database_url = f"sqlite:///{(tmp_path / 'migration-v3.sqlite').as_posix()}"
    monkeypatch.setattr(
        sys.modules["app.core.config"].settings,
        "database_url",
        database_url,
    )
    monkeypatch.setattr(
        sys.modules["app.core.config"].settings,
        "migration_database_url",
        None,
    )
    config = Config(str(BACKEND_DIR / "alembic.ini"))
    command.upgrade(config, "head")

    engine = create_engine(database_url)
    inspector = inspect(engine)
    assert "templates" in inspector.get_table_names()
    assert "template_roles" in inspector.get_table_names()
    assert "template_fields" in inspector.get_table_names()
    assert "field_submissions" in inspector.get_table_names()

    user_id = uuid.uuid4()
    document_id = uuid.uuid4()
    field_id = uuid.uuid4()
    timestamp = "2026-01-01 00:00:00+00:00"
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO users (id, name, email, password_hash, created_at, updated_at) "
                "VALUES (:id, 'Sender', 'sender@example.com', 'hash', :timestamp, :timestamp)"
            ),
            {"id": user_id.hex, "timestamp": timestamp},
        )
        connection.execute(
            text(
                "INSERT INTO documents "
                "(id, owner_id, title, original_filename, original_storage_key, original_sha256, "
                "page_count, file_size_bytes, status, created_at, updated_at) "
                "VALUES (:id, :owner_id, 'Agreement', 'agreement.pdf', 'original.pdf', "
                "'a' || 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', "
                "1, 100, 'DRAFT', :timestamp, :timestamp)"
            ),
            {"id": document_id.hex, "owner_id": user_id.hex, "timestamp": timestamp},
        )
        connection.execute(
            text(
                "INSERT INTO signature_fields "
                "(id, document_id, page_number, x_norm, y_norm, width_norm, height_norm, "
                "label, required, created_at) "
                "VALUES (:id, :document_id, 1, 0.1, 0.1, 0.2, 0.1, 'Signature', 1, :timestamp)"
            ),
            {"id": field_id.hex, "document_id": document_id.hex, "timestamp": timestamp},
        )
        field_type = connection.execute(
            text("SELECT field_type FROM signature_fields WHERE id = :id"),
            {"id": field_id.hex},
        ).scalar_one()
    assert field_type == "SIGNATURE"
    engine.dispose()


def test_template_role_and_field_submission_constraints(tmp_path: Path) -> None:
    database_url = f"sqlite:///{(tmp_path / 'constraints.sqlite').as_posix()}"
    engine = create_engine(database_url)
    from app.core.database import Base
    import app.models  # noqa: F401

    Base.metadata.create_all(engine)
    inspector = inspect(engine)
    role_constraints = {constraint["name"] for constraint in inspector.get_unique_constraints("template_roles")}
    assert "uq_template_roles_template_role" in role_constraints
    field_constraints = {constraint["name"] for constraint in inspector.get_unique_constraints("field_submissions")}
    assert "uq_field_submissions_field" in field_constraints
    engine.dispose()


def test_postgresql_offline_sql_generation() -> None:
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "upgrade",
            "head",
            "--sql",
        ],
        cwd=BACKEND_DIR,
        env={
            **__import__("os").environ,
            "DATABASE_URL": "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/signature_db",
            "MIGRATION_DATABASE_URL": "postgresql+psycopg://postgres:postgres@127.0.0.1:5432/signature_db",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "document_recipients" in completed.stdout
    assert "template_roles" in completed.stdout
    assert "field_submissions" in completed.stdout
    assert "ACTION_REQUIRED" in completed.stdout
    assert "EXPIRED" in completed.stdout
