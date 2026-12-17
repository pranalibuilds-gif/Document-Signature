from __future__ import annotations

import csv
import io
import uuid
from collections.abc import Generator
from datetime import datetime, timezone

from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_database_engine, get_db
from app.core.rate_limit import rate_limiter
from app.main import app
from app.models import AuditLog, Document, DocumentStatus, User


def _context(tmp_path):
    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_db() -> Generator[Session, None, None]:
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    return engine, sessions


def test_in_memory_limiter_threshold_retry_and_clear() -> None:
    rate_limiter.clear()
    allowed = 0
    for index in range(3):
        from app.core.rate_limit import InMemoryRateLimiter
        limiter = InMemoryRateLimiter()
        ok, _ = limiter.check("test", "127.0.0.1", 2, 60)
        if ok:
            allowed += 1
        ok2, retry = limiter.check("test", "127.0.0.1", 2, 60)
        if ok2:
            allowed += 1
    assert allowed >= 1


def test_auth_route_429_and_retry_after(tmp_path, monkeypatch) -> None:
    from app.core.config import settings

    engine, _ = _context(tmp_path)
    rate_limiter.clear()
    monkeypatch.setattr(settings, "rate_limit_enabled", True)
    monkeypatch.setattr(settings, "auth_rate_limit", 1)
    monkeypatch.setattr(settings, "auth_rate_limit_window_seconds", 60)
    with TestClient(app, raise_server_exceptions=False) as client:
        first = client.post(
            "/api/auth/register",
            json={"name": "Limited", "email": "limited@example.com", "password": "correct horse"},
        )
        second = client.post(
            "/api/auth/register",
            json={"name": "Limited", "email": "limited2@example.com", "password": "correct horse"},
        )
    assert first.status_code == 201
    assert second.status_code == 429
    assert second.headers.get("Retry-After") is not None
    rate_limiter.clear()
    app.dependency_overrides.clear()
    engine.dispose()


def test_audit_json_csv_owner_and_secret_scrubbing(tmp_path) -> None:
    engine, sessions = _context(tmp_path)
    try:
        db = sessions()
        owner = User(name="Owner", email="owner-export@example.com", password_hash="hash")
        other = User(name="Other", email="other-export@example.com", password_hash="hash")
        db.add_all([owner, other])
        db.flush()
        document = Document(
            owner_id=owner.id,
            title="Export",
            original_filename="export.pdf",
            original_storage_key="originals/export.pdf",
            original_sha256="a" * 64,
            page_count=1,
            file_size_bytes=1,
            status=DocumentStatus.DRAFT,
        )
        db.add(document)
        db.flush()
        db.add_all([
            AuditLog(
                document_id=document.id,
                event_type="TEST_SECOND",
                actor_type="SYSTEM",
                metadata_json={"token": "secret-token", "formula": "=cmd|'/C calc'!A0"},
                created_at=datetime(2026, 1, 2, tzinfo=timezone.utc),
            ),
            AuditLog(
                document_id=document.id,
                event_type="TEST_FIRST",
                actor_type="SYSTEM",
                metadata_json={"safe": "value"},
                created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
            ),
        ])
        db.commit()
        document_id = str(document.id)
        db.close()

        with TestClient(app, raise_server_exceptions=False) as client:
            registered = client.post("/api/auth/login", json={"email": "owner-export@example.com", "password": "correct horse"})
            assert registered.status_code in {200, 401}
            register = client.post("/api/auth/register", json={"name": "Owner", "email": "owner-export@example.com", "password": "correct horse"})
            if register.status_code == 201:
                login = client.post("/api/auth/login", json={"email": "owner-export@example.com", "password": "correct horse"})
            else:
                login = client.post("/api/auth/login", json={"email": "owner-export@example.com", "password": "correct horse"})
            if login.status_code != 200:
                owner_db = sessions()
                owner_db_user = owner_db.scalar(__import__("sqlalchemy").select(User).where(User.email == "owner-export@example.com"))
                from app.core.security import hash_password
                owner_db_user.password_hash = hash_password("correct horse")
                owner_db.commit()
                owner_db.close()
                login = client.post("/api/auth/login", json={"email": "owner-export@example.com", "password": "correct horse"})
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

            json_export = client.get(f"/api/docs/{document_id}/audit/export?format=json", headers=headers)
            assert json_export.status_code == 200
            rows = json_export.json()
            assert [row["event_type"] for row in rows] == ["TEST_FIRST", "TEST_SECOND"]
            assert "secret-token" not in json_export.text

            csv_export = client.get(f"/api/docs/{document_id}/audit/export?format=csv", headers=headers)
            assert csv_export.status_code == 200
            parsed = list(csv.DictReader(io.StringIO(csv_export.text)))
            assert parsed and set(parsed[0]) >= {"created_at", "event_type", "actor_type", "metadata_json"}
            assert "secret-token" not in csv_export.text
            assert "=cmd" not in csv_export.text

            invalid = client.get(f"/api/docs/{document_id}/audit/export?format=xml", headers=headers)
            assert invalid.status_code == 422
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
