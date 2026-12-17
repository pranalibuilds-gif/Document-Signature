from __future__ import annotations

import base64
import uuid
from collections.abc import Generator
from io import BytesIO

import fitz
from PIL import Image
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.core.database import Base, create_database_engine, get_db
from app.main import app
from app.models import FieldSubmission
from app.services.email_service import get_email_service
from app.services.storage_service import LocalDiskStorage, get_storage_service


class Email:
    def __init__(self) -> None:
        self.messages = []

    def send_signing_invitation(self, message) -> None:
        self.messages.append(message)


def _pdf() -> bytes:
    document = fitz.open()
    document.new_page()
    result = document.tobytes()
    document.close()
    return result


def _png() -> str:
    image = Image.new("RGBA", (20, 10), (0, 0, 0, 0))
    output = BytesIO()
    image.save(output, format="PNG")
    return "data:image/png;base64," + base64.b64encode(output.getvalue()).decode("ascii")


def test_intermediate_sequential_rich_field_submissions_persist(tmp_path) -> None:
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
    try:
        with TestClient(app, raise_server_exceptions=False) as client:
            client.post("/api/auth/register", json={"name": "Sender", "email": "sender@example.com", "password": "correct horse"})
            login = client.post("/api/auth/login", json={"email": "sender@example.com", "password": "correct horse"})
            headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
            uploaded = client.post("/api/docs/upload", headers=headers, files={"file": ("seq.pdf", _pdf(), "application/pdf")})
            document_id = uploaded.json()["id"]
            recipients = client.put(
                f"/api/docs/{document_id}/recipients",
                headers=headers,
                json={
                    "routing_mode": "SEQUENTIAL",
                    "recipients": [
                        {"name": "First", "email": "first@example.com", "signing_order": 1},
                        {"name": "Second", "email": "second@example.com", "signing_order": 2},
                    ],
                },
            )
            recipient_ids = {recipient["email"]: recipient["id"] for recipient in recipients.json()}
            fields = client.put(
                f"/api/docs/{document_id}/fields",
                headers=headers,
                json={
                    "fields": [
                        {"recipient_id": recipient_ids["first@example.com"], "page_number": 1, "x_norm": 0.1, "y_norm": 0.1, "width_norm": 0.3, "height_norm": 0.1, "label": "First", "required": True, "field_type": "SIGNATURE"},
                        {"recipient_id": recipient_ids["first@example.com"], "page_number": 1, "x_norm": 0.1, "y_norm": 0.3, "width_norm": 0.3, "height_norm": 0.1, "label": "Text", "required": True, "field_type": "TEXT", "validation_config": {"max_length": 20}},
                        {"recipient_id": recipient_ids["second@example.com"], "page_number": 1, "x_norm": 0.5, "y_norm": 0.1, "width_norm": 0.3, "height_norm": 0.1, "label": "Second", "required": True, "field_type": "SIGNATURE"},
                    ]
                },
            )
            assert fields.status_code == 200
            dispatched = client.post(f"/api/docs/{document_id}/send", headers=headers)
            first_token = dispatched.json()["dispatched_recipients"][0]["signing_url"].split("#token=", 1)[1]
            first_fields = client.get("/api/public/sign", headers={"X-Signing-Token": first_token}).json()["fields"]
            by_label = {field["label"]: field["id"] for field in first_fields}
            completed = client.post(
                "/api/public/sign/complete",
                headers={"X-Signing-Token": first_token},
                json={
                    "signatures": [
                        {"field_id": by_label["First"], "signature_image_base64": _png()},
                        {"field_id": by_label["Text"], "value_text": "Intermediate"},
                    ]
                },
            )
            assert completed.status_code == 200
            with sessions() as db:
                rows = db.scalars(select(FieldSubmission).where(FieldSubmission.document_id == uuid.UUID(document_id))).all()
            assert len(rows) == 1
            assert rows[0].value_text == "Intermediate"
    finally:
        app.dependency_overrides.clear()
        engine.dispose()
