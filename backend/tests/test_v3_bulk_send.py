from __future__ import annotations

import uuid
from collections.abc import Generator

import fitz
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_database_engine, get_db
from app.main import app
from app.models import BulkBatchStatus, BulkSendBatch, Document
from app.services.email_service import get_email_service
from app.services.storage_service import LocalDiskStorage, get_storage_service


class Email:
    def __init__(self) -> None:
        self.messages = []

    def send_signing_invitation(self, message) -> None:
        self.messages.append(message)


@staticmethod
def _pdf() -> bytes:
    pdf = fitz.open()
    pdf.new_page()
    result = pdf.tobytes()
    pdf.close()
    return result


def _context(tmp_path):
    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    storage = LocalDiskStorage(tmp_path)
    email = Email()

    def override_db() -> Generator[Session, None, None]:
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = lambda: email
    return engine, sessions, storage, email


def _sender(client: TestClient) -> dict[str, str]:
    client.post("/api/auth/register", json={"name": "Bulk Sender", "email": "bulk@example.com", "password": "correct horse"})
    login = client.post("/api/auth/login", json={"email": "bulk@example.com", "password": "correct horse"})
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def _template(client: TestClient, headers: dict[str, str]) -> str:
    response = client.post("/api/templates", headers=headers, data={"name": "Bulk"}, files={"file": ("bulk.pdf", _pdf(), "application/pdf")})
    template_id = response.json()["id"]
    roles = client.put(f"/api/templates/{template_id}/roles", headers=headers, json={"roles": [{"role_name": "Candidate", "signing_order": 1}]})
    assert roles.status_code == 200
    role_id = roles.json()[0]["id"]
    fields = client.put(
        f"/api/templates/{template_id}/fields",
        headers=headers,
        json={"fields": [{"role_id": role_id, "field_type": "SIGNATURE", "page_number": 1, "x_norm": 0.1, "y_norm": 0.1, "width_norm": 0.3, "height_norm": 0.1, "label": "Signature", "required": True}]},
    )
    assert fields.status_code == 200
    return template_id


def test_bulk_happy_and_partial(tmp_path) -> None:
    engine, sessions, storage, email = _context(tmp_path)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            headers = _sender(client)
            template_id = _template(client, headers)
            happy = client.post(
                f"/api/bulk-send/{template_id}",
                headers=headers,
                files={"file": ("bulk.csv", b"Candidate_name,Candidate_email\nAlice,a@example.com\nBob,b@example.com\n", "text/csv")},
            )
            assert happy.status_code == 200
            assert happy.json()["status"] == BulkBatchStatus.COMPLETED
            assert happy.json()["succeeded_rows"] == 2

            partial = client.post(
                f"/api/bulk-send/{template_id}",
                headers=headers,
                files={"file": ("partial.csv", b"Candidate_name,Candidate_email\nValid,c@example.com\n,d@example.com\n", "text/csv")},
            )
            assert partial.status_code == 200
            assert partial.json()["status"] == BulkBatchStatus.PARTIAL_FAILURE
            assert partial.json()["succeeded_rows"] == 1
            assert partial.json()["failed_rows"] == 1
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def test_bulk_missing_header_owner_isolation(tmp_path) -> None:
    engine, sessions, storage, email = _context(tmp_path)
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            headers = _sender(client)
            template_id = _template(client, headers)
            missing = client.post(
                f"/api/bulk-send/{template_id}",
                headers=headers,
                files={"file": ("missing.csv", b"Candidate_name\nAlice\n", "text/csv")},
            )
            assert missing.status_code == 422

            sent = client.post(
                f"/api/bulk-send/{template_id}",
                headers=headers,
                files={"file": ("bulk.csv", b"Candidate_name,Candidate_email\nAlice,a@example.com\n", "text/csv")},
            )
            batch_id = sent.json()["id"]
            client.post("/api/auth/register", json={"name": "Other", "email": "other@example.com", "password": "correct horse"})
            login = client.post("/api/auth/login", json={"email": "other@example.com", "password": "correct horse"})
            other_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            assert client.get(f"/api/bulk-send/{batch_id}", headers=other_headers).status_code == 404
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
