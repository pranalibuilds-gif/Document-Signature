from __future__ import annotations

import base64
from collections.abc import Generator
from io import BytesIO
import uuid

import fitz
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_database_engine, get_db
from app.main import app
from app.models import Document, DocumentRecipient, DocumentStatus, SignatureField, Template
from app.services.email_service import EmailMessage, get_email_service
from app.services.storage_service import LocalDiskStorage, get_storage_service


class RecordingEmailService:
    def __init__(self) -> None:
        self.messages: list[EmailMessage] = []

    def send_signing_invitation(self, message: EmailMessage) -> None:
        self.messages.append(message)


@pytest.fixture
def template_context(tmp_path) -> Generator[tuple[TestClient, sessionmaker[Session], LocalDiskStorage, RecordingEmailService], None, None]:
    engine = create_database_engine("sqlite://")
    Base.metadata.create_all(engine)
    sessions = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    storage = LocalDiskStorage(tmp_path)
    email = RecordingEmailService()

    def override_db() -> Generator[Session, None, None]:
        db = sessions()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_email_service] = lambda: email
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            yield client, sessions, storage, email
    finally:
        app.dependency_overrides.clear()
        engine.dispose()


def sender_headers(client: TestClient) -> dict[str, str]:
    assert client.post("/api/auth/register", json={"name": "Sender", "email": "sender@example.com", "password": "correct horse"}).status_code == 201
    login = client.post("/api/auth/login", json={"email": "sender@example.com", "password": "correct horse"})
    assert login.status_code == 200
    return {"Authorization": f"Bearer {login.json()['access_token']}"}


def pdf_bytes() -> bytes:
    pdf = fitz.open()
    pdf.new_page()
    result = pdf.tobytes()
    pdf.close()
    return result


def upload_template(client: TestClient, headers: dict[str, str], routing_mode: str = "PARALLEL") -> str:
    response = client.post(
        "/api/templates",
        headers=headers,
        data={"name": "Offer", "description": "Employment offer", "routing_mode": routing_mode},
        files={"file": ("offer.pdf", pdf_bytes(), "application/pdf")},
    )
    assert response.status_code == 200
    return response.json()["id"]


def test_template_crud_roles_fields_and_envelope_copy(template_context) -> None:
    client, sessions, storage, email = template_context
    headers = sender_headers(client)
    template_id = upload_template(client, headers)

    detail = client.get(f"/api/templates/{template_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["name"] == "Offer"

    template_sequential_id = upload_template(client, headers, "SEQUENTIAL")
    invalid_sequential = client.put(
        f"/api/templates/{template_sequential_id}/roles",
        headers=headers,
        json={"roles": [{"role_name": "Candidate", "signing_order": 1}, {"role_name": "HR Manager", "signing_order": 3}]},
    )
    assert invalid_sequential.status_code == 422

    roles = client.put(
        f"/api/templates/{template_id}/roles",
        headers=headers,
        json={"roles": [{"role_name": "Candidate", "signing_order": 1}]},
    )
    assert roles.status_code == 200
    role_id = roles.json()[0]["id"]

    field_types = ["SIGNATURE", "INITIALS", "DATE_SIGNED", "FULL_NAME", "EMAIL", "TEXT", "CHECKBOX"]
    fields_payload = {
        "fields": [
            {
                "role_id": role_id,
                "field_type": field_type,
                "page_number": 1,
                "x_norm": 0.1,
                "y_norm": 0.1 + index * 0.1,
                "width_norm": 0.3,
                "height_norm": 0.08,
                "label": field_type,
                "required": True,
                "validation_config": {"placeholder": field_type},
            }
            for index, field_type in enumerate(field_types)
        ]
    }
    fields = client.put(f"/api/templates/{template_id}/fields", headers=headers, json=fields_payload)
    assert fields.status_code == 200
    assert {field["field_type"] for field in fields.json()} == set(field_types)

    envelope = client.post(
        f"/api/templates/{template_id}/envelopes",
        headers=headers,
        json={
            "title": "Copied Offer",
            "role_assignments": [{"role_name": "Candidate", "name": "Candidate", "email": "candidate@example.com"}],
            "dispatch": False,
        },
    )
    assert envelope.status_code == 200
    document_id = envelope.json()["document_id"]
    with sessions() as db:
        document = db.get(Document, uuid.UUID(document_id))
        recipients = db.scalars(select(DocumentRecipient).where(DocumentRecipient.document_id == uuid.UUID(document_id))).all()
        copied_fields = db.scalars(select(SignatureField).where(SignatureField.document_id == uuid.UUID(document_id))).all()
        template = db.get(Template, uuid.UUID(template_id))
    assert document is not None and template is not None
    assert document.original_storage_key != template.storage_key
    assert storage.read_bytes(document.original_storage_key) == storage.read_bytes(template.storage_key)
    assert len(recipients) == 1
    assert {field.field_type.value for field in copied_fields} == set(field_types)
    assert all(field.validation_config is not None for field in copied_fields)


def test_role_assignment_validation_and_sequential_dispatch(template_context) -> None:
    client, sessions, _, email = template_context
    headers = sender_headers(client)
    template_id = upload_template(client, headers, "SEQUENTIAL")
    roles = client.put(
        f"/api/templates/{template_id}/roles",
        headers=headers,
        json={
            "roles": [
                {"role_name": "Candidate", "signing_order": 1},
                {"role_name": "HR Manager", "signing_order": 2},
            ]
        },
    )
    assert roles.status_code == 200
    role_ids = {role["role_name"]: role["id"] for role in roles.json()}
    fields = client.put(
        f"/api/templates/{template_id}/fields",
        headers=headers,
        json={
            "fields": [
                {
                    "role_id": role_ids["Candidate"],
                    "field_type": "SIGNATURE",
                    "page_number": 1,
                    "x_norm": 0.1,
                    "y_norm": 0.1,
                    "width_norm": 0.3,
                    "height_norm": 0.1,
                    "label": "Candidate",
                    "required": True,
                },
                {
                    "role_id": role_ids["HR Manager"],
                    "field_type": "SIGNATURE",
                    "page_number": 1,
                    "x_norm": 0.5,
                    "y_norm": 0.1,
                    "width_norm": 0.3,
                    "height_norm": 0.1,
                    "label": "HR",
                    "required": True,
                },
            ]
        },
    )
    assert fields.status_code == 200

    missing = client.post(
        f"/api/templates/{template_id}/envelopes",
        headers=headers,
        json={"role_assignments": [{"role_name": "Candidate", "name": "Candidate", "email": "candidate@example.com"}]},
    )
    assert missing.status_code == 422

    duplicate_email = client.post(
        f"/api/templates/{template_id}/envelopes",
        headers=headers,
        json={
            "role_assignments": [
                {"role_name": "Candidate", "name": "Candidate", "email": "same@example.com"},
                {"role_name": "HR Manager", "name": "HR", "email": "SAME@example.com"},
            ]
        },
    )
    assert duplicate_email.status_code == 422

    dispatched = client.post(
        f"/api/templates/{template_id}/envelopes",
        headers=headers,
        json={
            "role_assignments": [
                {"role_name": "Candidate", "name": "Candidate", "email": "candidate@example.com"},
                {"role_name": "HR Manager", "name": "HR", "email": "hr@example.com"},
            ],
            "dispatch": True,
        },
    )
    assert dispatched.status_code == 200
    assert len(email.messages) == 1
    assert email.messages[0].to_email == "candidate@example.com"


def test_template_owner_isolation_and_delete_cleanup(template_context) -> None:
    client, _, storage, _ = template_context
    headers = sender_headers(client)
    template_id = upload_template(client, headers)
    template_file = client.get(f"/api/templates/{template_id}/file", headers=headers)
    assert template_file.status_code == 200

    assert client.post("/api/auth/register", json={"name": "Other", "email": "other@example.com", "password": "correct horse"}).status_code == 201
    other_login = client.post("/api/auth/login", json={"email": "other@example.com", "password": "correct horse"})
    other_headers = {"Authorization": f"Bearer {other_login.json()['access_token']}"}
    assert client.get(f"/api/templates/{template_id}", headers=other_headers).status_code == 404
    assert client.delete(f"/api/templates/{template_id}", headers=other_headers).status_code == 404

    deleted = client.delete(f"/api/templates/{template_id}", headers=headers)
    assert deleted.status_code == 204
    with pytest.raises(FileNotFoundError):
        storage.read_bytes(f"templates/{template_id}.pdf")
