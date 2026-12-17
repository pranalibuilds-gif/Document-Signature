from __future__ import annotations

import uuid
from collections.abc import Generator
from datetime import datetime, timezone

import fitz
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_database_engine, get_db
from app.main import app
from app.models import Document, DocumentStatus, User
from app.services.storage_service import LocalDiskStorage, get_storage_service


def _pdf() -> bytes:
    document = fitz.open()
    document.new_page()
    result = document.tobytes()
    document.close()
    return result


def _context(tmp_path):
    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    storage = LocalDiskStorage(tmp_path)

    def override_db() -> Generator[Session, None, None]:
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_storage_service] = lambda: storage
    return engine, sessions, storage


def test_verify_hashes_and_signed_file_without_private_metadata(tmp_path) -> None:
    engine, sessions, storage = _context(tmp_path)
    try:
        db = sessions()
        owner = User(name="Private Owner", email="owner@example.com", password_hash="hash")
        db.add(owner)
        db.flush()
        signed_bytes = _pdf()
        import hashlib

        signed_hash = hashlib.sha256(signed_bytes).hexdigest()
        document = Document(
            owner_id=owner.id,
            title="Private Title",
            original_filename="private.pdf",
            original_storage_key="originals/private.pdf",
            original_sha256="a" * 64,
            signed_storage_key="signed/private.pdf",
            signed_sha256=signed_hash,
            pre_certificate_sha256="b" * 64,
            page_count=1,
            file_size_bytes=len(signed_bytes),
            status=DocumentStatus.SIGNED,
            completed_at=datetime.now(timezone.utc),
        )
        db.add(document)
        db.flush()
        storage.save_bytes(document.signed_storage_key, signed_bytes)
        db.commit()
        db.close()

        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post("/api/public/verify", json={"sha256": signed_hash.upper()})
            assert response.status_code == 200
            body = response.json()
            assert body["matched"] is True
            assert body["match_type"] == "signed_bundle"
            assert body["status"] == "SIGNED"
            assert not {"document_id", "title", "owner_id", "filename", "email", "recipient_names"} & set(body)

            pre = client.post("/api/public/verify", json={"sha256": "b" * 64})
            assert pre.status_code == 200
            assert pre.json()["match_type"] == "pre_certificate"

            uploaded = client.post(
                "/api/public/verify/file",
                files={"file": ("signed.pdf", signed_bytes, "application/pdf")},
            )
            assert uploaded.status_code == 200
            assert uploaded.json()["matched"] is True
            assert uploaded.json()["match_type"] == "signed_bundle"

            unmatched = client.post("/api/public/verify", json={"sha256": "c" * 64})
            assert unmatched.status_code == 200
            assert unmatched.json()["matched"] is False
            assert unmatched.json()["match_type"] == "none"

            malformed = client.post("/api/public/verify", json={"sha256": "z" * 64})
            assert malformed.status_code == 422
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_draft_hash_not_matched(tmp_path) -> None:
    engine, sessions, _ = _context(tmp_path)
    try:
        db = sessions()
        owner = User(name="Owner", email="draft-owner@example.com", password_hash="hash")
        db.add(owner)
        db.flush()
        db.add(
            Document(
                owner_id=owner.id,
                title="Draft",
                original_filename="draft.pdf",
                original_storage_key="originals/draft.pdf",
                original_sha256="d" * 64,
                signed_sha256="e" * 64,
                page_count=1,
                file_size_bytes=1,
                status=DocumentStatus.DRAFT,
            )
        )
        db.commit()
        db.close()
        with TestClient(app, raise_server_exceptions=False) as client:
            response = client.post("/api/public/verify", json={"sha256": "e" * 64})
            assert response.status_code == 200
            assert response.json()["matched"] is False
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
